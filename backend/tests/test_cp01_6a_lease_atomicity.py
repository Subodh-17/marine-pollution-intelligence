r"""
CP-01.6A Regression Tests — Atomic Artifact Lease Updates & Windows Write Reliability:
  - Test A (F01): Renewal vs concurrent extension (in-process & cross-process)
  - Test B (F01/F02/F09): 100+ legacy row compaction (1.5s `ttl`) vs separate-process pruning (`max_mb=1, grace=0`) x 20 repetitions
  - Test C (F02): Bounded selective retry for Windows `os.replace` transient errors (WinError 5, 32, 33) + permanent fast-fail + Windows concurrent reader check
  - Test D (F09): Renewal vs release race (pre-publish, queued late heartbeat, and cross-process release)

All tests use isolated `tmp_path` SQLite DBs and artifact directories. `backend/data/app.db` is never touched.
"""
from __future__ import annotations

import base64
import errno
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time

import numpy as np
import pytest
from PIL import Image

from app.config import get_settings
from app.investigation.orchestrator import _STORE
from app.persistence import artifacts, compact_artifacts, db as pdb

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


@pytest.fixture(autouse=True)
def _isolated_cp016a_env(tmp_path, monkeypatch):
    art_dir = tmp_path / "artifacts"
    db_file = tmp_path / "test_cp016a.db"
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_PATH", str(db_file))
    monkeypatch.setenv("ARTIFACTS_DIR", str(art_dir))
    monkeypatch.setenv("ARTIFACT_DECOUPLING_ENABLED", "true")
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    artifacts.invalidate_artifact_health_cache()
    artifacts.reset_lock_metrics()
    _STORE.clear()
    yield
    _STORE.clear()
    artifacts.invalidate_artifact_health_cache()
    artifacts.reset_lock_metrics()
    pdb.reset_schema_cache()
    get_settings.cache_clear()


def _png_bytes(seed: int, size: tuple[int, int] = (72, 72)) -> bytes:
    rng = np.random.default_rng(seed)
    arr = rng.integers(0, 255, size=size, dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr, mode="L").save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


def _png_data_uri(raw: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


def _sha256_of(seed: int) -> str:
    return hashlib.sha256(f"cp016a-sha-{seed}".encode("utf-8")).hexdigest()


def _win_os_error(winerror: int, msg: str = "transient win32 error") -> OSError:
    if os.name == "nt":
        return PermissionError(errno.EACCES, msg, None, winerror)
    exc = PermissionError(errno.EACCES, msg)
    exc.winerror = winerror  # type: ignore[attr-defined]
    return exc


def _seed_legacy_inline_db(
    db_path: str,
    row_count: int,
    *,
    seed_offset: int = 0,
    size: tuple[int, int] = (80, 80),
) -> dict[str, dict[str, str]]:
    conn = sqlite3.connect(db_path)
    conn.executescript(pdb._SCHEMA)
    expected: dict[str, dict[str, str]] = {}
    for idx in range(row_count):
        rid = f"cmp_{seed_offset}_{idx:03d}"
        sat = {"detector_provenance": "CLASSICAL_DARK_SPOT"}
        row_shas: dict[str, str] = {}
        for k_idx, field_name in enumerate(("original_image", "processed_image", "detection_overlay")):
            raw = _png_bytes(100_000 + seed_offset * 1000 + idx * 10 + k_idx, size=size)
            sat[field_name] = _png_data_uri(raw)
            row_shas[field_name] = hashlib.sha256(raw).hexdigest()
        payload = {
            "id": rid,
            "created_at": f"2026-02-01T00:00:{idx % 60:02d}",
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
# Test A (F01): Renewal versus extension (in-process & cross-process)
# ---------------------------------------------------------------------------
def test_cp016a_test_a_renewal_vs_extension_preserves_added_image_in_memory_and_disk(monkeypatch):
    art_dir = get_settings().artifacts_dir
    sha_1 = _sha256_of(1)
    sha_2 = _sha256_of(2)

    lease_id = artifacts.acquire_artifact_lease([sha_1], art_dir, ttl_seconds=10.0)
    assert lease_id is not None

    try:
        orig_write = artifacts._write_lease_file_atomically
        renew_paused = threading.Event()
        resume_renew = threading.Event()
        extend_done = threading.Event()
        renew_tid_holder: dict[str, int | None] = {"tid": None}
        results: dict[str, object] = {}

        def hooked_write(root, norm_root, lid, shas, expires_at):
            if lid == lease_id and threading.get_ident() == renew_tid_holder["tid"] and not renew_paused.is_set():
                renew_paused.set()
                resume_renew.wait(timeout=1.5)
            return orig_write(root, norm_root, lid, shas, expires_at)

        monkeypatch.setattr(artifacts, "_write_lease_file_atomically", hooked_write)

        def run_renew():
            renew_tid_holder["tid"] = threading.get_ident()
            try:
                results["renew"] = artifacts.renew_artifact_lease(lease_id, art_dir, ttl_seconds=25.0)
            except BaseException as exc:
                results["renew_exc"] = exc

        def run_extend():
            try:
                results["extend"] = artifacts.extend_artifact_lease(lease_id, [sha_2], art_dir)
            except BaseException as exc:
                results["extend_exc"] = exc
            finally:
                extend_done.set()

        t_renew = threading.Thread(target=run_renew)
        t_extend = threading.Thread(target=run_extend)
        t_renew.start()
        assert renew_paused.wait(timeout=5.0)

        t_extend.start()
        # Before the fix, extend finishes while renew is paused and renew then overwrites with stale snapshot.
        # After the fix, extend blocks cleanly on the lease lock until renew finishes publishing, without deadlock.
        extend_done.wait(timeout=0.25)
        resume_renew.set()

        t_renew.join(timeout=5.0)
        t_extend.join(timeout=5.0)
        assert not t_renew.is_alive()
        assert not t_extend.is_alive()
        assert "renew_exc" not in results
        assert "extend_exc" not in results
        assert results.get("renew") is True
        assert results.get("extend") is True

        # Verify BOTH in-memory and on-disk authoritative state preserve sha_2
        lease_file = os.path.join(art_dir, ".leases", f"{lease_id}.json")
        assert os.path.isfile(lease_file)
        with open(lease_file, "r", encoding="utf-8") as fh:
            disk_shas = set(json.load(fh)["shas"])
        assert {sha_1, sha_2}.issubset(disk_shas), f"Disk lease dropped sha_2: {disk_shas}"

        with artifacts._LEASE_LOCK:
            mem_entry = artifacts._INFLIGHT_LEASES.get(lease_id)
        assert mem_entry is not None
        assert {sha_1, sha_2}.issubset(mem_entry[1]), f"In-memory lease dropped sha_2: {mem_entry[1]}"
    finally:
        artifacts.release_artifact_lease(lease_id, art_dir)


def test_cp016a_test_a_cross_process_extension_preserved_across_renewal():
    """Separate process extends an existing lease on disk; owner process renewal must merge & preserve it."""
    art_dir = get_settings().artifacts_dir
    sha_1 = _sha256_of(11)
    sha_2 = _sha256_of(12)

    lease_id = artifacts.acquire_artifact_lease([sha_1], art_dir, ttl_seconds=10.0)
    assert lease_id is not None
    try:
        ext_code = (
            f"import os, sys; sys.path.insert(0, {BACKEND_DIR!r}); "
            f"os.environ.update(ARTIFACTS_DIR={art_dir!r}, DATABASE_ENABLED='false', ENV_PROVIDER='synthetic'); "
            "from app.persistence import artifacts; "
            f"ok = artifacts.extend_artifact_lease({lease_id!r}, [{sha_2!r}], {art_dir!r}); "
            "assert ok, 'cross-process extend failed'"
        )
        proc = subprocess.run([sys.executable, "-c", ext_code], capture_output=True, text=True, timeout=20)
        assert proc.returncode == 0, proc.stderr + proc.stdout

        assert artifacts.renew_artifact_lease(lease_id, art_dir, ttl_seconds=20.0) is True

        lease_file = os.path.join(art_dir, ".leases", f"{lease_id}.json")
        with open(lease_file, "r", encoding="utf-8") as fh:
            disk_shas = set(json.load(fh)["shas"])
        assert {sha_1, sha_2}.issubset(disk_shas)
        with artifacts._LEASE_LOCK:
            mem_entry = artifacts._INFLIGHT_LEASES.get(lease_id)
        assert mem_entry is not None and {sha_1, sha_2}.issubset(mem_entry[1])
    finally:
        artifacts.release_artifact_lease(lease_id, art_dir)


# ---------------------------------------------------------------------------
# Test B (F01 / F02 / F09): Real compaction vs separate-process pruning stress
# ---------------------------------------------------------------------------
def test_cp016a_test_b_compaction_100_rows_short_ttl_vs_separate_process_prune_20_reps(monkeypatch, tmp_path):
    """Compacts >=100 legacy rows per iteration with a 1.5s ttl under concurrent/COMMIT-boundary
    separate-process pruning (max_mb=1, grace=0) across 20 repetitions with zero missing images."""
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()

    # Short, but a busy machine can pause a thread for some tenths of a second, and an expired lease rightly stops compaction
    orig_acquire = artifacts.acquire_artifact_lease

    def short_ttl_acquire(sha256s, artifacts_dir=None, *, ttl_seconds=None, allow_empty=False, auto_renew=False):
        eff = 1.5 if ttl_seconds is None or ttl_seconds > 1.5 else ttl_seconds
        return orig_acquire(
            sha256s,
            artifacts_dir,
            ttl_seconds=eff,
            allow_empty=allow_empty,
            auto_renew=auto_renew,
        )

    monkeypatch.setattr(artifacts, "acquire_artifact_lease", short_ttl_acquire)
    monkeypatch.setattr(compact_artifacts, "acquire_artifact_lease", short_ttl_acquire)

    # Persistent separate-process pruner so 20 repetitions stay crisp while still running real cross-process prunes
    worker_script = (
        f"import json, os, sys; sys.path.insert(0, {BACKEND_DIR!r})\n"
        "os.environ.update(ENV_PROVIDER='synthetic', ARTIFACT_RETENTION_MAX_MB='1', ARTIFACT_ORPHAN_GRACE_SECONDS='0')\n"
        "from app.config import get_settings\n"
        "from app.persistence import artifacts, db as pdb\n"
        "for line in sys.stdin:\n"
        "  req = json.loads(line)\n"
        "  os.environ['DATABASE_PATH'] = req['db']\n"
        "  os.environ['ARTIFACTS_DIR'] = req['art']\n"
        "  get_settings.cache_clear()\n"
        "  pdb.reset_schema_cache()\n"
        "  res = artifacts.prune_artifacts(req['art'], max_mb=1, max_age_days=1, grace_seconds=0)\n"
        "  print('PRUNE_RESULT:' + json.dumps(res), flush=True)\n"
    )
    pruner_proc = subprocess.Popen(
        [sys.executable, "-c", worker_script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert pruner_proc.stdin is not None and pruner_proc.stdout is not None

    def run_proc_prune(db_path: str, art_dir: str) -> dict:
        pruner_proc.stdin.write(json.dumps({"db": db_path, "art": art_dir}) + "\n")
        pruner_proc.stdin.flush()
        while True:
            out_line = pruner_proc.stdout.readline()
            assert out_line, f"Pruner subprocess exited unexpectedly: {pruner_proc.stderr.read()}"
            if out_line.startswith("PRUNE_RESULT:"):
                return json.loads(out_line[len("PRUNE_RESULT:"):])

    orig_connect = sqlite3.connect
    try:
        for rep in range(20):
            art_dir = str(tmp_path / f"stress_art_{rep}")
            db_file = str(tmp_path / f"stress_db_{rep}.db")
            monkeypatch.setenv("ARTIFACTS_DIR", art_dir)
            monkeypatch.setenv("DATABASE_PATH", db_file)
            monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
            monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
            get_settings.cache_clear()
            pdb.reset_schema_cache()

            expected = _seed_legacy_inline_db(db_file, row_count=100, seed_offset=rep, size=(80, 80))
            assert len(expected) == 100

            # Seed > 1 MB referenced anchor so max_mb=1 cap triggers aggressively from the start
            anchor_png = _png_bytes(50_000 + rep, size=(1200, 1200))
            anchor_meta = artifacts.store_png_bytes(anchor_png, art_dir)
            with pdb._connect() as conn:
                conn.execute(
                    "INSERT INTO investigations VALUES (?, '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
                    (
                        f"anchor_{rep}",
                        json.dumps(
                            {
                                "id": f"anchor_{rep}",
                                "created_at": "2026-01-01",
                                "mode": "demo",
                                "satellite": {
                                    "imagery_artifacts": {
                                        "original": {"sha256": anchor_meta["sha256"], "bytes": anchor_meta["bytes"]}
                                    }
                                },
                            }
                        ),
                    ),
                )

            commit_prune_res: list[dict] = []
            commit_hooked = {"done": False}
            concurrent_prune_errors: list[BaseException] = []
            stop_bg_prune = threading.Event()

            class _CommitBoundaryProxy:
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
                    if sql.strip().upper().startswith("COMMIT") and not commit_hooked["done"]:
                        commit_hooked["done"] = True
                        # Wait past the TTL right at COMMIT boundary so lease preservation is proven
                        time.sleep(1.8)
                        commit_prune_res.append(run_proc_prune(db_file, art_dir))
                    return self._inner.execute(sql, *args, **kwargs)

                def __getattr__(self, name):
                    return getattr(self._inner, name)

            monkeypatch.setattr(
                compact_artifacts.sqlite3,
                "connect",
                lambda *a, **kw: (
                    _CommitBoundaryProxy(orig_connect(*a, **kw))
                    if a and os.path.abspath(str(a[0])) == os.path.abspath(db_file)
                    else orig_connect(*a, **kw)
                ),
            )

            # Also fire standalone subprocess prunes during compaction batches on selected reps
            def bg_subproc_pruner():
                try:
                    while not stop_bg_prune.is_set():
                        _spawn_separate_process_prune(db_file, art_dir, max_mb=1, grace_seconds=0)
                        time.sleep(0.05)
                except BaseException as exc:
                    concurrent_prune_errors.append(exc)

            bg_thread = threading.Thread(target=bg_subproc_pruner) if rep % 5 == 0 else None
            if bg_thread is not None:
                bg_thread.start()

            try:
                summary = compact_artifacts.compact_database_imagery(
                    db_file, art_dir, backup=False, allow_custom_artifacts_dir=True
                )
            finally:
                stop_bg_prune.set()
                if bg_thread is not None:
                    bg_thread.join(timeout=15.0)
                monkeypatch.setattr(compact_artifacts.sqlite3, "connect", orig_connect)

            assert not concurrent_prune_errors, concurrent_prune_errors
            assert commit_hooked["done"] is True
            assert summary["rows_compacted"] == 100
            assert len(commit_prune_res) == 1
            assert commit_prune_res[0]["removed"] == 0, commit_prune_res[0]

            # Every committed investigation must still resolve all 3 existing images cleanly
            conn = orig_connect(db_file)
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute("SELECT id, data_json FROM investigations WHERE id LIKE 'cmp_%'").fetchall()
            finally:
                conn.close()
            assert len(rows) == 100
            for row in rows:
                doc = json.loads(row["data_json"])
                assert "_cp013_lease_id" not in doc
                for kind, field in artifacts.IMAGERY_KINDS.items():
                    blob = artifacts.resolve_investigation_imagery_bytes(doc, kind, art_dir)
                    assert blob is not None, f"rep={rep} inv={row['id']} missing {kind}"
                    assert hashlib.sha256(blob).hexdigest() == expected[row["id"]][field]

            # Released lease must stay gone
            ldir = os.path.join(art_dir, ".leases")
            active_jsons = [f for f in os.listdir(ldir) if not f.startswith(".") and f.endswith(".json")] if os.path.isdir(ldir) else []
            assert active_jsons == [], f"rep={rep} leftover lease files: {active_jsons}"

            # Deep audit must return OK with zero missing referenced artifacts
            monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "100")
            get_settings.cache_clear()
            deep = artifacts.audit_artifacts(art_dir, deep=True)
            assert deep["status"] == "OK", (rep, deep)
            assert deep["missing_referenced_count"] == 0, (rep, deep)
    finally:
        try:
            pruner_proc.stdin.close()
        except Exception:
            pass
        pruner_proc.wait(timeout=10)


def test_auto_renewed_lease_is_still_usable_after_its_ttl():
    art_dir = get_settings().artifacts_dir
    lease_id = artifacts.acquire_artifact_lease([_sha256_of(190)], art_dir, ttl_seconds=1.5, auto_renew=True)
    try:
        time.sleep(2.0)
        assert artifacts.extend_artifact_lease(lease_id, [_sha256_of(191)], art_dir) is True
    finally:
        artifacts.release_artifact_lease(lease_id, art_dir)


# ---------------------------------------------------------------------------
# Test C (F02): Windows replacement retry (WinError 5, 32, 33 + permanent fast-fail)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("winerr", [5, 32, 33])
def test_cp016a_test_c_transient_windows_replace_errors_recover_with_bounded_backoff(monkeypatch, winerr):
    art_dir = get_settings().artifacts_dir
    sha_1 = _sha256_of(201 + winerr)
    lease_id = artifacts.acquire_artifact_lease([sha_1], art_dir, ttl_seconds=10.0)
    assert lease_id is not None

    try:
        orig_replace = os.replace
        calls = {"n": 0}
        sleeps: list[float] = []

        def flaky_replace(src, dst):
            if str(dst).endswith(f"{lease_id}.json"):
                calls["n"] += 1
                if calls["n"] <= 2:
                    raise _win_os_error(winerr, f"Simulated WinError {winerr}")
            return orig_replace(src, dst)

        monkeypatch.setattr(artifacts.os, "replace", flaky_replace)
        monkeypatch.setattr(artifacts.time, "sleep", lambda s: sleeps.append(s))

        assert artifacts.renew_artifact_lease(lease_id, art_dir, ttl_seconds=30.0) is True
        assert calls["n"] == 3
        assert len(sleeps) == 2
        assert all(0.0 < s <= 0.5 for s in sleeps), f"Unbounded sleep detected: {sleeps}"

        # No orphaned temp files remain in .leases
        ldir = os.path.join(art_dir, ".leases")
        leftover_tmps = [f for f in os.listdir(ldir) if ".tmp-" in f]
        assert leftover_tmps == []
    finally:
        artifacts.release_artifact_lease(lease_id, art_dir)


def test_cp016a_test_c_exhausted_retries_and_permanent_errors_fail_cleanly_without_loop(monkeypatch):
    art_dir = get_settings().artifacts_dir
    sha_1 = _sha256_of(250)
    sha_2 = _sha256_of(251)
    lease_id = artifacts.acquire_artifact_lease([sha_1], art_dir, ttl_seconds=30.0)
    assert lease_id is not None
    lease_file = os.path.join(art_dir, ".leases", f"{lease_id}.json")
    initial_bytes = open(lease_file, "rb").read()

    try:
        # 1. Exhausted transient WinError 32 -> explicit failure, bounded retries/sleeps, original lease intact
        attempts = {"n": 0}
        sleeps: list[float] = []

        def always_sharing_violation(src, dst):
            attempts["n"] += 1
            raise _win_os_error(32, "Persistent sharing violation")

        monkeypatch.setattr(artifacts.os, "replace", always_sharing_violation)
        monkeypatch.setattr(artifacts.time, "sleep", lambda s: sleeps.append(s))

        # Direct write helper must raise explicit OSError after bounded retries
        with pytest.raises(PermissionError):
            artifacts._write_lease_file_atomically(
                art_dir, artifacts._norm_real(art_dir), lease_id, {sha_1, sha_2}, time.time() + 30.0
            )
        assert 2 <= attempts["n"] <= 8
        assert len(sleeps) == attempts["n"] - 1
        assert sum(sleeps) <= 2.0

        # renew_artifact_lease must fail cleanly returning False without losing existing protection
        attempts["n"] = 0
        sleeps.clear()
        assert artifacts.renew_artifact_lease(lease_id, art_dir, ttl_seconds=30.0) is False
        assert 2 <= attempts["n"] <= 8
        assert open(lease_file, "rb").read() == initial_bytes

        # 2. Permanent unrelated error (ENOSPC / WinError 112 / FileNotFoundError) -> zero retries!
        for perm_exc in (
            OSError(errno.ENOSPC, "No space left on device"),
            FileNotFoundError(errno.ENOENT, "Missing parent dir"),
        ):
            attempts["n"] = 0
            sleeps.clear()

            def permanent_fail(src, dst):
                attempts["n"] += 1
                raise perm_exc

            monkeypatch.setattr(artifacts.os, "replace", permanent_fail)
            with pytest.raises(OSError):
                artifacts._write_lease_file_atomically(
                    art_dir, artifacts._norm_real(art_dir), lease_id, {sha_1}, time.time() + 30.0
                )
            assert attempts["n"] == 1, f"Permanent error {perm_exc!r} should not retry"
            assert sleeps == []

        # No orphaned temp files leaked
        ldir = os.path.join(art_dir, ".leases")
        assert [f for f in os.listdir(ldir) if ".tmp-" in f] == []
    finally:
        monkeypatch.undo()
        artifacts.release_artifact_lease(lease_id, art_dir)


@pytest.mark.skipif(os.name != "nt", reason="Real Windows file-handle sharing test")
def test_cp016a_test_c_real_windows_concurrent_reader_vs_renew():
    """Real Windows OS integration test: concurrent readers polling `.leases/*.json` while writer renews/extends."""
    art_dir = get_settings().artifacts_dir
    sha_1 = _sha256_of(260)
    lease_id = artifacts.acquire_artifact_lease([sha_1], art_dir, ttl_seconds=10.0)
    assert lease_id is not None
    lease_file = os.path.join(art_dir, ".leases", f"{lease_id}.json")
    stop = threading.Event()
    errors: list[BaseException] = []

    def aggressive_reader():
        try:
            while not stop.is_set():
                try:
                    with open(lease_file, "rb") as fh:
                        fh.read()
                except FileNotFoundError:
                    pass
                except PermissionError:
                    pass
                time.sleep(0.002)
        except BaseException as exc:
            errors.append(exc)

    t = threading.Thread(target=aggressive_reader)
    t.start()
    try:
        for i in range(25):
            assert artifacts.extend_artifact_lease(lease_id, [_sha256_of(300 + i)], art_dir) is True
            assert artifacts.renew_artifact_lease(lease_id, art_dir, ttl_seconds=10.0) is True
    finally:
        stop.set()
        t.join(timeout=5.0)
        artifacts.release_artifact_lease(lease_id, art_dir)
    assert errors == []


# ---------------------------------------------------------------------------
# Test D (F09): Renewal versus release (must never resurrect released lease)
# ---------------------------------------------------------------------------
def test_cp016a_test_d_renewal_vs_release_never_resurrects_lease(monkeypatch):
    art_dir = get_settings().artifacts_dir
    sha_1 = _sha256_of(401)
    lease_id = artifacts.acquire_artifact_lease([sha_1], art_dir, ttl_seconds=10.0)
    assert lease_id is not None
    lease_file = os.path.join(art_dir, ".leases", f"{lease_id}.json")

    # Variant 1: Concurrent renew (paused at write boundary) vs release
    orig_write = artifacts._write_lease_file_atomically
    renew_paused = threading.Event()
    resume_renew = threading.Event()
    renew_tid_holder: dict[str, int | None] = {"tid": None}

    def hooked_write(root, norm_root, lid, shas, expires_at):
        if lid == lease_id and threading.get_ident() == renew_tid_holder["tid"] and not renew_paused.is_set():
            renew_paused.set()
            resume_renew.wait(timeout=1.5)
        return orig_write(root, norm_root, lid, shas, expires_at)

    monkeypatch.setattr(artifacts, "_write_lease_file_atomically", hooked_write)

    def run_renew():
        renew_tid_holder["tid"] = threading.get_ident()
        artifacts.renew_artifact_lease(lease_id, art_dir, ttl_seconds=20.0)

    def run_release():
        artifacts.release_artifact_lease(lease_id, art_dir)

    t_renew = threading.Thread(target=run_renew)
    t_release = threading.Thread(target=run_release)
    t_renew.start()
    assert renew_paused.wait(timeout=5.0)

    t_release.start()
    time.sleep(0.15)
    resume_renew.set()
    t_renew.join(timeout=5.0)
    t_release.join(timeout=5.0)
    monkeypatch.setattr(artifacts, "_write_lease_file_atomically", orig_write)

    assert not os.path.lexists(lease_file), "Released lease file was resurrected by concurrent renewal!"
    with artifacts._LEASE_LOCK:
        assert lease_id not in artifacts._INFLIGHT_LEASES

    # Variant 2: Cross-process release followed by late owner-process renewal (queued heartbeat simulation)
    lease_id_2 = artifacts.acquire_artifact_lease([sha_1], art_dir, ttl_seconds=10.0)
    assert lease_id_2 is not None
    lease_file_2 = os.path.join(art_dir, ".leases", f"{lease_id_2}.json")
    try:
        rel_code = (
            f"import os, sys; sys.path.insert(0, {BACKEND_DIR!r}); "
            f"os.environ.update(ARTIFACTS_DIR={art_dir!r}, DATABASE_ENABLED='false', ENV_PROVIDER='synthetic'); "
            "from app.persistence import artifacts; "
            f"artifacts.release_artifact_lease({lease_id_2!r}, {art_dir!r})"
        )
        proc = subprocess.run([sys.executable, "-c", rel_code], capture_output=True, text=True, timeout=20)
        assert proc.returncode == 0, proc.stderr + proc.stdout
        assert not os.path.lexists(lease_file_2)

        assert artifacts.renew_artifact_lease(lease_id_2, art_dir, ttl_seconds=20.0) is False
        assert not os.path.lexists(lease_file_2), "Late renewal recreated a released lease file on disk!"
        with artifacts._LEASE_LOCK:
            assert lease_id_2 not in artifacts._INFLIGHT_LEASES
    finally:
        artifacts.release_artifact_lease(lease_id_2, art_dir)
