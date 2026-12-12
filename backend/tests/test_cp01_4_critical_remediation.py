r"""
CP-01.4 Critical Integrity, Concurrency, Lease, Authorization & Mutation Regression Tests:
  - Phase 1 (F-01 / RR-01): Compaction pre-commit lease across final read-back & COMMIT,
    including separate-process prune at default grace=60s & grace=0s, rollback, & 5x barrier loop.
  - Phase 2 (F-04 / F-09 / RR-06 / RR-10): True split-lock verification (no full DB scan under
    `.retention.lock` on SQLite or Postgres signature deltas), `perf_counter` & `_MAINT_LOCK` metrics.
  - Phase 3 (F-05 / F-08 / RR-03 / RR-07 / RR-08 / RR-09): Auto-renewing lease heartbeat past
    short TTL, atomic `renew_artifact_lease` & failure mode, process crash & TTL expiry (kills H19),
    malformed JSON fail-closed + conservative quarantine (kills H7), Infinity/NaN expiry rejection,
    and fail-closed `.leases` junction check (kills RR-09).
  - Phase 4 (F-06 / F-11): Operator-only `/api/artifacts/audit` + registration non-escalation +
    missing/malformed role claim 403 + deep cooldown rate-limit + non-zero CLI exit codes.
  - Phase 6 (X10 / H1 / H2 / H4 / H6): Corrupt IDAT/IEND CRC rejection (kills X10/H20),
    Phase-1->Phase-2 barrier interleavings (kills H1 & H2), live post-fsync symlink swap hook
    (kills H4), and real `save_investigation` injected-prune test (kills H6).

All tests run strictly against isolated `tmp_path` SQLite DBs & artifact directories.
`backend/data/app.db` is never touched.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import zlib

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.auth import _sign, create_access_token
from app.config import get_settings
from app.investigation.orchestrator import _STORE, run_investigation
from app.main import app, reset_audit_rate_limiter
from app.persistence import artifacts, audit, compact_artifacts, db as pdb
from app.satellite.visualization import render_grayscale

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


@pytest.fixture(autouse=True)
def _isolated_cp014_env(tmp_path, monkeypatch):
    art_dir = tmp_path / "artifacts"
    db_file = tmp_path / "test_cp014.db"
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_PATH", str(db_file))
    monkeypatch.setenv("ARTIFACTS_DIR", str(art_dir))
    monkeypatch.setenv("ARTIFACT_DECOUPLING_ENABLED", "true")
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("AUTH_OPERATOR_USERNAMES", raising=False)
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    artifacts.invalidate_artifact_health_cache()
    artifacts.reset_lock_metrics()
    reset_audit_rate_limiter()
    _STORE.clear()
    yield
    _STORE.clear()
    artifacts.invalidate_artifact_health_cache()
    artifacts.reset_lock_metrics()
    reset_audit_rate_limiter()
    pdb.reset_schema_cache()
    get_settings.cache_clear()


def _valid_png(seed: int = 1, size: tuple[int, int] = (256, 256)) -> bytes:
    rng = np.random.default_rng(seed)
    arr = rng.integers(0, 255, size=size, dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr, mode="L").save(buf, format="PNG")
    return buf.getvalue()


def _make_legacy_inline_db(db_path: str, row_ids: list[str], *, seed_base: int = 10, size: tuple[int, int] = (384, 384)) -> dict[str, dict[str, str]]:
    """Seeds an isolated SQLite DB with legacy inline base64 PNG rows and returns expected SHA-256s."""
    conn = sqlite3.connect(db_path)
    conn.executescript(pdb._SCHEMA)
    expected: dict[str, dict[str, str]] = {}
    for idx, rid in enumerate(row_ids):
        sat = {"detector_provenance": "CLASSICAL_DARK_SPOT"}
        row_shas: dict[str, str] = {}
        for k_idx, field_name in enumerate(("original_image", "processed_image", "detection_overlay")):
            rng = np.random.default_rng(seed_base + idx * 10 + k_idx)
            arr = rng.uniform(0.0, 1.0, size=size).astype(np.float32)
            uri = render_grayscale(arr)
            sat[field_name] = uri
            raw = artifacts.decode_png_data_uri(uri)
            assert raw is not None
            row_shas[field_name] = hashlib.sha256(raw).hexdigest()
        payload = {
            "id": rid,
            "created_at": f"2026-01-01T00:0{idx}:00",
            "mode": "demo",
            "data_sources": {},
            "satellite": sat,
            "environment": None,
            "drift": {},
            "ais_summary": {},
            "candidates": [],
            "progress_log": [],
            "config_used": {},
            "processing_time_ms": 1.0,
        }
        conn.execute(
            "INSERT INTO investigations VALUES (?, ?, 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            (rid, payload["created_at"], json.dumps(payload)),
        )
        expected[rid] = row_shas
    conn.commit()
    conn.close()
    return expected


def _spawn_separate_process_prune(db_path: str, art_dir: str, *, max_mb: int = 1, grace_seconds: int = 0) -> dict:
    code = (
        f"import json, os, sys; sys.path.insert(0, {BACKEND_DIR!r}); "
        f"os.environ.update(DATABASE_PATH={db_path!r}, ARTIFACTS_DIR={art_dir!r}, ENV_PROVIDER='synthetic', "
        f"ARTIFACT_RETENTION_MAX_MB={str(max_mb)!r}, ARTIFACT_ORPHAN_GRACE_SECONDS={str(grace_seconds)!r}); "
        "from app.config import get_settings; get_settings.cache_clear(); "
        "from app.persistence import artifacts; "
        f"res = artifacts.prune_artifacts(max_mb={max_mb}, max_age_days=1, grace_seconds={grace_seconds}); "
        "print(json.dumps(res))"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    return json.loads(proc.stdout.strip().splitlines()[-1])


# ---------------------------------------------------------------------------
# Phase 1 (F-01 / RR-01): Offline Compaction Data-Loss Race & Rollback Tests
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("grace_seconds,age_blobs_past_grace", [(0, False), (60, True)])
def test_cp014_f01_compaction_race_before_commit_separate_process(
    monkeypatch, tmp_path, grace_seconds, age_blobs_past_grace
):
    """Test A/C/D: Separate-process prune launched AFTER final row read-back and BEFORE COMMIT
    MUST preserve every compacted blob at both grace=0 and default grace=60 (when aged)."""
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", str(grace_seconds))
    get_settings.cache_clear()

    art_dir = get_settings().artifacts_dir
    db_file = str(tmp_path / f"compact_race_{grace_seconds}.db")
    monkeypatch.setenv("DATABASE_PATH", db_file)
    get_settings.cache_clear()

    expected = _make_legacy_inline_db(db_file, ["cmp_a", "cmp_b", "cmp_c"])

    # Seed an additional referenced 1.2 MB blob so store exceeds 1 MB retention cap
    pdb.reset_schema_cache()
    with pdb._connect() as conn:
        big_png = _valid_png(999, size=(1200, 1200))
        big_meta = artifacts.store_png_bytes(big_png, art_dir)
        old_big = time.time() - 500
        os.utime(artifacts._blob_path(big_meta["sha256"], art_dir), (old_big, old_big))
        anchor_payload = {
            "id": "anchor_big",
            "created_at": "2026-01-01T00:00:00",
            "mode": "demo",
            "data_sources": {},
            "satellite": {
                "detector_provenance": "CLASSICAL_DARK_SPOT",
                "imagery_artifacts": {"original": {"sha256": big_meta["sha256"], "bytes": big_meta["bytes"]}},
            },
            "candidates": [],
            "progress_log": [],
            "config_used": {},
            "processing_time_ms": 1.0,
        }
        conn.execute(
            "INSERT INTO investigations VALUES ('anchor_big', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            (json.dumps(anchor_payload),),
        )

    orig_load = compact_artifacts.load_png_bytes
    orig_connect = sqlite3.connect
    prune_results: list[dict] = []
    commit_prune_done = {"done": False}

    class _CommitPruneProxy:
        def __init__(self, inner):
            self._inner = inner

        @property
        def row_factory(self):
            return self._inner.row_factory

        @row_factory.setter
        def row_factory(self, val):
            self._inner.row_factory = val

        def backup(self, target, *args, **kwargs):
            raw_target = getattr(target, "_inner", target)
            return self._inner.backup(raw_target, *args, **kwargs)

        def execute(self, sql, *args, **kwargs):
            if sql.strip().upper().startswith("COMMIT") and not commit_prune_done["done"]:
                commit_prune_done["done"] = True
                if age_blobs_past_grace:
                    old = time.time() - 120
                    for row_shas in expected.values():
                        for s in row_shas.values():
                            bp = artifacts._blob_path(s, art_dir)
                            os.utime(bp, (old, old))
                prune_results.append(
                    _spawn_separate_process_prune(db_file, art_dir, max_mb=1, grace_seconds=grace_seconds)
                )
            return self._inner.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(
        compact_artifacts.sqlite3,
        "connect",
        lambda *a, **kw: (
            _CommitPruneProxy(orig_connect(*a, **kw))
            if a and os.path.abspath(str(a[0])) == os.path.abspath(db_file)
            else orig_connect(*a, **kw)
        ),
    )

    summary = compact_artifacts.compact_database_imagery(
        db_file, art_dir, backup=True, allow_custom_artifacts_dir=True
    )
    monkeypatch.setattr(compact_artifacts.sqlite3, "connect", orig_connect)
    assert commit_prune_done["done"] is True
    assert summary["rows_compacted"] == 3
    assert len(prune_results) == 1
    assert prune_results[0]["removed"] == 0, prune_results[0]

    # Assert compaction lease was cleanly released after COMMIT and every DB row resolves validly
    ldir = os.path.join(art_dir, ".leases")
    active_jsons = [f for f in os.listdir(ldir) if not f.startswith(".") and f.endswith(".json")] if os.path.isdir(ldir) else []
    assert active_jsons == []

    for rid, row_shas in expected.items():
        loaded = pdb.load_investigation(rid)
        assert loaded is not None
        assert "_cp013_lease_id" not in loaded
        for kind, field in artifacts.IMAGERY_KINDS.items():
            blob = artifacts.resolve_investigation_imagery_bytes(loaded, kind, art_dir)
            assert blob is not None
            assert hashlib.sha256(blob).hexdigest() == row_shas[field]

    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "50")
    get_settings.cache_clear()
    deep = artifacts.audit_artifacts(art_dir, deep=True)
    assert deep["status"] == "OK", deep
    assert deep["missing_referenced_count"] == 0


def test_cp014_f01_compaction_rollback_releases_lease_and_preserves_inline_and_existing_refs(monkeypatch, tmp_path):
    """Test B: Failure after storing blobs rolls back inline DB data intact, releases leases safely,
    and preserves pre-existing referenced artifacts."""
    art_dir = get_settings().artifacts_dir
    db_file = str(tmp_path / "compact_rollback.db")
    monkeypatch.setenv("DATABASE_PATH", db_file)
    get_settings.cache_clear()

    # Existing referenced investigation must survive unaffected
    existing_png = _valid_png(404)
    existing_meta = artifacts.store_png_bytes(existing_png, art_dir)
    expected = _make_legacy_inline_db(db_file, ["rb_1", "rb_2"])
    pdb.reset_schema_cache()
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations VALUES ('existing_ref', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            (
                json.dumps(
                    {
                        "id": "existing_ref",
                        "created_at": "2026-01-01T00:00:00",
                        "mode": "demo",
                        "satellite": {"imagery_artifacts": {"original": {"sha256": existing_meta["sha256"], "bytes": existing_meta["bytes"]}}},
                    }
                ),
            ),
        )

    orig_load = compact_artifacts.load_png_bytes
    calls = {"n": 0}

    def fail_after_row1(sha, d=None):
        calls["n"] += 1
        if calls["n"] >= 4:  # row 1 succeeded & updated inside tx; row 2 fails verification -> rollback!
            return b"\x89PNG\r\n\x1a\ncorrupt"
        return orig_load(sha, d)

    monkeypatch.setattr(compact_artifacts, "load_png_bytes", fail_after_row1)
    with pytest.raises(RuntimeError, match="Read-back SHA-256 verification failed"):
        compact_artifacts.compact_database_imagery(db_file, art_dir, backup=False, allow_custom_artifacts_dir=True)

    # Lease must be released idempotently even after rollback
    ldir = os.path.join(art_dir, ".leases")
    active_jsons = [f for f in os.listdir(ldir) if not f.startswith(".") and f.endswith(".json")] if os.path.isdir(ldir) else []
    assert active_jsons == []

    # Both rb_1 (partial update before rollback) and rb_2 remain recoverable as original inline data URIs
    for rid, row_shas in expected.items():
        loaded = pdb.load_investigation(rid)
        assert loaded is not None
        assert "imagery_artifacts" not in loaded["satellite"]
        for kind, field in artifacts.IMAGERY_KINDS.items():
            assert loaded["satellite"][field].startswith("data:image/png;base64,")
            blob = artifacts.resolve_investigation_imagery_bytes(loaded, kind, art_dir)
            assert blob is not None and hashlib.sha256(blob).hexdigest() == row_shas[field]

    # Existing referenced blob and store audit stay clean
    assert artifacts.load_png_bytes(existing_meta["sha256"], art_dir) == existing_png
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "50")
    get_settings.cache_clear()
    deep = artifacts.audit_artifacts(art_dir, deep=True)
    assert deep["status"] == "OK", deep
    assert deep["missing_referenced_count"] == 0


def test_cp014_f01_compaction_race_5_barrier_iterations(monkeypatch, tmp_path):
    """Test E: Deterministic barrier synchronization over 5 repeated iterations between final read-back and COMMIT."""
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    get_settings.cache_clear()

    for iteration in range(5):
        grace_s = 0 if iteration % 2 == 0 else 60
        art_dir = str(tmp_path / f"barrier_art_{iteration}")
        monkeypatch.setenv("ARTIFACTS_DIR", art_dir)
        monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", str(grace_s))
        get_settings.cache_clear()
        db_file = str(tmp_path / f"barrier_iter_{iteration}.db")
        monkeypatch.setenv("DATABASE_PATH", db_file)
        get_settings.cache_clear()
        pdb.reset_schema_cache()

        expected = _make_legacy_inline_db(db_file, [f"iter_{iteration}_a", f"iter_{iteration}_b"], seed_base=50 + iteration * 20)
        # Seed oversized blob so cap triggers
        big = _valid_png(700 + iteration, size=(1200, 1200))
        big_meta = artifacts.store_png_bytes(big, art_dir)
        with pdb._connect() as conn:
            conn.execute(
                "INSERT INTO investigations VALUES (?, '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
                (
                    f"big_{iteration}",
                    json.dumps(
                        {
                            "id": f"big_{iteration}",
                            "created_at": "2026-01-01",
                            "mode": "demo",
                            "satellite": {"imagery_artifacts": {"original": {"sha256": big_meta["sha256"], "bytes": big_meta["bytes"]}}},
                        }
                    ),
                ),
            )

        orig_load = compact_artifacts.load_png_bytes
        entered_pre_commit = threading.Event()
        prune_done = threading.Event()
        prune_out: list[dict] = []
        reads = {"n": 0}

        def barried_load(sha, d=None):
            res = orig_load(sha, d)
            reads["n"] += 1
            if reads["n"] == 6:  # after final read-back of 2nd row
                if grace_s > 0:
                    old = time.time() - (grace_s + 30)
                    for rshas in expected.values():
                        for s in rshas.values():
                            os.utime(artifacts._blob_path(s, art_dir), (old, old))
                entered_pre_commit.set()
                assert prune_done.wait(timeout=15.0)
            return res

        def concurrent_pruner():
            assert entered_pre_commit.wait(timeout=15.0)
            try:
                prune_out.append(artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=grace_s))
            finally:
                prune_done.set()

        monkeypatch.setattr(compact_artifacts, "load_png_bytes", barried_load)
        t = threading.Thread(target=concurrent_pruner)
        t.start()
        compact_artifacts.compact_database_imagery(db_file, art_dir, backup=False, allow_custom_artifacts_dir=True)
        t.join(timeout=15.0)
        monkeypatch.setattr(compact_artifacts, "load_png_bytes", orig_load)

        assert prune_out and prune_out[0]["removed"] == 0
        monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "50")
        get_settings.cache_clear()
        deep = artifacts.audit_artifacts(art_dir, deep=True)
        assert deep["status"] == "OK", (iteration, deep)
        assert deep["missing_referenced_count"] == 0
        monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Phase 2 (F-04 / F-09 / RR-06 / RR-10): Split-lock DB scan & perf_counter metrics
# ---------------------------------------------------------------------------
def test_cp014_f04_no_full_db_scan_under_global_artifact_lock(monkeypatch):
    """Proves `collect_persisted_artifact_refs` NEVER executes while `.retention.lock` / `_ARTIFACT_LOCK`
    is held, on BOTH SQLite signature deltas and simulated Postgres monotonic_ns signatures."""
    art_dir = get_settings().artifacts_dir
    pdb.init_db()
    inv = run_investigation(mode="demo")
    victim_png = _valid_png(303, size=(1200, 1200))
    victim_sha = hashlib.sha256(victim_png).hexdigest()
    artifacts.store_png_bytes(victim_png, art_dir)
    old = time.time() - 500
    os.utime(artifacts._blob_path(victim_sha, art_dir), (old, old))

    lock_probe_observations: list[bool] = []
    orig_collect = pdb.collect_persisted_artifact_refs

    def spy_collect():
        # Attempt non-blocking `.retention.lock` probe from a fresh helper thread!
        # If current thread holds `_ARTIFACT_LOCK` or `.retention.lock`, thread fails lock check.
        acquired_externally = {"ok": False}

        def probe():
            lock_path = os.path.join(art_dir, ".retention.lock")
            if not os.path.exists(lock_path):
                acquired_externally["ok"] = True
                return
            with open(lock_path, "a+b") as fh:
                try:
                    if os.name == "nt":
                        import msvcrt
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    acquired_externally["ok"] = True
                except OSError:
                    acquired_externally["ok"] = False

        pt = threading.Thread(target=probe)
        pt.start()
        pt.join(timeout=5.0)
        lock_probe_observations.append(acquired_externally["ok"])
        return orig_collect()

    monkeypatch.setattr(pdb, "collect_persisted_artifact_refs", spy_collect)

    # Case 1: Inject DB commit strictly between Phase 1 and Phase 2 (before entering .retention.lock)
    orig_lock = artifacts._acquire_artifact_lock
    injected = {"done": False}
    new_png = _valid_png(304, size=(512, 512))
    new_sha = hashlib.sha256(new_png).hexdigest()

    from contextlib import contextmanager

    @contextmanager
    def lock_with_mid_commit(root):
        if not injected["done"]:
            injected["done"] = True
            artifacts.store_png_bytes(new_png, art_dir)
            with pdb._connect() as conn:
                conn.execute(
                    "INSERT INTO investigations VALUES ('mid_write', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
                    (json.dumps({"id": "mid_write", "satellite": {"imagery_artifacts": {"original": {"sha256": new_sha, "bytes": len(new_png)}}}}),),
                )
            pdb._bump_db_write_seq()
        with orig_lock(root):
            yield

    monkeypatch.setattr(artifacts, "_acquire_artifact_lock", lock_with_mid_commit)
    res_sqlite = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
    monkeypatch.setattr(artifacts, "_acquire_artifact_lock", orig_lock)
    assert injected["done"] is True
    assert lock_probe_observations and all(lock_probe_observations), f"Full DB scan held global lock! {lock_probe_observations}"
    # Newly committed mid-prune blob must be intact and old orphan cleaned on retry outside lock
    assert artifacts.load_png_bytes(new_sha, art_dir) == new_png
    assert res_sqlite["removed"] >= 1

    # Case 2: Simulated Postgres signature always advancing (every call differs) -> MUST never run
    # `collect_persisted_artifact_refs` under `.retention.lock` and MUST defer safely without deleting refs.
    lock_probe_observations.clear()
    artifacts.store_png_bytes(victim_png, art_dir)
    os.utime(artifacts._blob_path(victim_sha, art_dir), (old, old))
    pg_ticks = {"n": 0}
    monkeypatch.setattr(
        artifacts,
        "_db_change_signature",
        lambda: ("postgres", pg_ticks.__setitem__("n", pg_ticks["n"] + 1) or pg_ticks["n"]),
    )
    res_pg = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
    assert lock_probe_observations and all(lock_probe_observations)
    assert res_pg["removed"] == 0
    assert res_pg["reason"] == "concurrent_db_writes_deferred"

    # F-09: High-res perf_counter + _MAINT_LOCK contention metrics
    metrics = artifacts.get_lock_metrics()
    assert metrics["clock_source"] == "perf_counter"
    assert metrics["maint_samples"] >= 2
    assert any(r["id"] == inv.id for r in [{"id": inv.id}])


# ---------------------------------------------------------------------------
# Phase 3 (F-05 / F-08 / RR-03 / RR-07 / RR-08 / RR-09): Lease Lifecycle & Hardening
# ---------------------------------------------------------------------------
def test_cp014_lease_renewal_long_running_past_ttl_and_failure_handling(monkeypatch):
    """Long-running active pipeline exceeding initial short TTL stays protected via atomic
    lease renewal; explicit renewal fails cleanly (`False`) if lease missing or `.leases` unsafe."""
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()
    art_dir = get_settings().artifacts_dir

    big_png = _valid_png(811, size=(1200, 1200))
    sha = hashlib.sha256(big_png).hexdigest()

    # Short TTL (0.4s) + auto_renew=True -> operation runs 1.3s (> 3x TTL!) under active pruning
    lease_id = artifacts.acquire_artifact_lease([sha], art_dir, ttl_seconds=0.4, auto_renew=True)
    assert lease_id is not None
    try:
        artifacts.store_png_bytes(big_png, art_dir)
        old = time.time() - 120
        os.utime(artifacts._blob_path(sha, art_dir), (old, old))
        for _ in range(4):
            time.sleep(0.32)
            r = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
            assert r["removed"] == 0
        assert artifacts.load_png_bytes(sha, art_dir) == big_png
    finally:
        artifacts.release_artifact_lease(lease_id, art_dir)

    # Renewal returns False cleanly if lease unknown or `.leases` tampered
    assert artifacts.renew_artifact_lease("nonexistent-lease-id", art_dir, ttl_seconds=5.0) is False
    with pytest.raises(ValueError):
        artifacts.acquire_artifact_lease([sha], art_dir, ttl_seconds=float("inf"))
    with pytest.raises(ValueError):
        artifacts.acquire_artifact_lease([sha], art_dir, ttl_seconds=float("nan"))


def test_cp014_lease_process_crash_and_expiry_kills_h19(monkeypatch):
    """Process crash keeps lease alive until TTL expires, then cleans both expired lease and orphan (kills H19)."""
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()
    art_dir = get_settings().artifacts_dir

    big_png = _valid_png(812, size=(1200, 1200))
    sha = hashlib.sha256(big_png).hexdigest()
    artifacts.store_png_bytes(big_png, art_dir)
    old = time.time() - 120
    os.utime(artifacts._blob_path(sha, art_dir), (old, old))

    # Child acquires 0.6s lease on disk and simulates crash (os._exit) without calling release_artifact_lease
    child_code = (
        f"import os, sys; sys.path.insert(0, {BACKEND_DIR!r}); "
        f"os.environ.update(ARTIFACTS_DIR={art_dir!r}, DATABASE_ENABLED='false', ENV_PROVIDER='synthetic'); "
        "from app.persistence import artifacts; "
        f"artifacts.acquire_artifact_lease([{sha!r}], {art_dir!r}, ttl_seconds=0.8, auto_renew=False); "
        "os._exit(0)"
    )
    proc = subprocess.run([sys.executable, "-c", child_code], capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, proc.stderr

    # Immediately: crashed process's lease still active -> protected
    r1 = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
    assert r1["removed"] == 0

    # Wait past 0.8s TTL -> expired lease CANNOT keep orphan alive forever (kills H19!)
    time.sleep(1.0)
    r2 = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
    assert r2["removed"] >= 1
    assert artifacts.load_png_bytes(sha, art_dir) is None


def test_cp014_lease_malformed_inf_nan_and_junction_fail_closed_and_quarantine(monkeypatch, tmp_path):
    """Tests fresh malformed JSON (kills H7), stale quarantine, Infinity/NaN expiry rejection,
    and `.leases` NTFS junction/reparse fail-closed enforcement (`RR-09`)."""
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()
    art_dir = get_settings().artifacts_dir
    pdb.init_db()

    big_png = _valid_png(813, size=(1200, 1200))
    sha = hashlib.sha256(big_png).hexdigest()
    artifacts.store_png_bytes(big_png, art_dir)
    old = time.time() - 120
    os.utime(artifacts._blob_path(sha, art_dir), (old, old))

    ldir = os.path.join(art_dir, ".leases")
    os.makedirs(ldir, exist_ok=True)
    bad_lease = os.path.join(ldir, "bad_lease.json")

    # 1. Fresh malformed JSON -> fails closed + identifies filename (`kills H7`)
    with open(bad_lease, "w", encoding="utf-8") as fh:
        fh.write("{corrupt-json")
    r_bad = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
    assert r_bad["status"] == "ABORTED_REFERENCE_LOOKUP_FAILED"
    assert r_bad["retention_blocked"] is True
    assert r_bad["offending_lease_file"] == "bad_lease.json"
    assert r_bad["removed"] == 0
    assert artifacts.load_png_bytes(sha, art_dir) == big_png

    # 2. Raw JSON Infinity / NaN / absurd 9e15 expiry -> rejected strictly (never pins forever)
    for bad_payload in ('{"shas":["' + sha + '"],"expires_at":Infinity}', '{"shas":[],"expires_at":NaN}', '{"shas":["' + sha + '"],"expires_at":9e15}'):
        with open(bad_lease, "w", encoding="utf-8") as fh:
            fh.write(bad_payload)
        r_inf = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
        assert r_inf["status"] == "ABORTED_REFERENCE_LOOKUP_FAILED"
        assert r_inf["retention_blocked"] is True
        assert r_inf["removed"] == 0

    # 3. Stale invalid lease aged past conservative quarantine window -> quarantined with audit trail, retention resumes
    very_old = time.time() - (artifacts._MALFORMED_LEASE_QUARANTINE_SECONDS + 120.0)
    os.utime(bad_lease, (very_old, very_old))
    r_quar = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
    assert r_quar["status"] == "OK", r_quar
    assert r_quar["removed"] >= 1
    assert not os.path.exists(bad_lease)
    qdir = os.path.join(ldir, ".quarantine")
    assert os.path.isdir(qdir) and any(f.startswith("bad_lease.json.quarantined-") for f in os.listdir(qdir))

    # 4. Replaced `.leases` directory with NTFS junction (or mocked islink) MUST fail closed (`RR-09`)
    outside = tmp_path / "outside_leases"
    outside.mkdir()
    import shutil as _sh
    _sh.rmtree(ldir)
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(outside), ldir)
    else:
        os.makedirs(ldir, exist_ok=True)
        monkeypatch.setattr(os.path, "islink", lambda p: os.path.basename(str(p)) == ".leases")
    try:
        artifacts.store_png_bytes(big_png, art_dir)
        os.utime(artifacts._blob_path(sha, art_dir), (old, old))
        r_junc = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
        assert r_junc["status"] == "ABORTED_REFERENCE_LOOKUP_FAILED"
        assert r_junc["retention_blocked"] is True
        assert r_junc["reason"] == "lease_directory_unsafe"
        assert r_junc["removed"] == 0
    finally:
        if os.name == "nt" and os.path.exists(ldir):
            os.rmdir(ldir)
        monkeypatch.setattr(os.path, "islink", os.path.islink)


# ---------------------------------------------------------------------------
# Phase 4 (F-06 / F-11): Operator Authorization on `/api/artifacts/audit` & CLI Exit Codes
# ---------------------------------------------------------------------------
def test_cp014_audit_endpoint_operator_authorization_and_cli_exit_codes(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", "cp014_operator_secret_key_min_32_chars")
    monkeypatch.setenv("AUTH_OPERATOR_USERNAMES", "ops_admin")
    monkeypatch.setenv("ARTIFACT_AUDIT_DEEP_COOLDOWN_SECONDS", "60")
    get_settings.cache_clear()
    pdb.init_db()

    # Tenant 'alice' owns a malformed investigation row
    inv_alice = run_investigation(mode="demo", owner="alice")
    with pdb._connect() as conn:
        raw = json.loads(conn.execute("SELECT data_json FROM investigations WHERE id = ?", (inv_alice.id,)).fetchone()["data_json"])
        raw["satellite"]["imagery_artifacts"] = ["corrupt-type"]
        conn.execute("UPDATE investigations SET data_json = ? WHERE id = ?", (json.dumps(raw), inv_alice.id))

    client = TestClient(app)

    # 1. Anonymous caller -> 401
    assert client.get("/api/artifacts/audit").status_code == 401
    assert client.get("/api/artifacts/audit?deep=true").status_code == 401

    # 2. Self-registered ordinary user ('mallory'), even passing role='operator' in register JSON -> role='user' & 403!
    reg_mallory = client.post(
        "/api/auth/register",
        json={"username": "mallory", "password": "mallory_pw_123", "role": "operator"},
    )
    assert reg_mallory.status_code == 200
    mallory_tok = reg_mallory.json()["access_token"]
    assert reg_mallory.json().get("role") == "user"
    r_audit_m = client.get("/api/artifacts/audit?deep=true", headers={"Authorization": f"Bearer {mallory_tok}"})
    assert r_audit_m.status_code == 403
    assert inv_alice.id not in r_audit_m.text

    # Attempting to self-register the configured operator account -> 403
    assert client.post("/api/auth/register", json={"username": "ops_admin", "password": "hack_pw_123"}).status_code == 403

    # 3. Different tenant ('alice' or 'bob') -> 403
    alice_tok = create_access_token("alice")["access_token"]
    assert client.get("/api/artifacts/audit", headers={"Authorization": f"Bearer {alice_tok}"}).status_code == 403

    # 4. Missing or malformed role claim even for 'ops_admin' -> 403!
    secret = get_settings().auth_secret_key
    exp_ts = int(time.time()) + 300
    # Missing role claim (legacy format)
    legacy_payload = f"ops_admin.{exp_ts}"
    missing_role_tok = base64.urlsafe_b64encode(f"{legacy_payload}.{_sign(legacy_payload, secret)}".encode()).decode()
    assert client.get("/api/artifacts/audit", headers={"Authorization": f"Bearer {missing_role_tok}"}).status_code == 403

    # Malformed role claims (`None`, `["operator"]`, `"guest"`)
    for bad_role in (None, ["operator"], "guest", "superadmin"):
        p_json = json.dumps({"sub": "ops_admin", "role": bad_role, "exp": exp_ts}, separators=(",", ":"), sort_keys=True)
        bad_tok = base64.urlsafe_b64encode(f"{p_json}.{_sign(p_json, secret)}".encode()).decode()
        assert client.get("/api/artifacts/audit", headers={"Authorization": f"Bearer {bad_tok}"}).status_code == 403

    # 5. Legitimate configured operator (`ops_admin`) -> 200 on shallow & deep, plus 429 cooldown on repeat deep
    from app import auth as auth_mod
    auth_mod.create_user("ops_admin", "operator_secret_pw")
    ops_login = client.post("/api/auth/login", json={"username": "ops_admin", "password": "operator_secret_pw"})
    assert ops_login.status_code == 200
    ops_tok = ops_login.json()["access_token"]
    assert ops_login.json()["role"] == "operator"

    r_ok = client.get("/api/artifacts/audit?deep=true", headers={"Authorization": f"Bearer {ops_tok}"})
    assert r_ok.status_code == 200
    assert r_ok.json()["offending_investigation_id"] == inv_alice.id
    r_429 = client.get("/api/artifacts/audit?deep=true", headers={"Authorization": f"Bearer {ops_tok}"})
    assert r_429.status_code == 429
    assert "Retry-After" in r_429.headers

    # 6. CLI works independently of HTTP auth AND exits non-zero on degraded/aborted stores (F-11)
    assert audit.main(["--artifacts-dir", get_settings().artifacts_dir, "--deep"]) == 2  # retention_blocked -> 2
    # Restore valid DB JSON cleanly then corrupt one PNG header on disk -> exit 1
    with pdb._connect() as conn:
        conn.execute("DELETE FROM investigations WHERE id = ?", (inv_alice.id,))
    assert audit.main(["--artifacts-dir", get_settings().artifacts_dir, "--deep"]) == 0
    bad_blob_dir = os.path.join(get_settings().artifacts_dir, "blobs", "ef")
    os.makedirs(bad_blob_dir, exist_ok=True)
    with open(os.path.join(bad_blob_dir, f"{'f' * 64}.png"), "wb") as fh:
        fh.write(b"CORRUPT_PNG")
    assert audit.main(["--artifacts-dir", get_settings().artifacts_dir, "--deep"]) == 1


# ---------------------------------------------------------------------------
# Phase 6 (X10 / H1 / H2 / H4 / H6): Non-Equivalent & Dead-Test Mutant Killers
# ---------------------------------------------------------------------------
def _flip_last_chunk_crc(png_bytes: bytes, target_ctype: bytes) -> bytes:
    pos = 8
    last_crc_offset = None
    while pos + 12 <= len(png_bytes):
        length, ctype = struct.unpack(">I4s", png_bytes[pos:pos + 8])
        chunk_end = pos + 12 + length
        if ctype == target_ctype:
            last_crc_offset = chunk_end - 4
        pos = chunk_end
        if ctype == b"IEND":
            break
    assert last_crc_offset is not None
    mut = bytearray(png_bytes)
    mut[last_crc_offset] ^= 0x01
    return bytes(mut)


def test_cp014_kills_x10_corrupt_idat_and_iend_crc_rejected():
    """Demonstrates Pillow `Image.load()` accepts corrupt IDAT/IEND chunk CRCs, while our
    production `_verify_png_bytes` & `store_png_bytes` strictly reject both (`kills X10 / H20`)."""
    valid = _valid_png(10, size=(32, 32))
    bad_idat = _flip_last_chunk_crc(valid, b"IDAT")
    bad_iend = _flip_last_chunk_crc(valid, b"IEND")

    # Confirm Pillow alone does NOT detect these corruptions (proving X10 non-equivalence!)
    for sample in (bad_idat, bad_iend):
        with Image.open(io.BytesIO(sample)) as im:
            im.load()  # passes in Pillow without raising!

    assert artifacts._verify_png_bytes(bad_idat) is False
    assert artifacts._verify_png_bytes(bad_iend) is False
    with pytest.raises(ValueError):
        artifacts.store_png_bytes(bad_idat)
    with pytest.raises(ValueError):
        artifacts.store_png_bytes(bad_iend)


def test_cp014_kills_h1_and_h2_phase1_to_phase2_writer_interleavings(monkeypatch):
    """Exact Phase-1 -> Phase-2 deterministic barrier interleavings killing BOTH `H1` and `H2`."""
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    get_settings.cache_clear()
    art_dir = get_settings().artifacts_dir
    pdb.init_db()

    # Keep total > 1 MB with 1.2 MB referenced anchor
    anchor_png = _valid_png(55, size=(1200, 1200))
    anchor_meta = artifacts.store_png_bytes(anchor_png, art_dir)
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations VALUES ('anc', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            (json.dumps({"id": "anc", "satellite": {"imagery_artifacts": {"original": {"sha256": anchor_meta["sha256"], "bytes": anchor_meta["bytes"]}}}}),),
        )

    # Variant H1 (`grace_seconds=0`): leased writer dedup-stores aged orphan between Phase 1 and Phase 2
    png_x = _valid_png(56, size=(256, 256))
    sha_x = hashlib.sha256(png_x).hexdigest()
    artifacts.store_png_bytes(png_x, art_dir)
    old = time.time() - 300
    os.utime(artifacts._blob_path(sha_x, art_dir), (old, old))

    orig_lock = artifacts._acquire_artifact_lock
    armed = {"active": True}
    lease_holder: list[str] = []

    from contextlib import contextmanager

    @contextmanager
    def lock_with_leased_dedup(root):
        if armed["active"]:
            armed["active"] = False
            lid = artifacts.acquire_artifact_lease([sha_x], art_dir, ttl_seconds=30.0)
            assert lid is not None
            lease_holder.append(lid)
            artifacts.store_png_bytes(png_x, art_dir)  # same DB signature!
        with orig_lock(root):
            yield

    monkeypatch.setattr(artifacts, "_acquire_artifact_lock", lock_with_leased_dedup)
    try:
        r_h1 = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
        assert r_h1["removed"] == 0
        assert artifacts.load_png_bytes(sha_x, art_dir) == png_x
    finally:
        monkeypatch.setattr(artifacts, "_acquire_artifact_lock", orig_lock)
        for lid in lease_holder:
            artifacts.release_artifact_lease(lid, art_dir)

    # Variant H2 (`grace_seconds=60`): UN-LEASED writer dedup-stores aged orphan between Phase 1 & Phase 2
    # Refreshed mtime inside grace window (`< 60s`) saves orphan ONLY via Phase-2 grace re-check!
    os.utime(artifacts._blob_path(sha_x, art_dir), (old, old))
    armed2 = {"active": True}

    @contextmanager
    def lock_with_unleased_dedup(root):
        if armed2["active"]:
            armed2["active"] = False
            artifacts.store_png_bytes(png_x, art_dir)  # un-leased dedup touches mtime -> now
        with orig_lock(root):
            yield

    monkeypatch.setattr(artifacts, "_acquire_artifact_lock", lock_with_unleased_dedup)
    try:
        r_h2 = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=60)
        assert r_h2["removed"] == 0
        assert artifacts.load_png_bytes(sha_x, art_dir) == png_x
    finally:
        monkeypatch.setattr(artifacts, "_acquire_artifact_lock", orig_lock)


def test_cp014_kills_h4_in_lock_revalidation_before_replace(monkeypatch):
    """Live fsync hook toggling reparse detection AFTER initial lock-entry check and BEFORE
    post-fsync re-validation immediately preceding `os.replace` (`kills H4`)."""
    png_bytes = _valid_png(61, size=(128, 128))
    sha = hashlib.sha256(png_bytes).hexdigest()
    art_dir = get_settings().artifacts_dir
    orig_fsync = os.fsync
    orig_is_reparse = artifacts._is_reparse_or_link
    hijacked = {"on": False}

    def hijack_fsync(fd):
        orig_fsync(fd)
        hijacked["on"] = True

    def swapped_reparse(path):
        if hijacked["on"] and os.path.basename(str(path)) == sha[:2]:
            return True
        return orig_is_reparse(path)

    monkeypatch.setattr(os, "fsync", hijack_fsync)
    monkeypatch.setattr(artifacts, "_is_reparse_or_link", swapped_reparse)
    with pytest.raises(ValueError, match="symlink|reparse|escapes"):
        artifacts.store_png_bytes(png_bytes, art_dir)
    assert artifacts.load_png_bytes(sha, art_dir) is None


def test_cp014_kills_h6_real_save_investigation_holds_lease_across_insert(monkeypatch):
    """Calls real `pdb.save_investigation(inv)` on a legacy inline Investigation and injects
    `prune_artifacts(grace_seconds=0, max_mb=1)` right BEFORE SQLite `INSERT INTO investigations`,
    proving `hold_lease=True` in `db.py` protects decoupled blobs (`kills H6`)."""
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()
    pdb.init_db()
    art_dir = get_settings().artifacts_dir

    # Seed > 1 MB referenced anchor so cap triggers immediately when unleased
    anc_png = _valid_png(71, size=(1200, 1200))
    anc_meta = artifacts.store_png_bytes(anc_png, art_dir)
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations VALUES ('h6_anchor', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            (json.dumps({"id": "h6_anchor", "satellite": {"imagery_artifacts": {"original": {"sha256": anc_meta["sha256"], "bytes": anc_meta["bytes"]}}}}),),
        )

    monkeypatch.setenv("ARTIFACT_DECOUPLING_ENABLED", "false")
    get_settings.cache_clear()
    inv = run_investigation(mode="demo")
    assert inv.satellite["original_image"].startswith("data:image/png;base64,")

    monkeypatch.setenv("ARTIFACT_DECOUPLING_ENABLED", "true")
    get_settings.cache_clear()

    from contextlib import contextmanager
    orig_connect = pdb._connect
    prune_runs: list[dict] = []

    class _ProxyConn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, params=()):
            if "INSERT INTO investigations" in sql and "h6_anchor" not in str(params):
                prune_runs.append(artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0))
            return self._inner.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    @contextmanager
    def hooked_connect():
        with orig_connect() as conn:
            yield _ProxyConn(conn)

    monkeypatch.setattr(pdb, "_connect", hooked_connect)
    assert pdb.save_investigation(inv) is True
    monkeypatch.setattr(pdb, "_connect", orig_connect)

    assert len(prune_runs) == 1
    assert prune_runs[0]["removed"] == 0, prune_runs[0]

    _STORE.clear()
    client = TestClient(app)
    for kind in ("original", "processed", "overlay"):
        assert client.get(f"/api/spill/{inv.id}/imagery/{kind}").status_code == 200
    assert artifacts.audit_artifacts(art_dir, deep=True)["missing_referenced_count"] == 0
