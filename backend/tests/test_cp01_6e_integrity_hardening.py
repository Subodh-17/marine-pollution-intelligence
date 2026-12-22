"""
CP-01.6E Final Data-Integrity & Regression Hardening Tests:
  - P2-A (D16/D15/C12): Real retention limits (`max_mb=1` / `max_age_days=1` with >1 MB & >=2-day artifacts)
  - Missing `.owner.lock`: fail-closed UNKNOWN preservation on Windows & POSIX + explicit recovery
  - `save_investigation()`: already-decoupled SHA/content/existence/lease verification
  - Orchestrator writer ordering (`acquire -> store -> save -> release`) + D13 sensitivity
  - `/ready` public information-disclosure sanitization (AUTH_ENABLED true/false) + mandatory DB `not_ready`
  - Post-COMMIT exception isolation in `compact_database_imagery()`, `save_investigation()`, and `orchestrator.run_investigation()`
  - Release-order failure test (JSON remove fails -> lock file stays paired, handle closed, clean auto-recovery; kills D10)
  - Long-lived pin warning rate limiting & threshold-crossing escalation + state reconciliation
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
import time
from contextlib import contextmanager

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


def _large_png_bytes(seed: int, width: int = 750, height: int = 750) -> bytes:
    """Deterministic incompressible >1.2 MB PNG for testing genuine `max_mb=1` retention caps."""
    n = width * height * 3
    key = hashlib.blake2b(f"cp016e-{seed}".encode(), digest_size=64).digest()
    raw = bytearray((key * ((n // len(key)) + 1))[:n])
    for i in range(0, n, 29):
        raw[i] = (raw[i] ^ ((i // 29 + seed) & 0xFF)) & 0xFF
    buf = io.BytesIO()
    Image.frombytes("RGB", (width, height), bytes(raw)).save(buf, format="PNG")
    return buf.getvalue()


def _png_data_uri(raw: bytes) -> tuple[str, str]:
    sha = hashlib.sha256(raw).hexdigest()
    uri = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
    return uri, sha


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


@pytest.fixture(autouse=True)
def _isolated_cp016e_env(monkeypatch, tmp_path):
    art_dir = str(tmp_path / "artifacts")
    db_file = str(tmp_path / "cp016e.db")
    monkeypatch.setenv("ARTIFACTS_DIR", art_dir)
    monkeypatch.setenv("DATABASE_PATH", db_file)
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_MANDATORY", "false")
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("ARTIFACT_DECOUPLING_ENABLED", "true")
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "512")
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_AGE_DAYS", "30")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    monkeypatch.setenv("ARTIFACT_LONG_LIVED_LEASE_WARNING_SECONDS", "1800")
    monkeypatch.setenv("ENV_PROVIDER", "synthetic")
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.init_db()
    artifacts.reset_lock_metrics()
    artifacts.invalidate_artifact_health_cache()
    yield art_dir, db_file
    if "app.investigation.orchestrator" in sys.modules:
        sys.modules["app.investigation.orchestrator"]._STORE.clear()
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    artifacts.invalidate_artifact_health_cache()


# ---------------------------------------------------------------------------
# P2-A Test A — C12 permission error with REAL retention limits & safe recovery
# ---------------------------------------------------------------------------
def test_cp016e_p2a_test_a_c12_permission_error_real_limits(monkeypatch):
    art_dir = get_settings().artifacts_dir

    # Referenced >1.2 MB anchor + target >1.2 MB aged (>2 days) blob so BOTH max_mb=1 AND max_age_days=1 trigger!
    anc_png = _large_png_bytes(101)
    anc_sha = artifacts.store_png_bytes(anc_png, art_dir)["sha256"]
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations (id, created_at, mode, owner, detector_provenance, processing_time_ms, candidate_count, data_json, attribution_status) "
            "VALUES ('anc_c12', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL', 1.0, 0, ?, 'NOT_RUN')",
            (json.dumps({"id": "anc_c12", "satellite": {"imagery_artifacts": {"original": {"sha256": anc_sha, "bytes": len(anc_png)}}}}),),
        )

    target_png = _large_png_bytes(102)
    target_sha = artifacts.store_png_bytes(target_png, art_dir)["sha256"]
    old_ts = time.time() - (2 * 86400)
    os.utime(artifacts._blob_path(target_sha, art_dir), (old_ts, old_ts))

    # Child acquires expired lease + exits -> on disk with `.json` & `.owner.lock`, probe ACL denied.
    child_code = "\n".join(
        [
            f"import os, sys; sys.path.insert(0, {BACKEND_DIR!r})",
            f"os.environ.update(ARTIFACTS_DIR={art_dir!r}, DATABASE_ENABLED='false', ENV_PROVIDER='synthetic')",
            "from app.persistence import artifacts",
            f"lid = artifacts.acquire_artifact_lease([{target_sha!r}], {art_dir!r}, ttl_seconds=0.2, auto_renew=False)",
            "print(lid, flush=True); os._exit(0)",
        ]
    )
    proc = subprocess.run([sys.executable, "-c", child_code], capture_output=True, text=True, check=True, timeout=20)
    lid = proc.stdout.strip().splitlines()[-1]
    time.sleep(0.35)

    lease_json = os.path.join(art_dir, ".leases", f"{lid}.json")
    owner_lock = os.path.join(art_dir, ".leases", f"{lid}.owner.lock")
    assert os.path.isfile(lease_json) and os.path.isfile(owner_lock)

    import builtins
    orig_open = builtins.open

    def perm_open(file, mode="r", *args, **kwargs):
        if str(file).endswith(f"{lid}.owner.lock") and "r+" in str(mode):
            raise PermissionError(errno.EACCES, "Simulated ACL denial")
        return orig_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", perm_open)

    norm_root = artifacts._norm_real(art_dir)
    with artifacts._acquire_lease_lock(art_dir):
        st, _ = artifacts._probe_owner_lock_state_locked(art_dir, norm_root, lid, unlink_if_free=False)
        assert st == artifacts.OWNER_STATE_UNKNOWN

    # Real active retention caps (`max_mb=1`, `max_age_days=1`) MUST fail closed & protect target_sha!
    prune_res = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
    assert prune_res["removed"] == 0, prune_res
    assert prune_res["status"] == "DEGRADED_CLEANUP_ERRORS"
    assert prune_res["reason"] == "owner_lock_probe_failed"
    assert prune_res["owner_lock_probe_errors"] >= 1
    assert os.path.isfile(lease_json)
    assert os.path.isfile(owner_lock)
    assert artifacts.load_png_bytes(target_sha, art_dir) == target_png
    os.utime(artifacts._blob_path(target_sha, art_dir), (old_ts, old_ts))

    # Restore ACL -> next genuine prune recovers & cleans dead lease + aged/over-cap PNG cleanly!
    monkeypatch.setattr(builtins, "open", orig_open)
    rec_res = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
    assert rec_res["status"] in ("OK", "OVER_CAPACITY_REFERENCED"), rec_res
    assert rec_res["removed"] >= 1
    assert not os.path.lexists(lease_json)
    assert not os.path.lexists(owner_lock)
    assert artifacts.load_png_bytes(target_sha, art_dir) is None
    assert artifacts.load_png_bytes(anc_sha, art_dir) == anc_png


# ---------------------------------------------------------------------------
# P2-A Test B — N4 live owner with aged image (>= 2 days, max_age_days=1)
# ---------------------------------------------------------------------------
def test_cp016e_p2a_test_b_n4_live_owner_old_image_real_limits(monkeypatch, tmp_path):
    monkeypatch.setenv("ARTIFACT_LONG_LIVED_LEASE_WARNING_SECONDS", "0.15")
    get_settings.cache_clear()
    art_dir = get_settings().artifacts_dir

    png = _large_png_bytes(201)
    sha = artifacts.store_png_bytes(png, art_dir)["sha256"]
    old_ts = time.time() - (3 * 86400)
    os.utime(artifacts._blob_path(sha, art_dir), (old_ts, old_ts))

    # Run live owner in a SEPARATE process so protection relies genuinely on disk `.owner.lock`
    # probing (kills D15 without being masked by in-process `_INFLIGHT_LEASES`).
    stop_flag = str(tmp_path / "stop_n4_owner.flag")
    child_code = "\n".join(
        [
            f"import os, sys, time; sys.path.insert(0, {BACKEND_DIR!r})",
            f"os.environ.update(ARTIFACTS_DIR={art_dir!r}, DATABASE_ENABLED='false', ENV_PROVIDER='synthetic')",
            "from app.persistence import artifacts",
            f"lid = artifacts.acquire_artifact_lease([{sha!r}], {art_dir!r}, ttl_seconds=0.2, auto_renew=False)",
            "print(lid, flush=True)",
            f"while not os.path.exists({stop_flag!r}):",
            "    time.sleep(0.05)",
            f"artifacts.release_artifact_lease(lid, {art_dir!r})",
        ]
    )
    proc = subprocess.Popen([sys.executable, "-c", child_code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        lid = proc.stdout.readline().strip()
        assert lid, proc.stderr.read()
        time.sleep(0.45)  # Expired by >0.15s while live child process holds OS lock
        res_live = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
        assert res_live["removed"] == 0, "Live owner MUST protect >2-day aged blob under max_age_days=1"
        assert res_live["owner_liveness_skips"] >= 1
        assert res_live["long_lived_owner_pins"] >= 1
        assert res_live["max_expired_live_pin_seconds"] >= 0.15
        assert any("Long-lived expired owner lease" in w for w in res_live["warnings"])
        assert os.path.isfile(artifacts._blob_path(sha, art_dir))
    finally:
        with open(stop_flag, "w", encoding="utf-8") as fh:
            fh.write("stop")
        proc.wait(timeout=15)

    # Once owner exits/releases, real age limit removes the stale unreferenced image cleanly.
    res_rel = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
    assert res_rel["removed"] >= 1
    assert artifacts.load_png_bytes(sha, art_dir) is None


# ---------------------------------------------------------------------------
# P2-A Test C — N5 writer protocol under real retention cap (`max_mb=1`)
# ---------------------------------------------------------------------------
def test_cp016e_p2a_test_c_n5_real_retention_cap(monkeypatch):
    art_dir = get_settings().artifacts_dir
    anc_png = _large_png_bytes(301)
    anc_sha = artifacts.store_png_bytes(anc_png, art_dir)["sha256"]
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations (id, created_at, mode, owner, detector_provenance, processing_time_ms, candidate_count, data_json, attribution_status) "
            "VALUES ('n5_anc', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL', 1.0, 0, ?, 'NOT_RUN')",
            (json.dumps({"id": "n5_anc", "satellite": {"imagery_artifacts": {"original": {"sha256": anc_sha, "bytes": len(anc_png)}}}}),),
        )

    new_png = _large_png_bytes(302)
    uri_new, sha_new = _png_data_uri(new_png)

    class _Inv:
        id = "n5_cap_inv"
        owner = "anonymous"

        def to_dict(self):
            return {
                "id": self.id,
                "created_at": "2026-01-01T00:00:00+00:00",
                "mode": "demo",
                "candidates": [],
                "satellite": {"original_image": uri_new, "detector_provenance": "CLASSICAL_DARK_SPOT"},
            }

    orig_connect = pdb._connect
    mid_prune: list[dict] = []

    class _ConnProxy:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, *args, **kwargs):
            if "INSERT INTO investigations" in str(sql):
                mid_prune.append(artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0))
            return self._inner.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    @contextmanager
    def hooked_connect():
        with orig_connect() as c:
            yield _ConnProxy(c)

    monkeypatch.setattr(pdb, "_connect", hooked_connect)
    assert pdb.save_investigation(_Inv()) is True
    monkeypatch.setattr(pdb, "_connect", orig_connect)

    assert mid_prune and mid_prune[0]["removed"] == 0
    assert artifacts.load_png_bytes(sha_new, art_dir) == new_png
    aud = artifacts.audit_artifacts(art_dir, deep=True)
    assert aud["missing_referenced_count"] == 0


# ---------------------------------------------------------------------------
# Missing `.owner.lock` fail-closed policy (Windows & POSIX) + explicit recovery
# ---------------------------------------------------------------------------
def test_cp016e_missing_owner_lock_fail_closed_and_recovery(tmp_path):
    art_dir = get_settings().artifacts_dir
    png = _large_png_bytes(401)
    sha = artifacts.store_png_bytes(png, art_dir)["sha256"]
    old_ts = time.time() - (3 * 86400)
    os.utime(artifacts._blob_path(sha, art_dir), (old_ts, old_ts))

    # Start real live owner process that acquires owner lock & valid short-TTL lease
    stop_flag = str(tmp_path / "stop_missing_lock_owner.flag")
    child_code = "\n".join(
        [
            f"import os, sys, time; sys.path.insert(0, {BACKEND_DIR!r})",
            f"os.environ.update(ARTIFACTS_DIR={art_dir!r}, DATABASE_ENABLED='false', ENV_PROVIDER='synthetic')",
            "from app.persistence import artifacts",
            f"lid = artifacts.acquire_artifact_lease([{sha!r}], {art_dir!r}, ttl_seconds=0.2, auto_renew=False)",
            "print(lid, flush=True)",
            f"while not os.path.exists({stop_flag!r}):",
            "    time.sleep(0.05)",
        ]
    )
    proc = subprocess.Popen([sys.executable, "-c", child_code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    lid: str | None = None
    try:
        lid = proc.stdout.readline().strip()
        assert lid, proc.stderr.read()
        lease_json = os.path.join(art_dir, ".leases", f"{lid}.json")
        owner_lock = os.path.join(art_dir, ".leases", f"{lid}.owner.lock")
        assert os.path.isfile(lease_json) and os.path.isfile(owner_lock)

        if os.name == "nt":
            # Windows opens without FILE_SHARE_DELETE -> external unlink while held MUST be refused,
            # preserving liveness lock natively; also test a simulated missing-lock orphaned JSON case cleanly.
            with pytest.raises(PermissionError):
                os.unlink(owner_lock)
        else:
            # POSIX permits unlinking pathname while live process retains open fd + flock on inode!
            os.unlink(owner_lock)
            assert not os.path.lexists(owner_lock)

        # Wait past TTL while owner process stays alive
        time.sleep(0.4)

        if os.name != "nt":
            norm_root = artifacts._norm_real(art_dir)
            with artifacts._acquire_lease_lock(art_dir):
                st, _ = artifacts._probe_owner_lock_state_locked(art_dir, norm_root, lid, unlink_if_free=False)
                assert st == artifacts.OWNER_STATE_MISSING
            res_posix = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
            assert res_posix["removed"] == 0, "Unlinked .owner.lock MUST NOT allow pruning live POSIX owner's image!"
            assert res_posix["status"] == "DEGRADED_CLEANUP_ERRORS"
            assert res_posix["owner_lock_probe_errors"] >= 1
            assert os.path.isfile(lease_json)
            assert os.path.isfile(artifacts._blob_path(sha, art_dir))
            assert not os.path.lexists(owner_lock), "Probe must NEVER recreate missing .owner.lock"
            # Live process missing lock still cannot be recovered without confirm, AND after exit explicit recovery works:
            with pytest.raises(ValueError, match="confirm_owner_dead=True"):
                artifacts.recover_abandoned_lease(lid, art_dir, confirm_owner_dead=False)
        else:
            # While Windows lock is still alive on disk, explicit recovery MUST refuse!
            with pytest.raises(RuntimeError, match="actively held"):
                artifacts.recover_abandoned_lease(lid, art_dir, confirm_owner_dead=True)
    finally:
        with open(stop_flag, "w", encoding="utf-8") as fh:
            fh.write("stop")
        proc.wait(timeout=15)

    # Also test platform-agnostic OWNER_STATE_MISSING valid JSON (e.g. interrupted cleanup or POSIX unlinked inode):
    miss_lid = "missing-lock-valid-lease"
    miss_json = os.path.join(art_dir, ".leases", f"{miss_lid}.json")
    os.makedirs(os.path.dirname(miss_json), exist_ok=True)
    with open(miss_json, "w", encoding="utf-8") as fh:
        json.dump({"shas": [sha], "pid": 999999, "expires_at": time.time() - 30.0, "renewed_at": time.time() - 60.0}, fh)
    res_miss = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
    assert res_miss["removed"] == 0, "Valid expired lease JSON with missing .owner.lock MUST fail closed!"
    assert res_miss["status"] == "DEGRADED_CLEANUP_ERRORS"
    assert os.path.isfile(miss_json)
    assert not os.path.lexists(artifacts._owner_lock_path(art_dir, miss_lid))
    assert os.path.isfile(artifacts._blob_path(sha, art_dir))

    # Explicit safe operator recovery resolves abandoned missing-lock leases once owner is known dead
    if os.name != "nt" and lid:
        rec = artifacts.recover_abandoned_lease(lid, art_dir, confirm_owner_dead=True)
        assert rec["removed_json"] is True
        assert rec["owner_state_before"] == artifacts.OWNER_STATE_MISSING
    rec2 = artifacts.recover_abandoned_lease(miss_lid, art_dir, confirm_owner_dead=True)
    assert rec2["removed_json"] is True
    assert not os.path.lexists(miss_json)

    res_clean = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
    assert res_clean["removed"] >= 1
    assert artifacts.load_png_bytes(sha, art_dir) is None


# ---------------------------------------------------------------------------
# `save_investigation()` — already-decoupled imagery verification matrix
# ---------------------------------------------------------------------------
def test_cp016e_save_investigation_decoupled_integrity_matrix(monkeypatch):
    art_dir = get_settings().artifacts_dir
    png = _large_png_bytes(501)
    sha = artifacts.store_png_bytes(png, art_dir)["sha256"]
    old_ts = time.time() - (2 * 86400)
    os.utime(artifacts._blob_path(sha, art_dir), (old_ts, old_ts))

    def _make_decoupled_inv(iid: str, ref_sha: str):
        class _Inv:
            id = iid
            owner = "anonymous"

            def to_dict(self):
                return {
                    "id": iid,
                    "created_at": "2026-01-01T00:00:00+00:00",
                    "mode": "demo",
                    "candidates": [],
                    "satellite": {
                        "original_image": f"/api/spill/{iid}/imagery/original",
                        "imagery_artifacts": {
                            "original": {"sha256": ref_sha, "bytes": len(png), "url": f"/api/spill/{iid}/imagery/original"}
                        },
                    },
                }

        return _Inv()

    # 1. Existing decoupled image present + concurrent pruner running pre-COMMIT -> succeeds, image preserved!
    orig_connect = pdb._connect
    mid_prune: list[dict] = []

    class _PruneOnSaveConn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, *args, **kwargs):
            if "INSERT INTO investigations" in str(sql):
                mid_prune.append(artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0))
            return self._inner.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    @contextmanager
    def hooked_connect():
        with orig_connect() as c:
            yield _PruneOnSaveConn(c)

    monkeypatch.setattr(pdb, "_connect", hooked_connect)
    assert pdb.save_investigation(_make_decoupled_inv("dec_ok", sha)) is True
    monkeypatch.setattr(pdb, "_connect", orig_connect)
    assert mid_prune and mid_prune[0]["removed"] == 0
    assert artifacts.load_png_bytes(sha, art_dir) == png
    assert pdb.load_investigation("dec_ok") is not None

    # 2. Existing decoupled image missing -> save fails safely, commits NO broken reference!
    missing_sha = hashlib.sha256(_png_bytes(599)).hexdigest()
    assert pdb.save_investigation(_make_decoupled_inv("dec_missing", missing_sha)) is False
    assert pdb.load_investigation("dec_missing") is None

    # 3. Existing decoupled image corrupt / wrong bytes on disk -> save fails safely, commits NO reference!
    tamper_png = _png_bytes(502)
    tamper_sha = artifacts.store_png_bytes(tamper_png, art_dir)["sha256"]
    with open(artifacts._blob_path(tamper_sha, art_dir), "wb") as fh:
        fh.write(_png_bytes(503))  # valid PNG header, wrong bytes for tamper_sha
    assert pdb.save_investigation(_make_decoupled_inv("dec_corrupt", tamper_sha)) is False
    assert pdb.load_investigation("dec_corrupt") is None

    # 4. Lease acquisition failure -> NO DB reference committed!
    orig_acq = artifacts.acquire_artifact_lease
    monkeypatch.setattr(artifacts, "acquire_artifact_lease", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("lease boom")))
    assert pdb.save_investigation(_make_decoupled_inv("dec_lease_fail", sha)) is False
    assert artifacts.load_png_bytes(sha, art_dir) == png
    assert pdb.load_investigation("dec_lease_fail") is None
    monkeypatch.setattr(artifacts, "acquire_artifact_lease", orig_acq)

    # 5. DB commit fails -> lease released cleanly!
    @contextmanager
    def failing_connect():
        raise sqlite3.OperationalError("simulated DB commit failure")
        yield  # pragma: no cover

    monkeypatch.setattr(pdb, "_connect", failing_connect)
    assert pdb.save_investigation(_make_decoupled_inv("dec_db_fail", sha)) is False
    monkeypatch.setattr(pdb, "_connect", orig_connect)
    assert artifacts._OWNER_LOCK_HANDLES == {}


# ---------------------------------------------------------------------------
# Orchestrator integration writer-order test (kills D13)
# ---------------------------------------------------------------------------
def test_cp016e_orchestrator_writer_protocol_integration(monkeypatch):
    pytest.importorskip("scipy")
    pytest.importorskip("fastapi")
    from app.investigation import orchestrator
    orchestrator._STORE.clear()
    art_dir = get_settings().artifacts_dir
    # Seed >1.2 MB referenced anchor so `max_mb=1` actively hunts any unleased blobs!
    anc_png = _large_png_bytes(601)
    anc_sha = artifacts.store_png_bytes(anc_png, art_dir)["sha256"]
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations (id, created_at, mode, owner, detector_provenance, processing_time_ms, candidate_count, data_json, attribution_status) "
            "VALUES ('orch_anc', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL', 1.0, 0, ?, 'NOT_RUN')",
            (json.dumps({"id": "orch_anc", "satellite": {"imagery_artifacts": {"original": {"sha256": anc_sha, "bytes": len(anc_png)}}}}),),
        )

    events: list[str] = []
    mid_prune_results: list[dict] = []
    orig_acq = artifacts.acquire_artifact_lease
    orig_store = artifacts.store_png_bytes
    orig_save = pdb.save_investigation
    orig_rel = artifacts.release_artifact_lease

    def spy_acq(*a, **kw):
        events.append("acquire")
        return orig_acq(*a, **kw)

    def spy_store(*a, **kw):
        events.append("store")
        res = orig_store(*a, **kw)
        # Trigger real retention prune right after store (BEFORE save_investigation!) to catch D13!
        mid_prune_results.append(artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0))
        return res

    def spy_save(inv_obj):
        events.append("save")
        return orig_save(inv_obj)

    def spy_rel(lid, *a, **kw):
        if lid:
            events.append("release")
        return orig_rel(lid, *a, **kw)

    monkeypatch.setattr(artifacts, "acquire_artifact_lease", spy_acq)
    monkeypatch.setattr(artifacts, "store_png_bytes", spy_store)
    monkeypatch.setattr(pdb, "save_investigation", spy_save)
    monkeypatch.setattr(artifacts, "release_artifact_lease", spy_rel)

    inv = orchestrator.run_investigation(mode="synthetic", detector="classical")

    monkeypatch.setattr(artifacts, "acquire_artifact_lease", orig_acq)
    monkeypatch.setattr(artifacts, "store_png_bytes", orig_store)
    monkeypatch.setattr(pdb, "save_investigation", orig_save)
    monkeypatch.setattr(artifacts, "release_artifact_lease", orig_rel)

    assert inv.persisted is True
    assert events.index("acquire") < events.index("store")
    assert events.index("store") < events.index("save")
    assert events.index("save") < events.index("release")
    assert mid_prune_results and all(r["removed"] == 0 for r in mid_prune_results)

    # Committed DB row and deep audit are 100% consistent with ZERO missing blobs & ZERO open leases
    loaded = pdb.load_investigation(inv.id)
    assert loaded is not None
    refs = loaded["satellite"]["imagery_artifacts"]
    for kind in ("original", "processed", "overlay"):
        assert artifacts.load_png_bytes(refs[kind]["sha256"], art_dir) is not None
    aud = artifacts.audit_artifacts(art_dir, deep=True)
    assert aud["status"] == "OK", aud
    assert aud["missing_referenced_count"] == 0
    assert artifacts._OWNER_LOCK_HANDLES == {}


# ---------------------------------------------------------------------------
# `/ready` redaction (AUTH_ENABLED true/false) & mandatory DB `not_ready`
# ---------------------------------------------------------------------------
def test_cp016e_ready_redaction_and_mandatory_db(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from app.main import app
    monkeypatch.setenv("ARTIFACT_LONG_LIVED_LEASE_WARNING_SECONDS", "0.1")
    get_settings.cache_clear()
    art_dir = get_settings().artifacts_dir
    png = _png_bytes(701)
    sha = artifacts.store_png_bytes(png, art_dir)["sha256"]

    lid = artifacts.acquire_artifact_lease([sha], art_dir, ttl_seconds=0.2, auto_renew=False)
    assert lid is not None
    try:
        time.sleep(0.35)
        client = TestClient(app)

        # 1. AUTH_ENABLED=false public `/ready` MUST NOT leak lease_id, worker PID, raw paths, or raw warnings!
        artifacts.invalidate_artifact_health_cache()
        r_pub = client.get("/ready")
        assert r_pub.status_code == 200
        pub_str = json.dumps(r_pub.json())
        assert lid not in pub_str
        assert str(os.getpid()) not in pub_str
        assert ".owner.lock" not in pub_str
        pub_art = r_pub.json()["checks"]["artifacts"]
        assert pub_art["long_lived_owner_pins"] >= 1
        assert pub_art["warning"] == "long_lived_owner_lease_active"
        assert "warnings" not in pub_art

        # 2. AUTH_ENABLED=true public `/ready` redacts internal details AND authenticated operator sees audit details
        monkeypatch.setenv("AUTH_ENABLED", "true")
        monkeypatch.setenv("AUTH_SECRET_KEY", "super-secret-cp016e-key-at-least-32-bytes")
        monkeypatch.setenv("AUTH_OPERATOR_USERNAMES", "op_user")
        get_settings.cache_clear()
        artifacts.invalidate_artifact_health_cache()

        r_auth_pub = client.get("/ready")
        assert r_auth_pub.status_code == 200
        auth_pub_str = json.dumps(r_auth_pub.json())
        assert lid not in auth_pub_str
        assert str(os.getpid()) not in auth_pub_str
        assert r_auth_pub.json()["checks"]["artifacts"]["warning"] == "long_lived_owner_lease_active"
        assert "referenced_count" not in r_auth_pub.json()["checks"]["artifacts"]

        from app.auth import create_access_token
        token = create_access_token("op_user")["access_token"]
        assert client.get("/api/artifacts/audit").status_code == 401
        r_op = client.get("/api/artifacts/audit?deep=false", headers={"Authorization": f"Bearer {token}"})
        assert r_op.status_code == 200
        assert any(lid in w for w in r_op.json()["warnings"])

        # `/health` & `/api/health` keep returning ok
        assert client.get("/health").json()["status"] == "ok"
        assert client.get("/api/health").json() == {"status": "ok"}

        # 3. Critical persistence dependency unavailable under DATABASE_MANDATORY=true -> `/ready` is not_ready!
        monkeypatch.setenv("DATABASE_MANDATORY", "true")
        monkeypatch.setenv("DATABASE_PATH", str(os.path.join(os.path.dirname(get_settings().database_path), "missing_mandatory.db")))
        get_settings.cache_clear()
        pdb.reset_schema_cache()
        r_not_ready = client.get("/ready")
        assert r_not_ready.status_code == 200
        assert r_not_ready.json()["status"] == "not_ready"
    finally:
        artifacts.release_artifact_lease(lid, art_dir)


# ---------------------------------------------------------------------------
# Post-COMMIT exception isolation (`compact_database_imagery`, `save_investigation`, `orchestrator`)
# ---------------------------------------------------------------------------
def test_cp016e_post_commit_exception_isolation(monkeypatch, tmp_path):
    art_dir = get_settings().artifacts_dir
    png = _png_bytes(801)
    uri, sha = _png_data_uri(png)

    # 1. `invalidate_artifact_health_cache` failure after COMMIT must keep `committed=True`
    db1 = str(tmp_path / "cache_err.db")
    monkeypatch.setenv("DATABASE_PATH", db1)
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.init_db()
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations VALUES ('pc_1', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL', 1.0, 0, ?, 'NOT_RUN')",
            (json.dumps({"id": "pc_1", "created_at": "2026-01-01", "mode": "demo", "satellite": {"original_image": uri}}),),
        )
    orig_inv_cache = compact_artifacts.invalidate_artifact_health_cache
    monkeypatch.setattr(compact_artifacts, "invalidate_artifact_health_cache", lambda: (_ for _ in ()).throw(RuntimeError("cache invalidation failed")))
    res1 = compact_artifacts.compact_database_imagery(db1, art_dir, backup=False, allow_custom_artifacts_dir=True)
    monkeypatch.setattr(compact_artifacts, "invalidate_artifact_health_cache", orig_inv_cache)
    assert res1["committed"] is True
    assert res1["cleanup_incomplete"] is True
    assert any("health cache invalidation failed" in w for w in res1["cleanup_warnings"])
    assert pdb.load_investigation("pc_1")["satellite"]["imagery_artifacts"]["original"]["sha256"] == sha

    # 2. `os.path.getsize` failure after COMMIT must keep `committed=True`
    db2 = str(tmp_path / "stat_err.db")
    monkeypatch.setenv("DATABASE_PATH", db2)
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.init_db()
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations VALUES ('pc_2', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL', 1.0, 0, ?, 'NOT_RUN')",
            (json.dumps({"id": "pc_2", "created_at": "2026-01-01", "mode": "demo", "satellite": {"original_image": uri}}),),
        )
    orig_getsize = compact_artifacts.os.path.getsize
    stat_calls = {"n": 0}

    def post_commit_stat_fail(p):
        stat_calls["n"] += 1
        if stat_calls["n"] >= 2:  # 1st call is size_before, 2nd call is post-COMMIT size_after
            raise OSError("stat failed post-commit")
        return orig_getsize(p)

    monkeypatch.setattr(compact_artifacts.os.path, "getsize", post_commit_stat_fail)
    res2 = compact_artifacts.compact_database_imagery(db2, art_dir, backup=False, allow_custom_artifacts_dir=True)
    monkeypatch.setattr(compact_artifacts.os.path, "getsize", orig_getsize)
    assert res2["committed"] is True
    assert res2["db_bytes_after"] is None
    assert res2["cleanup_incomplete"] is True
    assert any("size check failed" in w for w in res2["cleanup_warnings"])

    # 3. `db.save_investigation`: post-persist release failure must NOT fail persisted save!
    db3a = str(tmp_path / "save_rel.db")
    monkeypatch.setenv("DATABASE_PATH", db3a)
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.init_db()

    class _PostRelInv:
        id = "pc_save_rel"
        owner = "anonymous"

        def to_dict(self):
            return {
                "id": self.id,
                "created_at": "2026-01-01",
                "mode": "demo",
                "candidates": [],
                "satellite": {"original_image": uri, "detector_provenance": "CLASSICAL"},
            }

    orig_rel = artifacts.release_artifact_lease
    monkeypatch.setattr(artifacts, "release_artifact_lease", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("lease release failed post-save")))
    assert pdb.save_investigation(_PostRelInv()) is True
    monkeypatch.setattr(artifacts, "release_artifact_lease", orig_rel)
    assert pdb.load_investigation("pc_save_rel") is not None
    assert artifacts._OWNER_LOCK_HANDLES == {}

    # 4. `orchestrator.run_investigation`: post-persist release failure must NOT fail persisted inv!
    pytest.importorskip("scipy")
    from app.investigation import orchestrator
    db3 = str(tmp_path / "orch_rel.db")
    monkeypatch.setenv("DATABASE_PATH", db3)
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.init_db()
    monkeypatch.setattr(artifacts, "release_artifact_lease", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("lease release failed post-save")))
    inv = orchestrator.run_investigation(mode="synthetic", detector="classical")
    monkeypatch.setattr(artifacts, "release_artifact_lease", orig_rel)
    assert inv.persisted is True
    assert pdb.load_investigation(inv.id) is not None
    assert artifacts._OWNER_LOCK_HANDLES == {}


# ---------------------------------------------------------------------------
# Release-order regression test (JSON remove fails -> lock file stays paired, kills D10)
# ---------------------------------------------------------------------------
def test_cp016e_release_order_json_failure_preserves_lock(monkeypatch):
    art_dir = get_settings().artifacts_dir
    png = _large_png_bytes(901)
    sha = artifacts.store_png_bytes(png, art_dir)["sha256"]
    old_ts = time.time() - (2 * 86400)
    os.utime(artifacts._blob_path(sha, art_dir), (old_ts, old_ts))

    lid = artifacts.acquire_artifact_lease([sha], art_dir, ttl_seconds=0.2, auto_renew=False)
    assert lid is not None
    lease_json = os.path.join(art_dir, ".leases", f"{lid}.json")
    owner_lock = os.path.join(art_dir, ".leases", f"{lid}.owner.lock")
    assert os.path.isfile(lease_json) and os.path.isfile(owner_lock)

    # Fail removal of `.json`; capture state inside `os.remove` to confirm `.owner.lock` is STILL present & held!
    orig_remove = artifacts.os.remove
    owner_lock_present_at_json_fail = {"ok": False}

    def fail_json_remove(path, *a, **kw):
        if str(path).endswith(f"{lid}.json"):
            owner_lock_present_at_json_fail["ok"] = os.path.isfile(owner_lock)
            raise PermissionError("simulated failure removing lease JSON")
        return orig_remove(path, *a, **kw)

    monkeypatch.setattr(artifacts.os, "remove", fail_json_remove)
    artifacts.release_artifact_lease(lid, art_dir)
    monkeypatch.setattr(artifacts.os, "remove", orig_remove)

    assert owner_lock_present_at_json_fail["ok"] is True
    assert os.path.isfile(lease_json), "Remaining lease metadata must stay recoverable"
    assert os.path.isfile(owner_lock), "`.owner.lock` MUST stay paired on disk if `.json` removal failed (kills D10!)"
    assert lid not in artifacts._OWNER_LOCK_HANDLES, "OS handle must NOT leak"
    assert _probe_owner_lock_subprocess(art_dir, lid) == "LOCK_FREE"

    # Wait past short TTL -> normal `prune_artifacts` resolves both files cleanly WITHOUT degraded missing-lock errors!
    time.sleep(0.35)
    clean = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
    assert clean["status"] == "OK", clean
    assert clean["owner_lock_probe_errors"] == 0
    assert not os.path.lexists(lease_json)
    assert not os.path.lexists(owner_lock)
    assert artifacts.load_png_bytes(sha, art_dir) is None


# ---------------------------------------------------------------------------
# Long-lived pin warning rate limiting & escalation threshold
# ---------------------------------------------------------------------------
def test_cp016e_long_lived_warning_rate_limiting(monkeypatch):
    import types as _types

    monkeypatch.setenv("ARTIFACT_LONG_LIVED_LEASE_WARNING_SECONDS", "0.2")
    get_settings.cache_clear()
    art_dir = get_settings().artifacts_dir
    sha = artifacts.store_png_bytes(_png_bytes(1001), art_dir)["sha256"]

    warn_calls: list[dict] = []
    orig_warn = artifacts._log.warning

    def capture_warn(msg, *args, **kwargs):
        if msg == "artifact_long_lived_owner_lease_pin":
            warn_calls.append({"msg": msg, "extra": kwargs.get("extra")})
        return orig_warn(msg, *args, **kwargs)

    monkeypatch.setattr(artifacts._log, "warning", capture_warn)

    # Control time deterministically for artifacts without relaxing timing thresholds so
    # repeated cooldown scans cannot race across the 0.40s tier-1 escalation boundary under load.
    orig_time_mod = artifacts.time
    clock_state = {"offset": 0.0}
    base_wall = orig_time_mod.time()
    base_mono = orig_time_mod.monotonic()

    fake_time_mod = _types.SimpleNamespace(
        time=lambda: base_wall + clock_state["offset"],
        monotonic=lambda: base_mono + clock_state["offset"],
        perf_counter=orig_time_mod.perf_counter,
        sleep=orig_time_mod.sleep,
    )
    monkeypatch.setattr(artifacts, "time", fake_time_mod)

    lid = artifacts.acquire_artifact_lease([sha], art_dir, ttl_seconds=0.2, auto_renew=False)
    assert lid is not None
    try:
        # Step deterministically to overdue = 0.25s (>= 0.2s warn threshold, < 0.4s tier 1).
        clock_state["offset"] = 0.45

        # Repeated scans inside cooldown must emit ONLY ONE warning log, while keeping audit counts observable!
        for _ in range(5):
            aud = artifacts.audit_artifacts(art_dir, deep=False)
            assert aud["long_lived_owner_pins"] >= 1
            assert aud["warnings"]

        assert len(warn_calls) == 1
        m1 = artifacts.get_lock_metrics()
        assert m1["long_lived_warnings_emitted"] == 1
        assert m1["long_lived_warnings_suppressed"] == 4
        assert m1["active_long_lived_warned_leases"] == 1

        # Lowering/crossing a tighter threshold emits a fresh warning cleanly
        monkeypatch.setenv("ARTIFACT_LONG_LIVED_LEASE_WARNING_SECONDS", "0.05")
        get_settings.cache_clear()
        aud2 = artifacts.audit_artifacts(art_dir, deep=False)
        assert aud2["long_lived_owner_pins"] >= 1
        assert len(warn_calls) == 2
        assert artifacts.get_lock_metrics()["long_lived_warnings_emitted"] == 2
    finally:
        artifacts.release_artifact_lease(lid, art_dir)

    # Released lease resets warning state
    assert artifacts.get_lock_metrics()["active_long_lived_warned_leases"] == 0
