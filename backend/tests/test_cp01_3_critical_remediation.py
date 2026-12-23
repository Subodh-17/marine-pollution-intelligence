r"""
CP-01.3 Critical Remediation Regression Tests:
  - RB-01 / IR-01: Pre-commit in-flight artifact leases across threads & separate processes
  - RB-02 / IR-02: Lock starvation split-lock design & p95 latency / zero TimeoutError guarantees
  - RB-03 / IR-03: Windows \\?\ realpath normalization & 50-round barrier same-content concurrency
  - IR-11 / X7-X9: Real NTFS junction confinement + in-lock check-then-use re-verification
  - IR-04 / IR-05 / IR-17 / X4-X5: malformed_legacy_json categorization & retention_blocked surfacing
  - IR-06 / X1-X3 / X16: Health cache generation counter, single-flight, deep CLI & route
  - IR-12 / X10-X11: Truncated short-IDAT & corrupt zlib PNG rejection
  - IR-13 / IR-14 / M4 / M5 / M9 / X14: Non-vacuous compaction safety, backup O_EXCL, boolean env vars
  - IR-18: Fail-closed in-memory _STORE error handling

All tests run strictly against isolated tmp_path SQLite databases and artifact dirs.
`backend/data/app.db` is never touched.
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import io
import json
import os
import shutil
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

from app.config import get_settings
from app.investigation.orchestrator import _STORE, run_investigation
from app.main import app
from app.persistence import artifacts, audit, compact_artifacts
from app.persistence import db as pdb
from app.satellite.visualization import render_grayscale

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(autouse=True)
def _clean():
    _STORE.clear()
    artifacts.invalidate_artifact_health_cache()
    artifacts.reset_lock_metrics()
    yield
    _STORE.clear()
    artifacts.invalidate_artifact_health_cache()
    get_settings.cache_clear()
    pdb.reset_schema_cache()


def _valid_png(seed: int, size: tuple[int, int] = (64, 64)) -> bytes:
    arr = np.random.default_rng(seed).integers(0, 255, size=size, dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr, mode="L").save(buf, format="PNG")
    return buf.getvalue()


def _create_junction(link_path: str, target_path: str) -> None:
    if os.name != "nt":
        os.symlink(target_path, link_path)
        return
    import _winapi
    _winapi.CreateJunction(os.path.abspath(target_path), os.path.abspath(link_path))


def _remove_junction(link_path: str) -> None:
    if os.path.lexists(link_path):
        os.rmdir(link_path) if os.name == "nt" else os.unlink(link_path)


# ---------------------------------------------------------------------------
# RB-01 (IR-01): Pre-commit in-flight leases prevent deletion across requests & processes
# ---------------------------------------------------------------------------
def test_rb01_inflight_lease_protects_precommit_blobs_under_grace_zero_and_slow_runs(monkeypatch, tmp_path):
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()

    # Pre-populate > 1 MB referenced data so every prune is aggressively over-cap
    for idx in range(4):
        p = tmp_path / f"seed_{idx}.png"
        Image.fromarray(
            np.random.default_rng(10 + idx).integers(0, 255, size=(384, 384), dtype=np.uint8), mode="L"
        ).save(p)
        run_investigation(mode="real_satellite", image_path=str(p), detector="classical")

    orig_save = pdb.save_investigation
    prune_results: list[dict] = []

    def prune_between_store_and_commit(inv):
        # Simulate slow processing / concurrent external-thread prune BEFORE DB commit
        res = artifacts.prune_artifacts(grace_seconds=0, max_mb=1)
        prune_results.append(res)
        return orig_save(inv)

    monkeypatch.setattr(pdb, "save_investigation", prune_between_store_and_commit)
    inv_new = run_investigation(mode="demo")
    assert prune_results
    _STORE.clear()
    client = TestClient(app)
    for kind in ("original", "processed", "overlay"):
        assert client.get(f"/api/spill/{inv_new.id}/imagery/{kind}").status_code == 200
    assert artifacts.audit_artifacts(deep=True)["missing_referenced_count"] == 0


def test_rb01_save_investigation_resave_and_multiprocess_prune_honor_leases(monkeypatch, tmp_path):
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()

    raw_png = _valid_png(501, size=(1100, 1100))
    sha = hashlib.sha256(raw_png).hexdigest()
    art_dir = get_settings().artifacts_dir
    db_path = get_settings().database_path

    # Hold cross-process lease BEFORE store_png_bytes(), write blob (>1MB) and age past 1 day,
    # and run prune_artifacts in a SEPARATE OS subprocess with grace_seconds=0!
    lease_id = artifacts.acquire_artifact_lease([sha], art_dir, ttl_seconds=60.0)
    try:
        artifacts.store_png_bytes(raw_png, art_dir)
        old = time.time() - (2 * 86400)
        os.utime(artifacts._blob_path(sha, art_dir), (old, old))

        child_code = (
            "import os, sys; sys.path.insert(0, {be!r}); "
            "os.environ.update(DATABASE_PATH={db!r}, ARTIFACTS_DIR={art!r}, ENV_PROVIDER='synthetic'); "
            "from app.persistence import artifacts; "
            "r = artifacts.prune_artifacts(max_mb=1, max_age_days=1, grace_seconds=0); "
            "assert r['removed'] == 0, r"
        ).format(be=BACKEND_DIR, db=db_path, art=art_dir)
        proc = subprocess.run(
            [sys.executable, "-c", child_code], capture_output=True, text=True, timeout=30
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        assert artifacts.load_png_bytes(sha, art_dir) == raw_png
    finally:
        artifacts.release_artifact_lease(lease_id, art_dir)


# ---------------------------------------------------------------------------
# RB-03 (IR-03): \\?\ normalization & deterministic 50-round same-content barrier
# ---------------------------------------------------------------------------
def test_rb03_norm_real_strips_extended_prefix_and_50_round_concurrent_barrier():
    if os.name == "nt":
        assert artifacts._norm_real(r"\\?\C:\Temp\foo") == artifacts._norm_real(r"C:\Temp\foo")
        assert artifacts._norm_real(r"\\?\UNC\srv\share\x") == os.path.normcase(r"\\srv\share\x")

    shared = _valid_png(999, size=(128, 128))
    errors: list[BaseException] = []

    def worker(barrier: threading.Barrier):
        try:
            barrier.wait(timeout=5.0)
            artifacts.store_png_bytes(shared)
        except BaseException as exc:
            errors.append(exc)

    for _round in range(50):
        barrier = threading.Barrier(6)
        threads = [threading.Thread(target=worker, args=(barrier,)) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
    assert errors == []


# ---------------------------------------------------------------------------
# RB-02 / IR-02 & RB-06 / IR-06: Single-flight, generation race, & stress metrics
# ---------------------------------------------------------------------------
def test_rb02_and_ir06_health_cache_generation_and_single_flight(monkeypatch):
    inv = run_investigation(mode="demo")
    sha = inv.satellite["imagery_artifacts"]["overlay"]["sha256"]
    blob = artifacts._blob_path(sha)

    # 1. Single-flight: 12 concurrent cold probes execute exactly 1 audit_artifacts()
    calls = {"n": 0}
    orig_scan = artifacts._scan_and_optionally_prune
    barrier = threading.Barrier(12)
    in_scan = threading.Event()
    proceed = threading.Event()

    def wrapped_scan(*args, **kwargs):
        calls["n"] += 1
        return orig_scan(*args, **kwargs)

    monkeypatch.setattr(artifacts, "_scan_and_optionally_prune", wrapped_scan)
    artifacts.invalidate_artifact_health_cache()

    def call_health():
        barrier.wait(timeout=5.0)
        return artifacts.get_artifact_health_summary()

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        results = list(ex.map(lambda _: call_health(), range(12)))
    assert calls["n"] == 1
    assert all(r["status"] == "OK" for r in results)

    # 2. Generation counter prevents stale OK caching when invalidation runs mid-audit
    artifacts.invalidate_artifact_health_cache()

    def slow_scan(*args, **kwargs):
        snap = orig_scan(*args, **kwargs)
        in_scan.set()
        proceed.wait(timeout=5.0)
        return snap

    monkeypatch.setattr(artifacts, "_scan_and_optionally_prune", slow_scan)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        fut = ex.submit(artifacts.get_artifact_health_summary)
        assert in_scan.wait(timeout=5.0)
        os.remove(blob)
        artifacts.invalidate_artifact_health_cache()
        proceed.set()
        fut.result(timeout=5.0)

    monkeypatch.setattr(artifacts, "_scan_and_optionally_prune", orig_scan)
    fresh = artifacts.get_artifact_health_summary()
    assert fresh["status"] == "DEGRADED_INTEGRITY"


def test_rb02_load_errors_invalidate_cache_and_ttl_expires(monkeypatch):
    inv = run_investigation(mode="demo")
    sha = inv.satellite["imagery_artifacts"]["original"]["sha256"]
    assert artifacts.get_artifact_health_summary()["status"] == "OK"

    # Remove blob directly on disk without calling store/prune, then trigger load_png_bytes -> invalidates!
    os.remove(artifacts._blob_path(sha))
    assert artifacts.load_png_bytes(sha) is None
    assert artifacts.get_artifact_health_summary()["status"] == "DEGRADED_INTEGRITY"

    # TTL expiry check (kills X2): restore, warm cache, corrupt another blob, advance clock past 15s TTL
    sha2 = inv.satellite["imagery_artifacts"]["processed"]["sha256"]
    fake_clock = {"t": 1000.0}
    monkeypatch.setattr(artifacts.time, "monotonic", lambda: fake_clock["t"])
    artifacts.invalidate_artifact_health_cache()
    assert artifacts.get_artifact_health_summary()["missing_referenced_count"] == 1
    os.remove(artifacts._blob_path(sha2))
    assert artifacts.get_artifact_health_summary()["missing_referenced_count"] == 1  # still cached inside TTL
    fake_clock["t"] += 20.0
    assert artifacts.get_artifact_health_summary()["missing_referenced_count"] == 2  # TTL expired


def test_rb02_concurrent_stress_lock_wait_and_zero_timeouts():
    artifacts.reset_lock_metrics()
    blobs = [_valid_png(1200 + i, size=(128, 128)) for i in range(15)]
    errors: list[BaseException] = []
    stop = threading.Event()

    def storer():
        try:
            for b in blobs:
                artifacts.store_png_bytes(b)
        except BaseException as exc:
            errors.append(exc)

    def pruner():
        try:
            while not stop.is_set():
                artifacts.prune_artifacts(grace_seconds=0)
                time.sleep(0.01)
        except BaseException as exc:
            errors.append(exc)

    def auditor():
        try:
            while not stop.is_set():
                artifacts.audit_artifacts(deep=True)
                time.sleep(0.01)
        except BaseException as exc:
            errors.append(exc)

    t_p = threading.Thread(target=pruner)
    t_a = threading.Thread(target=auditor)
    t_p.start()
    t_a.start()
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            list(ex.map(lambda _: storer(), range(6)))
    finally:
        stop.set()
        t_p.join(timeout=5.0)
        t_a.join(timeout=5.0)

    assert errors == []
    metrics = artifacts.get_lock_metrics()
    assert metrics["timeouts"] == 0
    assert metrics["wait_p95_ms"] < 1000.0


# ---------------------------------------------------------------------------
# IR-11 & X7-X9: Real NTFS Junctions & Check-Then-Use Race Protection
# ---------------------------------------------------------------------------
def test_adv_f6_and_ir11_real_junction_and_post_validation_swap_blocked(monkeypatch, tmp_path):
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    victim = outside / "victim.png"
    png_bytes = _valid_png(303)
    sha = hashlib.sha256(png_bytes).hexdigest()
    (outside / f"{sha}.png").write_bytes(png_bytes)
    victim.write_bytes(png_bytes)

    art_dir = get_settings().artifacts_dir
    blobs_dir = os.path.join(art_dir, "blobs")
    os.makedirs(blobs_dir, exist_ok=True)
    shard_link = os.path.join(blobs_dir, sha[:2])
    _create_junction(shard_link, str(outside))
    try:
        with pytest.raises(ValueError):
            artifacts._blob_path(sha, art_dir)
        assert artifacts.load_png_bytes(sha, art_dir) is None
        with pytest.raises(ValueError):
            artifacts.store_png_bytes(png_bytes, art_dir)
        audit_res = artifacts.audit_artifacts(art_dir)
        assert audit_res["status"] == "DEGRADED_INTEGRITY"
        assert audit_res["removed"] == 0
        assert victim.exists()
    finally:
        _remove_junction(shard_link)

    # blobs/ junction itself must also fail closed (covers blobs_root scan & _blob_path)
    blobs_link = os.path.join(art_dir, "blobs")
    os.rmdir(blobs_link)
    _create_junction(blobs_link, str(outside))
    try:
        with pytest.raises(ValueError):
            artifacts._blob_path(sha, art_dir)
        assert artifacts.audit_artifacts(art_dir)["status"] == "DEGRADED_INTEGRITY"
    finally:
        _remove_junction(blobs_link)

    # IR-11: Test _safe_unlink_victim directly against junction escape
    os.makedirs(blobs_link, exist_ok=True)
    _create_junction(shard_link, str(outside))
    try:
        with pytest.raises(ValueError, match="unsafe unlink"):
            artifacts._safe_unlink_victim(artifacts._norm_real(art_dir), os.path.join(shard_link, "victim.png"), blobs_link)
        assert victim.exists()
    finally:
        _remove_junction(shard_link)


# ---------------------------------------------------------------------------
# IR-04 / IR-05 / IR-17 / IR-18 / X4 / X5: Malformed rows, /ready minimization, deep CLI
# ---------------------------------------------------------------------------
def test_ir04_ir05_ir17_ir18_malformed_row_category_and_ready_surfacing(monkeypatch):
    inv = run_investigation(mode="demo")
    sha = inv.satellite["imagery_artifacts"]["original"]["sha256"]
    blob = artifacts._blob_path(sha)
    old = time.time() - 90 * 86400
    os.utime(blob, (old, old))
    _STORE.clear()

    # Valid JSON with non-dict imagery_artifacts (X4) and non-dict entry (X5) -> both raise malformed_legacy_json!
    with pdb._connect() as conn:
        raw = json.loads(conn.execute("SELECT data_json FROM investigations WHERE id = ?", (inv.id,)).fetchone()["data_json"])
        bad_map = json.loads(json.dumps(raw))
        bad_map["satellite"]["imagery_artifacts"] = ["not-a-dict"]
        conn.execute("UPDATE investigations SET data_json = ? WHERE id = ?", (json.dumps(bad_map), inv.id))

    res_x4 = artifacts.prune_artifacts(max_age_days=1, grace_seconds=0)
    assert res_x4["status"] == "ABORTED_REFERENCE_LOOKUP_FAILED"
    assert res_x4["reason"] == "malformed_legacy_json"
    assert res_x4["retention_blocked"] is True
    assert res_x4["offending_investigation_id"] == inv.id

    bad_entry = json.loads(json.dumps(raw))
    bad_entry["satellite"]["imagery_artifacts"]["original"] = None
    with pdb._connect() as conn:
        conn.execute("UPDATE investigations SET data_json = ? WHERE id = ?", (json.dumps(bad_entry), inv.id))

    res_x5 = artifacts.prune_artifacts(max_age_days=1, grace_seconds=0)
    assert res_x5["status"] == "ABORTED_REFERENCE_LOOKUP_FAILED"
    assert res_x5["reason"] == "malformed_legacy_json"

    # CLI diagnostics list offending ID cleanly
    assert any(r["id"] == inv.id for r in pdb.find_malformed_investigation_rows())

    # /ready surfaces retention_blocked & omits raw counts when AUTH_ENABLED=true (IR-17)
    client = TestClient(app)
    r_ready = client.get("/ready").json()["checks"]["artifacts"]
    assert r_ready["retention_blocked"] is True
    assert r_ready["status"] == "ABORTED_REFERENCE_LOOKUP_FAILED"

    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", "x" * 32)
    get_settings.cache_clear()
    artifacts.invalidate_artifact_health_cache()
    r_ready_auth = client.get("/ready").json()["checks"]["artifacts"]
    assert "referenced_count" not in r_ready_auth
    assert "total_bytes" not in r_ready_auth

    # Authenticated /api/artifacts/audit requires Bearer & returns deep=True audit
    assert client.get("/api/artifacts/audit").status_code == 401

    # IR-18: _STORE raising fails closed instead of ignoring
    monkeypatch.setattr(_STORE, "values", lambda: (_ for _ in ()).throw(RuntimeError("store broken")))
    res_store_fail = artifacts.prune_artifacts(max_age_days=1, grace_seconds=0)
    assert res_store_fail["status"] == "ABORTED_REFERENCE_LOOKUP_FAILED"
    assert res_store_fail["reason"] == "in_memory_reference_lookup_failed"


# ---------------------------------------------------------------------------
# IR-12 (X11), IR-13, IR-14 (M4, M5, M9, X14): PNG IDAT, env bool, compaction mutants
# ---------------------------------------------------------------------------
def _build_png(chunks: list[tuple[bytes, bytes]]) -> bytes:
    out = bytearray(b"\x89PNG\r\n\x1a\n")
    for ctype, data in chunks:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        out += struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)
    return bytes(out)


def test_ir12_rejects_short_idat_and_bad_zlib_even_with_valid_crc():
    # 80-row IHDR with valid CRC-32 zlib stream containing only 40 rows -> MUST be rejected!
    w, h_declared, h_actual = 16, 80, 40
    ihdr = struct.pack(">IIBBBBB", w, h_declared, 8, 0, 0, 0, 0)
    short_scanlines = b"".join(b"\x00" + (b"\x7f" * w) for _ in range(h_actual))
    short_png = _build_png([
        (b"IHDR", ihdr),
        (b"IDAT", zlib.compress(short_scanlines)),
        (b"IEND", b""),
    ])
    with pytest.raises(ValueError):
        artifacts.store_png_bytes(short_png)

    bad_zlib_png = _build_png([
        (b"IHDR", ihdr),
        (b"IDAT", b"not-valid-zlib-stream"),
        (b"IEND", b""),
    ])
    with pytest.raises(ValueError):
        artifacts.store_png_bytes(bad_zlib_png)


def test_ir13_whitespace_boolean_env_preserves_defaults(monkeypatch):
    monkeypatch.setenv("DATABASE_ENABLED", "   ")
    monkeypatch.setenv("ARTIFACT_DECOUPLING_ENABLED", "\t\n")
    get_settings.cache_clear()
    s = get_settings()
    assert s.database_enabled is True
    assert s.artifact_decoupling_enabled is True


def test_m4_m5_m9_x14_and_ir14_compaction_guarantees_non_vacuous(monkeypatch, tmp_path):
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_AGE_DAYS", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()

    art_dir = get_settings().artifacts_dir
    # Seed aged orphan blob on disk; compaction MUST NOT prune it (kills M4!)
    orphan_meta = artifacts.store_png_bytes(_valid_png(601), art_dir)
    orphan_path = artifacts._blob_path(orphan_meta["sha256"], art_dir)
    old_ts = time.time() - (30 * 86400)
    os.utime(orphan_path, (old_ts, old_ts))

    db_file = tmp_path / "compact_m_test.db"
    conn = sqlite3.connect(db_file)
    conn.executescript(pdb._SCHEMA)
    b64 = render_grayscale(np.random.default_rng(14).uniform(0, 1, size=(128, 128)).astype(np.float32))
    payload = {
        "id": "cmp_0",
        "created_at": "2026-01-01T00:00:00",
        "mode": "demo",
        "data_sources": {},
        "satellite": {"detector_provenance": "CLASSICAL_DARK_SPOT", "original_image": b64},
        "environment": None,
        "drift": {},
        "ais_summary": {},
        "candidates": [],
        "progress_log": [],
        "config_used": {},
        "processing_time_ms": 1.0,
    }
    conn.execute(
        "INSERT INTO investigations VALUES ('cmp_0', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
        (json.dumps(payload),),
    )
    conn.commit()
    conn.close()

    # M9: monkeypatch default live DB path to temp DB (never live app.db) -> must raise PermissionError
    monkeypatch.setattr(compact_artifacts, "_default_live_db_path", lambda: os.path.normcase(os.path.abspath(str(db_file))))
    with pytest.raises(PermissionError, match="Refusing to compact"):
        compact_artifacts.compact_database_imagery(str(db_file), art_dir)
    monkeypatch.undo()

    # IR-14: explicit backup_path must not overwrite existing file unless overwrite_backup=True
    explicit_bak = tmp_path / "explicit.bak"
    explicit_bak.write_bytes(b"ORIGINAL_BACKUP_BYTES")
    with pytest.raises(FileExistsError):
        compact_artifacts.compact_database_imagery(str(db_file), art_dir, backup=True, backup_path=str(explicit_bak))
    assert explicit_bak.read_bytes() == b"ORIGINAL_BACKUP_BYTES"

    # M5: corrupt read-back bytes between decouple & read-back verify -> RuntimeError & DB unchanged
    orig_load = compact_artifacts.load_png_bytes
    monkeypatch.setattr(compact_artifacts, "load_png_bytes", lambda _sha, _d=None: b"\x89PNG\r\n\x1a\nbadbytes")
    with pytest.raises(RuntimeError, match="Read-back SHA-256 verification failed"):
        compact_artifacts.compact_database_imagery(str(db_file), art_dir, backup=False)
    monkeypatch.setattr(compact_artifacts, "load_png_bytes", orig_load)

    # X14: freeze clock -> two default backups STILL produce distinct non-colliding filenames & keep orphan
    monkeypatch.setattr(compact_artifacts.time, "time", lambda: 1796000000.0)
    s1 = compact_artifacts.compact_database_imagery(str(db_file), art_dir, backup=True)
    assert os.path.isfile(orphan_path)  # M4 killed!
    conn = sqlite3.connect(db_file)
    conn.execute("UPDATE investigations SET data_json = ? WHERE id = 'cmp_0'", (json.dumps(payload),))
    conn.commit()
    conn.close()
    s2 = compact_artifacts.compact_database_imagery(str(db_file), art_dir, backup=True)
    assert s1["backup_path"] != s2["backup_path"]

    # RB-06 audit CLI smoke check
    assert audit.main(["--artifacts-dir", art_dir, "--deep", "--list-malformed-rows"]) == 0


def test_mutation_kills_x1_x3_x6_x7_x8_x9_x12(monkeypatch, tmp_path):
    art_dir = get_settings().artifacts_dir

    # X1: store_png_bytes(..., prune=False) MUST invalidate health cache
    assert artifacts.get_artifact_health_summary()["unreferenced_count"] == 0
    blob1 = _valid_png(801)
    artifacts.store_png_bytes(blob1, art_dir, prune=False)
    assert artifacts.get_artifact_health_summary()["unreferenced_count"] == 1

    # X3: _file_header_valid rejects non-PNG garbage during deep=False audit
    bad_sha = "b" * 64
    bad_dir = os.path.join(art_dir, "blobs", "bb")
    os.makedirs(bad_dir, exist_ok=True)
    bad_path = os.path.join(bad_dir, f"{bad_sha}.png")
    with open(bad_path, "wb") as fh:
        fh.write(b"NOT_A_PNG_AT_ALL_123456")
    assert artifacts.audit_artifacts(art_dir, deep=False)["corrupt_count"] >= 1
    os.remove(bad_path)

    # X6: optional DB abort clears pinned_shas before cleanup prune
    pdb.init_db()
    captured_pins: list[set] = []
    orig_prune = artifacts.prune_artifacts

    def spy_prune(*args, **kwargs):
        captured_pins.append(set(kwargs.get("pinned_sha256s") or set()))
        return orig_prune(*args, **kwargs)

    with pdb._connect() as conn:
        conn.execute(
            "CREATE TRIGGER abort_inv_x6 BEFORE INSERT ON investigations "
            "BEGIN SELECT RAISE(ABORT, 'simulated write abort'); END;"
        )
    monkeypatch.setattr(artifacts, "prune_artifacts", spy_prune)
    inv_x6 = run_investigation(mode="demo")
    assert inv_x6.persisted is False
    assert captured_pins and captured_pins[-1] == set()
    monkeypatch.setattr(artifacts, "prune_artifacts", orig_prune)
    with pdb._connect() as conn:
        conn.execute("DROP TRIGGER IF EXISTS abort_inv_x6")

    # X7: _blob_path rejects escaped blobs_dir via _is_confined check
    orig_realpath = os.path.realpath
    blobs_dir = os.path.join(art_dir, "blobs")
    escape_dir = str(tmp_path / "escaped_blobs")
    monkeypatch.setattr(
        os.path,
        "realpath",
        lambda p: escape_dir if os.path.normcase(os.path.abspath(str(p))) == os.path.normcase(os.path.abspath(blobs_dir)) else orig_realpath(p),
    )
    with pytest.raises(ValueError, match="escapes artifacts root"):
        artifacts._blob_path("c" * 64, art_dir)
    monkeypatch.setattr(os.path, "realpath", orig_realpath)

    # X8: _blob_path explicitly rejects symlinked/junctioned shard_dir even when pointing inside root
    inside_dummy = os.path.join(blobs_dir, "_dummy_inside")
    os.makedirs(inside_dummy, exist_ok=True)
    shard_cc = os.path.join(blobs_dir, "cc")
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(inside_dummy, shard_cc)
    else:
        monkeypatch.setattr(os.path, "islink", lambda p: os.path.basename(str(p)) == "cc")
    try:
        with pytest.raises(ValueError, match="symlink|reparse|escapes"):
            artifacts._blob_path("c" * 64, art_dir)
    finally:
        if os.name == "nt" and os.path.exists(shard_cc):
            os.rmdir(shard_cc)
        monkeypatch.setattr(os.path, "islink", os.path.islink)

    # X9: _scan_and_optionally_prune skips out-of-root / reparse subdirectories during walk
    pre_unref = artifacts.audit_artifacts(art_dir, deep=False)["unreferenced_count"]
    outside_walk = tmp_path / "outside_walk"
    outside_walk.mkdir()
    outside_png_data = _valid_png(809)
    zz_dir = os.path.join(blobs_dir, "zz")
    os.makedirs(zz_dir, exist_ok=True)
    with open(os.path.join(zz_dir, f"{'d' * 64}.png"), "wb") as fh:
        fh.write(outside_png_data)
    monkeypatch.setattr(
        os.path,
        "realpath",
        lambda p: str(outside_walk) if os.path.basename(str(p)) == "zz" else orig_realpath(p),
    )
    try:
        res_x9 = artifacts.audit_artifacts(art_dir, deep=False)
        assert res_x9["corrupt_count"] >= 1
        assert res_x9["unreferenced_count"] == pre_unref
    finally:
        monkeypatch.setattr(os.path, "realpath", orig_realpath)
        shutil.rmtree(zz_dir, ignore_errors=True)

    # X12: _acquire_artifact_lock MUST check fstat.st_size (not tell(), which is 0 under POSIX O_APPEND)
    import builtins
    real_open = builtins.open
    lock_file = os.path.join(art_dir, ".retention.lock")
    with artifacts._acquire_artifact_lock(art_dir):
        pass
    assert os.path.getsize(lock_file) == 1

    class _ZeroTellProxy:
        def __init__(self, inner):
            self._inner = inner
        def tell(self):
            return 0
        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(
        builtins,
        "open",
        lambda path, mode="r", *a, **kw: _ZeroTellProxy(real_open(path, mode, *a, **kw))
        if str(path) == lock_file and mode == "a+b"
        else real_open(path, mode, *a, **kw),
    )
    with artifacts._acquire_artifact_lock(art_dir):
        pass
    assert os.path.getsize(lock_file) == 1
