"""
CP-01.6D Regression & Hardening Tests:
  - C11: Safe orphan owner-lock cleanup requiring authoritative OS lock acquisition
  - C12: Owner-lock probe permission/I/O/corrupt/missing errors must fail closed with explicit warning
  - C14: Direct verification of release_artifact_lease() OS handle closure & idempotent error safety
  - N2:  Post-COMMIT VACUUM failure isolated from committed status & cleanup warnings
  - N3:  Pending active-lease refs distinguished from committed missing imagery in audits/health
  - N4:  Long-lived expired-but-live owner pin observability without automatic lock eviction
  - N5:  Required 4-step writer protocol (lease -> store_png_bytes -> DB commit -> release) under concurrent prune
  - POSIX: `fcntl.flock`, fork fd-inheritance safety, process crash release, orphan cleanup, and F03 race (executed on Linux/WSL)
"""
from __future__ import annotations

import base64
import errno
import hashlib
import io
import json
import multiprocessing
import os
import sqlite3
import subprocess
import sys
import tempfile
import time

import pytest
from PIL import Image

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.config import get_settings
from app.persistence import artifacts, compact_artifacts, db as pdb


def _png_bytes(seed: int, size: tuple[int, int] = (48, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (seed % 251, (seed * 7) % 251, (seed * 13) % 251)).save(buf, format="PNG")
    return buf.getvalue()


def _large_png_bytes(seed: int, width: int = 800, height: int = 800) -> bytes:
    # Deterministic incompressible pixel pattern so PNG size exceeds ~1.5 MB for real max_mb=1 caps.
    n = width * height * 3
    raw_px = hashlib.blake2b(f"cp016-seed-{seed}".encode(), digest_size=64).digest()
    rep = bytearray((raw_px * ((n // len(raw_px)) + 1))[:n])
    # Inject varying stride bytes so zlib cannot compress identically across rows
    for idx in range(0, n, 29):
        rep[idx] = (rep[idx] ^ ((idx // 29 + seed) & 0xFF)) & 0xFF
    buf = io.BytesIO()
    Image.frombytes("RGB", (width, height), bytes(rep)).save(buf, format="PNG")
    return buf.getvalue()


def _png_data_uri(seed: int, size: tuple[int, int] = (48, 48)) -> tuple[str, bytes, str]:
    raw = _png_bytes(seed, size=size)
    sha = hashlib.sha256(raw).hexdigest()
    uri = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
    return uri, raw, sha


def _init_temp_env(monkeypatch, tmp_path, db_name: str = "cp016d.db") -> tuple[str, str]:
    art_dir = str(tmp_path / "artifacts")
    db_file = str(tmp_path / db_name)
    monkeypatch.setenv("ARTIFACTS_DIR", art_dir)
    monkeypatch.setenv("DATABASE_PATH", db_file)
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_MANDATORY", "false")
    monkeypatch.setenv("ARTIFACT_DECOUPLING_ENABLED", "true")
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "512")
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_AGE_DAYS", "30")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    monkeypatch.setenv("ENV_PROVIDER", "synthetic")
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.init_db()
    artifacts.reset_lock_metrics()
    artifacts.invalidate_artifact_health_cache()
    return art_dir, db_file


@pytest.fixture(autouse=True)
def _isolated_cp016d_env(monkeypatch, tmp_path):
    yield _init_temp_env(monkeypatch, tmp_path)
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    artifacts.invalidate_artifact_health_cache()


# ---------------------------------------------------------------------------
# C11 — Safe orphan owner-lock cleanup
# ---------------------------------------------------------------------------
def test_cp016d_c11_safe_orphan_owner_lock_cleanup(monkeypatch, tmp_path):
    art_dir = get_settings().artifacts_dir
    live_lid = f"999001-{os.getpid()}-liveorphan"
    dead_lid = f"999002-{os.getpid()}-deadorphan"
    missing_lid = f"999003-{os.getpid()}-missing"

    # 1. Start a live child process holding ONLY `<live_lid>.owner.lock` (no .json file at all).
    stop_flag = str(tmp_path / "stop_live_orphan.flag")
    child_code = "\n".join(
        [
            f"import os, sys, time; sys.path.insert(0, {BACKEND_DIR!r})",
            f"os.environ.update(ARTIFACTS_DIR={art_dir!r}, DATABASE_ENABLED='false', ENV_PROVIDER='synthetic')",
            "from app.persistence import artifacts",
            "root = artifacts._resolve_root(); norm = artifacts._norm_real(root)",
            "with artifacts._acquire_lease_lock(root):",
            f"    artifacts._acquire_owner_liveness_lock_locked(root, norm, {live_lid!r})",
            "print('ORPHAN_LOCKED', flush=True)",
            f"while not os.path.exists({stop_flag!r}):",
            "    time.sleep(0.05)",
        ]
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", child_code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ready = proc.stdout.readline().strip()
        assert ready == "ORPHAN_LOCKED", (ready, proc.stderr.read())

        live_olpath = artifacts._owner_lock_path(art_dir, live_lid)
        assert os.path.isfile(live_olpath)
        assert not os.path.lexists(os.path.join(art_dir, ".leases", f"{live_lid}.json"))

        # 2. Also create an unowned, expired orphan `.owner.lock` (no .json, no live owner).
        dead_olpath = artifacts._owner_lock_path(art_dir, dead_lid)
        with open(dead_olpath, "wb") as fh:
            fh.write(b"\0")

        # Spy on `_lock_fd_nonblocking` to confirm real OS-level lock probing ran for BOTH orphans.
        orig_lock_fd = artifacts._lock_fd_nonblocking
        probed_paths: list[str] = []

        def spy_lock_fd(fh):
            probed_paths.append(getattr(fh, "name", ""))
            return orig_lock_fd(fh)

        monkeypatch.setattr(artifacts, "_lock_fd_nonblocking", spy_lock_fd)

        # Missing `.owner.lock` path is handled explicitly as OWNER_STATE_MISSING (never FREE, never created).
        norm_root = artifacts._norm_real(art_dir)
        with artifacts._acquire_lease_lock(art_dir):
            st_missing, _ = artifacts._probe_owner_lock_state_locked(
                art_dir, norm_root, missing_lid, unlink_if_free=True
            )
            assert st_missing == artifacts.OWNER_STATE_MISSING
            assert not os.path.lexists(artifacts._owner_lock_path(art_dir, missing_lid))

        # Run cleanup while live child holds lock: dead orphan MUST be cleaned, live orphan MUST stay!
        prune_res = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
        assert prune_res["status"] == "OK", prune_res
        assert os.path.basename(live_olpath) in [os.path.basename(p) for p in probed_paths]
        assert os.path.basename(dead_olpath) in [os.path.basename(p) for p in probed_paths]
        assert os.path.lexists(live_olpath), "Live orphan .owner.lock MUST NOT be deleted merely because .json is absent"
        assert not os.path.lexists(dead_olpath), "Unowned dead orphan .owner.lock MUST be cleaned after OS lock acquisition"
        assert artifacts.get_lock_metrics()["owner_locks_cleaned"] >= 1
    finally:
        with open(stop_flag, "w", encoding="utf-8") as fh:
            fh.write("stop")
        proc.wait(timeout=15)

    # 3. After child exits cleanly, OS released lock -> next cleanup acquires OS lock and cleans live_olpath.
    prune_after = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
    assert prune_after["status"] == "OK", prune_after
    assert not os.path.lexists(artifacts._owner_lock_path(art_dir, live_lid))


# ---------------------------------------------------------------------------
# C12 — Lock probe errors must fail closed
# ---------------------------------------------------------------------------
def test_cp016d_c12_lock_probe_errors_fail_closed(monkeypatch, tmp_path):
    art_dir = get_settings().artifacts_dir
    png = _large_png_bytes(1201, width=700, height=700)
    meta = artifacts.store_png_bytes(png, art_dir)
    sha = meta["sha256"]
    old_ts = time.time() - (2 * 86400)
    os.utime(artifacts._blob_path(sha, art_dir), (old_ts, old_ts))

    # Create an expired lease + `.owner.lock` in another process that then exits so disk lock exists,
    # while simulating OS PermissionError during probe open/lock.
    child_code = (
        f"import os, sys; sys.path.insert(0, {BACKEND_DIR!r}); "
        f"os.environ.update(ARTIFACTS_DIR={art_dir!r}, DATABASE_ENABLED='false', ENV_PROVIDER='synthetic'); "
        "from app.persistence import artifacts; "
        f"lid = artifacts.acquire_artifact_lease([{sha!r}], {art_dir!r}, ttl_seconds=0.2, auto_renew=False); "
        "print(lid, flush=True); os._exit(0)"
    )
    res = subprocess.run([sys.executable, "-c", child_code], capture_output=True, text=True, check=True, timeout=20)
    lid = res.stdout.strip().splitlines()[-1]
    time.sleep(0.35)

    lease_json = os.path.join(art_dir, ".leases", f"{lid}.json")
    owner_lock = os.path.join(art_dir, ".leases", f"{lid}.owner.lock")
    assert os.path.isfile(lease_json)
    assert os.path.isfile(owner_lock)

    # Case A: PermissionError on opening `.owner.lock`
    import builtins
    orig_open = builtins.open

    def perm_open(file, mode="r", *args, **kwargs):
        if str(file).endswith(f"{lid}.owner.lock") and "r+" in str(mode):
            raise PermissionError(errno.EACCES, "Simulated ACL permission denied on owner lock")
        return orig_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", perm_open)

    norm_root = artifacts._norm_real(art_dir)
    with artifacts._acquire_lease_lock(art_dir):
        state, detail = artifacts._probe_owner_lock_state_locked(art_dir, norm_root, lid, unlink_if_free=False)
        assert state == artifacts.OWNER_STATE_UNKNOWN
        assert detail and "permission_denied" in detail
        assert artifacts._is_lease_owner_alive_locked(art_dir, norm_root, lid) is True

    # Prune with genuine active retention limit MUST fail closed: preserve lease, lock, and PNG blob!
    prune_perm = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
    assert prune_perm["removed"] == 0
    assert prune_perm["owner_lock_probe_errors"] >= 1
    assert prune_perm["errors"] >= 1
    assert prune_perm["status"] == "DEGRADED_CLEANUP_ERRORS"
    assert prune_perm["reason"] == "owner_lock_probe_failed"
    assert any("Owner lock probe error" in w for w in prune_perm["warnings"])
    assert os.path.isfile(lease_json)
    assert os.path.isfile(owner_lock)
    assert artifacts.load_png_bytes(sha, art_dir) == png
    os.utime(artifacts._blob_path(sha, art_dir), (old_ts, old_ts))

    # Audit MUST also report the explicit warning/error without classifying owner dead!
    audit_perm = artifacts.audit_artifacts(art_dir, deep=False)
    assert audit_perm["owner_lock_probe_errors"] >= 1
    assert audit_perm["status"] == "DEGRADED_CLEANUP_ERRORS"
    assert any("Owner lock probe error" in w for w in audit_perm["warnings"])
    monkeypatch.setattr(builtins, "open", orig_open)

    # Case B: Unexpected I/O error (EIO / ENOTSUP) during OS lock probe -> OWNER_STATE_UNKNOWN (fail closed)
    orig_lock_fd = artifacts._lock_fd_nonblocking

    def eio_lock_fd(fh):
        if getattr(fh, "name", "").endswith(f"{lid}.owner.lock"):
            raise OSError(errno.EIO, "Simulated lock I/O error")
        return orig_lock_fd(fh)

    monkeypatch.setattr(artifacts, "_lock_fd_nonblocking", eio_lock_fd)
    with artifacts._acquire_lease_lock(art_dir):
        state_io, _ = artifacts._probe_owner_lock_state_locked(art_dir, norm_root, lid, unlink_if_free=False)
        assert state_io == artifacts.OWNER_STATE_UNKNOWN
    prune_io = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
    assert prune_io["removed"] == 0
    assert prune_io["owner_lock_probe_errors"] >= 1
    assert os.path.isfile(lease_json) and os.path.isfile(owner_lock)
    assert artifacts.load_png_bytes(sha, art_dir) == png
    os.utime(artifacts._blob_path(sha, art_dir), (old_ts, old_ts))
    monkeypatch.setattr(artifacts, "_lock_fd_nonblocking", orig_lock_fd)

    # Case C: Missing `.owner.lock` path is explicitly OWNER_STATE_MISSING, never OWNER_STATE_FREE
    with artifacts._acquire_lease_lock(art_dir):
        st_miss, _ = artifacts._probe_owner_lock_state_locked(art_dir, norm_root, "nonexistent-lid", unlink_if_free=False)
        assert st_miss == artifacts.OWNER_STATE_MISSING

    # Case D: Corrupt non-regular `.owner.lock` (a directory instead of a lock file) -> OWNER_STATE_UNKNOWN
    corrupt_lid = "corrupt-dir-lock"
    os.makedirs(os.path.join(art_dir, ".leases", f"{corrupt_lid}.owner.lock"), exist_ok=True)
    with artifacts._acquire_lease_lock(art_dir):
        st_corrupt, detail_c = artifacts._probe_owner_lock_state_locked(art_dir, norm_root, corrupt_lid, unlink_if_free=False)
        assert st_corrupt == artifacts.OWNER_STATE_UNKNOWN
        assert detail_c and "non_regular" in detail_c
    os.rmdir(os.path.join(art_dir, ".leases", f"{corrupt_lid}.owner.lock"))


# ---------------------------------------------------------------------------
# C14 — Direct owner-lock release & handle-closure verification
# ---------------------------------------------------------------------------
def _probe_owner_lock_subprocess(art_dir: str, lid: str) -> str:
    code = "\n".join(
        [
            f"import os, sys; sys.path.insert(0, {BACKEND_DIR!r})",
            f"os.environ.update(ARTIFACTS_DIR={art_dir!r}, DATABASE_ENABLED='false', ENV_PROVIDER='synthetic')",
            "from app.persistence import artifacts",
            f"p = artifacts._owner_lock_path({art_dir!r}, {lid!r})",
            "fh = open(p, 'r+b')",
            "try:",
            "    artifacts._lock_fd_nonblocking(fh)",
            "    artifacts._unlock_fd(fh)",
            "    print('LOCK_FREE')",
            "except OSError:",
            "    print('LOCK_HELD')",
            "finally:",
            "    fh.close()",
        ]
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=20)
    return proc.stdout.strip().splitlines()[-1]


def test_cp016d_c14_owner_lock_release_verification(monkeypatch):
    art_dir = get_settings().artifacts_dir
    sha = artifacts.store_png_bytes(_png_bytes(1401), art_dir)["sha256"]

    # 1. Acquire real owner lock -> separate process CANNOT acquire `.owner.lock`
    lid = artifacts.acquire_artifact_lease([sha], art_dir, ttl_seconds=60.0)
    assert lid is not None
    lid2 = None
    lid3 = None
    orig_remove = artifacts.os.remove
    orig_acq_lease_lock = artifacts._acquire_lease_lock
    try:
        lease_json = os.path.join(art_dir, ".leases", f"{lid}.json")
        owner_lock = os.path.join(art_dir, ".leases", f"{lid}.owner.lock")
        assert os.path.isfile(lease_json)
        assert os.path.isfile(owner_lock)
        assert _probe_owner_lock_subprocess(art_dir, lid) == "LOCK_HELD"

        # 2. Inject unlink skip on `.owner.lock` to prove OS handle itself was unlocked & closed (NOT just unlinked)!
        def skip_owner_unlink(path, *a, **kw):
            if str(path).endswith(".owner.lock"):
                raise PermissionError("simulated locked-unlink skip to keep file on disk")
            return orig_remove(path, *a, **kw)

        monkeypatch.setattr(artifacts.os, "remove", skip_owner_unlink)
        artifacts.release_artifact_lease(lid, art_dir)
        monkeypatch.setattr(artifacts.os, "remove", orig_remove)

        assert not os.path.lexists(lease_json)
        assert os.path.lexists(owner_lock)
        assert lid not in artifacts._OWNER_LOCK_HANDLES
        assert _probe_owner_lock_subprocess(art_dir, lid) == "LOCK_FREE"

        # Now re-acquire cleanly, unlink, and verify idempotent re-release + lock removal
        os.remove(owner_lock)
        lid2 = artifacts.acquire_artifact_lease([sha], art_dir, ttl_seconds=60.0)
        assert _probe_owner_lock_subprocess(art_dir, lid2) == "LOCK_HELD"
        artifacts.release_artifact_lease(lid2, art_dir)
        assert not os.path.lexists(os.path.join(art_dir, ".leases", f"{lid2}.json"))
        assert not os.path.lexists(os.path.join(art_dir, ".leases", f"{lid2}.owner.lock"))
        artifacts.release_artifact_lease(lid2, art_dir)

        # 3. Inject failure acquiring `.leases.lock` during release -> handle closure in `finally:` STILL frees OS lock!
        lid3 = artifacts.acquire_artifact_lease([sha], art_dir, ttl_seconds=60.0)
        assert _probe_owner_lock_subprocess(art_dir, lid3) == "LOCK_HELD"

        def failing_lease_lock(_root):
            raise RuntimeError("injected release lock acquisition failure")

        monkeypatch.setattr(artifacts, "_acquire_lease_lock", failing_lease_lock)
        with pytest.raises(RuntimeError, match="injected release lock acquisition failure"):
            artifacts.release_artifact_lease(lid3, art_dir)
        monkeypatch.setattr(artifacts, "_acquire_lease_lock", orig_acq_lease_lock)

        assert lid3 not in artifacts._OWNER_LOCK_HANDLES
        assert _probe_owner_lock_subprocess(art_dir, lid3) == "LOCK_FREE"
        artifacts.release_artifact_lease(lid3, art_dir)
    finally:
        monkeypatch.setattr(artifacts.os, "remove", orig_remove)
        monkeypatch.setattr(artifacts, "_acquire_lease_lock", orig_acq_lease_lock)
        for rem in (lid, lid2, lid3):
            if rem:
                artifacts.release_artifact_lease(rem, art_dir)


# ---------------------------------------------------------------------------
# N2 — VACUUM failure after COMMIT
# ---------------------------------------------------------------------------
def _make_inline_db(db_file: str, inv_ids: list[str], seed_start: int = 2000) -> dict[str, str]:
    uri, _raw, sha = _png_data_uri(seed_start)
    with pdb._connect() as conn:
        for idx, iid in enumerate(inv_ids):
            u, _r, _s = _png_data_uri(seed_start + idx)
            conn.execute(
                "INSERT INTO investigations (id, created_at, mode, owner, detector_provenance, processing_time_ms, candidate_count, data_json, attribution_status) "
                "VALUES (?, '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
                (iid, json.dumps({"id": iid, "created_at": "2026-01-01", "mode": "demo", "satellite": {"original_image": u}})),
            )
    return {inv_ids[0]: sha}


def test_cp016d_n2_compaction_vacuum_and_commit_failure_matrix(monkeypatch, tmp_path):
    art_dir = get_settings().artifacts_dir

    # Case 1: COMMIT succeeds, VACUUM succeeds
    db1 = str(tmp_path / "vac_ok.db")
    monkeypatch.setenv("DATABASE_PATH", db1)
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.init_db()
    _make_inline_db(db1, ["n2_ok_1"], 2100)
    res_ok = compact_artifacts.compact_database_imagery(
        db1, art_dir, vacuum=True, backup=False, allow_custom_artifacts_dir=True
    )
    assert res_ok["committed"] is True
    assert res_ok["vacuum_attempted"] is True
    assert res_ok["vacuum_succeeded"] is True
    assert res_ok["cleanup_warnings"] == []
    assert artifacts._OWNER_LOCK_HANDLES == {}

    # Case 2: COMMIT succeeds, VACUUM raises -> MUST preserve committed=True & NOT roll back!
    db2 = str(tmp_path / "vac_fail.db")
    monkeypatch.setenv("DATABASE_PATH", db2)
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.init_db()
    expected2 = _make_inline_db(db2, ["n2_vfail_1"], 2200)

    orig_connect = sqlite3.connect
    close_calls = {"n": 0}

    class _VacuumFailConn:
        def __init__(self, inner):
            object.__setattr__(self, "_inner", inner)

        def execute(self, sql, *args, **kwargs):
            if str(sql).strip().upper().startswith("VACUUM"):
                raise sqlite3.OperationalError("simulated VACUUM out of disk space")
            return self._inner.execute(sql, *args, **kwargs)

        def close(self):
            close_calls["n"] += 1
            return self._inner.close()

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def __setattr__(self, name, value):
            setattr(self._inner, name, value)

    monkeypatch.setattr(compact_artifacts.sqlite3, "connect", lambda *a, **kw: _VacuumFailConn(orig_connect(*a, **kw)))
    res_vfail = compact_artifacts.compact_database_imagery(
        db2, art_dir, vacuum=True, backup=False, allow_custom_artifacts_dir=True
    )
    monkeypatch.setattr(compact_artifacts.sqlite3, "connect", orig_connect)
    assert res_vfail["committed"] is True
    assert res_vfail["vacuum_attempted"] is True
    assert res_vfail["vacuum_succeeded"] is False
    assert close_calls["n"] >= 1
    assert any("Post-commit VACUUM failed" in w and "WERE committed" in w for w in res_vfail["cleanup_warnings"])
    loaded2 = pdb.load_investigation("n2_vfail_1")
    assert loaded2["satellite"]["imagery_artifacts"]["original"]["sha256"] == expected2["n2_vfail_1"]

    # Case 3 & 4: COMMIT fails -> ROLLBACK succeeds (Case 3) and ROLLBACK also raises (Case 4)
    for rb_raises in (False, True):
        db_rb = str(tmp_path / f"rb_{rb_raises}.db")
        monkeypatch.setenv("DATABASE_PATH", db_rb)
        get_settings.cache_clear()
        pdb.reset_schema_cache()
        pdb.init_db()
        _make_inline_db(db_rb, ["n2_rb_1"], 2300)
        close_rb = {"n": 0}
        vac_ran = {"n": 0}

        class _CommitFailConn:
            def __init__(self, inner):
                object.__setattr__(self, "_inner", inner)
                object.__setattr__(self, "_saw_commit", False)

            def execute(self, sql, *args, **kwargs):
                s = str(sql).strip().upper()
                if s.startswith("COMMIT"):
                    object.__setattr__(self, "_saw_commit", True)
                    raise sqlite3.OperationalError("simulated pre-commit failure")
                if s.startswith("VACUUM"):
                    vac_ran["n"] += 1
                if rb_raises and self._saw_commit and s.startswith("ROLLBACK"):
                    raise sqlite3.OperationalError("simulated rollback failure")
                return self._inner.execute(sql, *args, **kwargs)

            def close(self):
                close_rb["n"] += 1
                return self._inner.close()

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def __setattr__(self, name, value):
                setattr(self._inner, name, value)

        monkeypatch.setattr(compact_artifacts.sqlite3, "connect", lambda *a, **kw: _CommitFailConn(orig_connect(*a, **kw)))
        with pytest.raises(sqlite3.OperationalError, match="simulated pre-commit failure"):
            compact_artifacts.compact_database_imagery(
                db_rb, art_dir, vacuum=True, backup=False, allow_custom_artifacts_dir=True
            )
        monkeypatch.setattr(compact_artifacts.sqlite3, "connect", orig_connect)
        assert close_rb["n"] >= 1
        assert vac_ran["n"] == 0, "VACUUM must NEVER run after pre-commit failure"
        assert "imagery_artifacts" not in pdb.load_investigation("n2_rb_1")["satellite"]

    # Case 5: VACUUM fails AND post-COMMIT lease release also raises -> BOTH warnings returned safely!
    db5 = str(tmp_path / "vac_and_rel_fail.db")
    monkeypatch.setenv("DATABASE_PATH", db5)
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.init_db()
    _make_inline_db(db5, ["n2_both_1"], 2400)
    close_both = {"n": 0}

    class _BothFailConn:
        def __init__(self, inner):
            object.__setattr__(self, "_inner", inner)

        def execute(self, sql, *args, **kwargs):
            if str(sql).strip().upper().startswith("VACUUM"):
                raise sqlite3.OperationalError("simulated VACUUM failure 5")
            return self._inner.execute(sql, *args, **kwargs)

        def close(self):
            close_both["n"] += 1
            return self._inner.close()

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def __setattr__(self, name, value):
            setattr(self._inner, name, value)

    orig_rel = compact_artifacts.release_artifact_lease
    monkeypatch.setattr(compact_artifacts.sqlite3, "connect", lambda *a, **kw: _BothFailConn(orig_connect(*a, **kw)))
    monkeypatch.setattr(compact_artifacts, "release_artifact_lease", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("simulated post-commit release boom")))
    res_both = compact_artifacts.compact_database_imagery(
        db5, art_dir, vacuum=True, backup=False, allow_custom_artifacts_dir=True
    )
    monkeypatch.setattr(compact_artifacts.sqlite3, "connect", orig_connect)
    monkeypatch.setattr(compact_artifacts, "release_artifact_lease", orig_rel)
    assert res_both["committed"] is True
    assert res_both["vacuum_succeeded"] is False
    assert close_both["n"] >= 1
    assert any("Post-commit VACUUM failed" in w for w in res_both["cleanup_warnings"])
    assert any("Post-commit lease release failed" in w for w in res_both["cleanup_warnings"])
    assert artifacts._OWNER_LOCK_HANDLES == {}


# ---------------------------------------------------------------------------
# N3 — Distinguish pending lease refs from missing committed imagery
# ---------------------------------------------------------------------------
def test_cp016d_n3_pending_lease_refs_vs_missing_committed_imagery():
    art_dir = get_settings().artifacts_dir
    png = _png_bytes(3001)
    sha = hashlib.sha256(png).hexdigest()

    # 1. Active lease BEFORE blob storage -> pending_lease_refs=1, missing_referenced_count=0, status OK
    lid = artifacts.acquire_artifact_lease([sha], art_dir, ttl_seconds=30.0)
    assert lid is not None
    try:
        aud1 = artifacts.audit_artifacts(art_dir, deep=False)
        assert aud1["status"] == "OK", aud1
        assert aud1["pending_lease_refs"] == 1
        assert aud1["missing_referenced_count"] == 0
        assert aud1["lease_protected_count"] >= 1

        health1 = artifacts.get_artifact_health_summary(force_refresh=True)
        assert health1["status"] == "OK"
        assert health1["pending_lease_refs"] == 1
        assert health1["missing_referenced_count"] == 0

        # 2. Same operation AFTER blob storage -> pending clears to 0
        artifacts.store_png_bytes(png, art_dir)
        aud2 = artifacts.audit_artifacts(art_dir, deep=False)
        assert aud2["status"] == "OK", aud2
        assert aud2["pending_lease_refs"] == 0
        assert aud2["missing_referenced_count"] == 0

        # 2b. With `blobs/` already existing, another active lease before blob storage MUST STILL
        # report pending_lease_refs=1 and missing_referenced_count=0 (kills mutant merging refs - seen_valid_refs)
        png_next = _png_bytes(3002)
        sha_next = hashlib.sha256(png_next).hexdigest()
        lid_next = artifacts.acquire_artifact_lease([sha_next], art_dir, ttl_seconds=30.0)
        try:
            aud2b = artifacts.audit_artifacts(art_dir, deep=False)
            assert aud2b["status"] == "OK", aud2b
            assert aud2b["pending_lease_refs"] == 1
            assert aud2b["missing_referenced_count"] == 0
        finally:
            artifacts.release_artifact_lease(lid_next, art_dir)

        # 4. Expired lease whose owner holds OS lock -> protected with owner_liveness_skips >= 1
    finally:
        artifacts.release_artifact_lease(lid, art_dir)

    lid_exp = artifacts.acquire_artifact_lease([sha], art_dir, ttl_seconds=0.2, auto_renew=False)
    time.sleep(0.35)
    try:
        aud_exp = artifacts.audit_artifacts(art_dir, deep=False)
        assert aud_exp["status"] == "OK", aud_exp
        assert aud_exp["owner_liveness_skips"] >= 1
        assert aud_exp["missing_referenced_count"] == 0
    finally:
        artifacts.release_artifact_lease(lid_exp, art_dir)

    # 3 & 5. Committed DB investigation referencing a missing file -> DEGRADED_INTEGRITY
    missing_sha = hashlib.sha256(_png_bytes(3999)).hexdigest()
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations (id, created_at, mode, owner, detector_provenance, processing_time_ms, candidate_count, data_json, attribution_status) "
            "VALUES ('n3_committed_missing', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            (json.dumps({"id": "n3_committed_missing", "satellite": {"imagery_artifacts": {"original": {"sha256": missing_sha, "bytes": 123}}}}),),
        )
    # Even if a lease also exists for missing_sha, committed DB ref MUST still flag missing_referenced_count == 1
    lid_cov = artifacts.acquire_artifact_lease([missing_sha], art_dir, ttl_seconds=30.0)
    try:
        aud_comm = artifacts.audit_artifacts(art_dir, deep=True)
        assert aud_comm["status"] == "DEGRADED_INTEGRITY"
        assert aud_comm["missing_referenced_count"] == 1
    finally:
        artifacts.release_artifact_lease(lid_cov, art_dir)

    # Released owner + missing committed image -> deep audit reports integrity failure
    aud_final = artifacts.audit_artifacts(art_dir, deep=True)
    assert aud_final["status"] == "DEGRADED_INTEGRITY"
    assert aud_final["missing_referenced_count"] == 1


# ---------------------------------------------------------------------------
# N4 — Long-lived owner observability (never auto-expires live owner)
# ---------------------------------------------------------------------------
def test_cp016d_n4_long_lived_owner_observability_no_auto_expiry(monkeypatch):
    monkeypatch.setenv("ARTIFACT_LONG_LIVED_LEASE_WARNING_SECONDS", "0.15")
    get_settings.cache_clear()
    art_dir = get_settings().artifacts_dir

    big_png = _large_png_bytes(4001, width=700, height=700)
    sha = artifacts.store_png_bytes(big_png, art_dir)["sha256"]
    old_ts = time.time() - (2 * 86400)
    os.utime(artifacts._blob_path(sha, art_dir), (old_ts, old_ts))

    lid = artifacts.acquire_artifact_lease([sha], art_dir, ttl_seconds=0.2, auto_renew=False)
    assert lid is not None
    try:
        time.sleep(0.45)  # Expired by ~0.25s (> 0.15s warning threshold) while owner lock stays held
        prune_res = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
        assert prune_res["removed"] == 0, "Must NEVER auto-expire or remove blobs pinned by a live owner lock"
        assert prune_res["owner_liveness_skips"] >= 1
        assert prune_res["long_lived_owner_pins"] >= 1
        assert prune_res["max_expired_live_pin_seconds"] >= 0.15
        assert any("Long-lived expired owner lease" in w for w in prune_res["warnings"])

        health = artifacts.get_artifact_health_summary(force_refresh=True)
        assert health["long_lived_owner_pins"] >= 1
        assert health["max_expired_live_pin_seconds"] >= 0.15
        assert health["long_lived_lease_warning_seconds"] == pytest.approx(0.15)
        assert any("Long-lived expired owner lease" in w for w in health["warnings"])

        metrics = artifacts.get_lock_metrics()
        assert metrics["long_lived_owner_pins"] >= 1
        assert metrics["max_expired_live_pin_seconds"] >= 0.15
        assert "never auto-expire" in str(metrics["owner_liveness_policy_note"])
    finally:
        artifacts.release_artifact_lease(lid, art_dir)


# ---------------------------------------------------------------------------
# N5 — Writer protocol: lease -> store_png_bytes -> DB commit -> release
# ---------------------------------------------------------------------------
def test_cp016d_n5_writer_protocol_concurrent_prune(monkeypatch):
    art_dir = get_settings().artifacts_dir
    uri_orig, raw_orig, sha_orig = _png_data_uri(5001, size=(1200, 1200))
    uri_proc, raw_proc, sha_proc = _png_data_uri(5002, size=(1200, 1200))
    uri_ovl, raw_ovl, sha_ovl = _png_data_uri(5003, size=(1200, 1200))

    class _DummyInv:
        id = "n5_inv_1"
        owner = "anonymous"

        def to_dict(self):
            return {
                "id": self.id,
                "created_at": "2026-01-01T00:00:00+00:00",
                "mode": "demo",
                "processing_time_ms": 12.0,
                "candidates": [],
                "satellite": {
                    "original_image": uri_orig,
                    "processed_image": uri_proc,
                    "detection_overlay": uri_ovl,
                    "detector_provenance": "CLASSICAL_DARK_SPOT",
                },
            }

    events: list[str] = []
    orig_store = artifacts.store_png_bytes
    orig_connect = pdb._connect
    prune_mid_commit: list[dict] = []

    def hooked_store(raw, adir=None, **kw):
        events.append("store_png_bytes")
        return orig_store(raw, adir, **kw)

    monkeypatch.setattr(artifacts, "store_png_bytes", hooked_store)

    class _CommitPruneConn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, *args, **kwargs):
            if "INSERT INTO investigations" in str(sql):
                events.append("db_insert_before_commit")
                # Concurrent prune with active retention limit BEFORE DB commit MUST see active lease!
                prune_mid_commit.append(artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0))
            return self._inner.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    from contextlib import contextmanager

    @contextmanager
    def hooked_connect():
        with orig_connect() as conn:
            yield _CommitPruneConn(conn)

    monkeypatch.setattr(pdb, "_connect", hooked_connect)

    orig_acq = artifacts.acquire_artifact_lease
    orig_rel = artifacts.release_artifact_lease

    def hooked_acq(*a, **kw):
        events.append("acquire_lease")
        return orig_acq(*a, **kw)

    def hooked_rel(lid, *a, **kw):
        if lid:
            events.append("release_lease")
        return orig_rel(lid, *a, **kw)

    monkeypatch.setattr(artifacts, "acquire_artifact_lease", hooked_acq)
    monkeypatch.setattr(artifacts, "release_artifact_lease", hooked_rel)

    assert pdb.save_investigation(_DummyInv()) is True

    monkeypatch.setattr(pdb, "_connect", orig_connect)
    monkeypatch.setattr(artifacts, "store_png_bytes", orig_store)
    monkeypatch.setattr(artifacts, "acquire_artifact_lease", orig_acq)
    monkeypatch.setattr(artifacts, "release_artifact_lease", orig_rel)

    # Assert strict writer protocol sequence: acquire -> store -> DB insert/commit -> release
    assert events.index("acquire_lease") < events.index("store_png_bytes")
    assert events.index("store_png_bytes") < events.index("db_insert_before_commit")
    assert events.index("db_insert_before_commit") < events.index("release_lease")
    assert prune_mid_commit and prune_mid_commit[0]["removed"] == 0

    aud = artifacts.audit_artifacts(art_dir, deep=True)
    assert aud["status"] == "OK", aud
    assert aud["missing_referenced_count"] == 0
    assert aud["pending_lease_refs"] == 0
    for s, raw in ((sha_orig, raw_orig), (sha_proc, raw_proc), (sha_ovl, raw_ovl)):
        assert artifacts.load_png_bytes(s, art_dir) == raw

    # Pre-decoupled dict passed to decouple_investigation_imagery(..., hold_lease=True) ALSO pins refs
    out_pre, chg_pre = artifacts.decouple_investigation_imagery(
        {
            "id": "predec",
            "satellite": {
                "original_image": "/api/spill/predec/imagery/original",
                "imagery_artifacts": {"original": {"sha256": sha_orig, "bytes": len(raw_orig), "url": "/api/spill/predec/imagery/original"}},
            },
        },
        "predec",
        art_dir,
        hold_lease=True,
    )
    assert chg_pre is False
    pre_lid = out_pre.get("_cp013_lease_id")
    assert pre_lid is not None
    artifacts.release_artifact_lease(pre_lid, art_dir)


# ---------------------------------------------------------------------------
# POSIX-native `fcntl.flock`, fork inheritance, crash cleanup & F03 checks
# ---------------------------------------------------------------------------
@pytest.mark.skipif(os.name == "nt", reason="POSIX fcntl.flock/fork checks run under Linux/WSL")
def test_cp016d_posix_flock_fork_crash_and_orphan_cleanup(tmp_path):
    art_dir = get_settings().artifacts_dir
    png = _png_bytes(6001, size=(640, 640))
    sha = artifacts.store_png_bytes(png, art_dir)["sha256"]
    old_ts = time.time() - (2 * 86400)
    os.utime(artifacts._blob_path(sha, art_dir), (old_ts, old_ts))

    # 1. Parent holds flock -> forked child closes inherited fd without dropping parent flock
    lid = artifacts.acquire_artifact_lease([sha], art_dir, ttl_seconds=0.25, auto_renew=False)
    assert lid is not None
    assert _probe_owner_lock_subprocess(art_dir, lid) == "LOCK_HELD"

    ctx = multiprocessing.get_context("fork")
    q = ctx.Queue()

    def _fork_worker(q_out, target_lid, target_dir):
        # Child must have cleared _OWNER_LOCK_HANDLES via register_at_fork and still see LOCK_HELD
        has_handle = target_lid in artifacts._OWNER_LOCK_HANDLES
        norm_r = artifacts._norm_real(target_dir)
        with artifacts._acquire_lease_lock(target_dir):
            st, _ = artifacts._probe_owner_lock_state_locked(target_dir, norm_r, target_lid, unlink_if_free=False)
        q_out.put((has_handle, st))

    fork_proc = ctx.Process(target=_fork_worker, args=(q, lid, art_dir))
    fork_proc.start()
    fork_proc.join(timeout=15)
    assert fork_proc.exitcode == 0
    child_had_handle, child_probe_state = q.get(timeout=5)
    assert child_had_handle is False
    assert child_probe_state == artifacts.OWNER_STATE_ALIVE

    # Let TTL expire while live parent still holds flock -> protected!
    time.sleep(0.35)
    assert _probe_owner_lock_subprocess(art_dir, lid) == "LOCK_HELD"
    res_live = artifacts.prune_artifacts(art_dir, max_mb=0, max_age_days=1, grace_seconds=0)
    assert res_live["removed"] == 0
    assert res_live["owner_liveness_skips"] >= 1
    assert artifacts.load_png_bytes(sha, art_dir) == png

    # Release and verify flock + file cleaned cleanly
    artifacts.release_artifact_lease(lid, art_dir)
    assert not os.path.lexists(artifacts._owner_lock_path(art_dir, lid))
    os.utime(artifacts._blob_path(sha, art_dir), (old_ts, old_ts))

    # 2. SIGKILL owner crash releases flock automatically -> pruner cleans orphan lock/lease & blob
    dead_child = (
        f"import os, sys, time; sys.path.insert(0, {BACKEND_DIR!r}); "
        f"os.environ.update(ARTIFACTS_DIR={art_dir!r}, DATABASE_ENABLED='false', ENV_PROVIDER='synthetic'); "
        "from app.persistence import artifacts; "
        f"lid = artifacts.acquire_artifact_lease([{sha!r}], {art_dir!r}, ttl_seconds=0.2, auto_renew=False); "
        "print(lid, flush=True); "
        "time.sleep(30)"
    )
    cp = subprocess.Popen([sys.executable, "-c", dead_child], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    crashed_lid = cp.stdout.readline().strip()
    assert crashed_lid
    cp.kill()
    cp.wait(timeout=10)
    time.sleep(0.35)

    res_dead = artifacts.prune_artifacts(art_dir, max_mb=0, max_age_days=1, grace_seconds=0)
    assert res_dead["status"] == "OK", res_dead
    assert res_dead["removed"] >= 1, (res_dead, os.listdir(os.path.join(art_dir, ".leases")))
    assert not os.path.lexists(artifacts._owner_lock_path(art_dir, crashed_lid))
    assert not os.path.lexists(os.path.join(art_dir, ".leases", f"{crashed_lid}.json"))
    assert artifacts.load_png_bytes(sha, art_dir) is None
