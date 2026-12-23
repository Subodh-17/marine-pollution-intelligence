r"""
CP-01.6C Regression Tests — Owner-Liveness Locks, Process Suspension Safety,
F03 Phase-2 Pruning Ordering, Runway Semantics, Isolated Pre-COMMIT Validation,
and Post-COMMIT Cleanup Correctness.

All tests use isolated `tmp_path` SQLite DBs (WAL mode) and artifact directories.
`backend/data/app.db` is never touched.
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import io
import json
import os
import signal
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
def _isolated_cp016c_env(tmp_path, monkeypatch):
    art_dir = tmp_path / "artifacts"
    db_file = tmp_path / "test_cp016c.db"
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


def _sha_seed(n: int) -> str:
    return hashlib.sha256(f"cp016c-seed-{n}".encode("utf-8")).hexdigest()


def _seed_legacy_inline_db(
    db_path: str,
    row_ids: list[str],
    *,
    seed_base: int = 100,
    wal_mode: bool = True,
) -> dict[str, dict[str, str]]:
    conn = sqlite3.connect(db_path)
    if wal_mode:
        conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript(pdb._SCHEMA)
    expected: dict[str, dict[str, str]] = {}
    for idx, rid in enumerate(row_ids):
        sat = {"detector_provenance": "CLASSICAL_DARK_SPOT"}
        row_shas: dict[str, str] = {}
        for k_idx, field_name in enumerate(("original_image", "processed_image", "detection_overlay")):
            raw = _png_bytes(seed_base + idx * 10 + k_idx, size=(80, 80))
            sat[field_name] = _png_data_uri(raw)
            row_shas[field_name] = hashlib.sha256(raw).hexdigest()
        payload = {
            "id": rid,
            "created_at": f"2026-04-01T00:00:{idx % 60:02d}",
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


def _suspend_process(pid: int) -> object | None:
    if os.name == "nt":
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        nt = ctypes.WinDLL("ntdll", use_last_error=True)
        handle = k32.OpenProcess(0x0800, False, int(pid))
        assert handle, f"OpenProcess failed: {ctypes.get_last_error()}"
        rc = nt.NtSuspendProcess(handle)
        assert rc == 0, f"NtSuspendProcess failed: {rc}"
        return (k32, nt, handle)
    os.kill(pid, signal.SIGSTOP)
    return pid


def _resume_process(token: object) -> None:
    if os.name == "nt":
        k32, nt, handle = token  # type: ignore[misc]
        try:
            nt.NtResumeProcess(handle)
        finally:
            k32.CloseHandle(handle)
        return
    os.kill(int(token), signal.SIGCONT)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Objective A — Test A: Real OS Process Suspension (Short & Longer than TTL)
# ---------------------------------------------------------------------------
def test_cp016c_obj_a_test_a_real_process_suspension_short_and_long(monkeypatch, tmp_path):
    """OS-suspends compaction process right after pre-COMMIT validation while another process
    prunes with max_mb=1, grace=0 (both shorter AND significantly longer than original TTL)."""
    art_dir = str(tmp_path / "susp_art")
    db_file = str(tmp_path / "susp.db")
    resume_flag = str(tmp_path / "resume.flag")
    monkeypatch.setenv("ARTIFACTS_DIR", art_dir)
    monkeypatch.setenv("DATABASE_PATH", db_file)
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()
    pdb.reset_schema_cache()

    expected = _seed_legacy_inline_db(db_file, [f"susp_{i:02d}" for i in range(12)], seed_base=4100, wal_mode=True)
    # Seed > 1 MB referenced anchor so max_mb=1 cap is exceeded immediately
    big_png = _png_bytes(4199, size=(1200, 1200))
    big_meta = artifacts.store_png_bytes(big_png, art_dir)
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations VALUES ('susp_anchor', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            (json.dumps({"id": "susp_anchor", "satellite": {"imagery_artifacts": {"original": {"sha256": big_meta["sha256"], "bytes": big_meta["bytes"]}}}}),),
        )

    # Child compacts with ttl=0.35s and min_commit_ttl_seconds=0.35s so wall-clock TTL truly expires while OS-suspended
    child_script = (
        f"import json, os, sqlite3, sys, time; sys.path.insert(0, {BACKEND_DIR!r})\n"
        f"os.environ.update(ARTIFACTS_DIR={art_dir!r}, DATABASE_PATH={db_file!r}, ENV_PROVIDER='synthetic', ARTIFACT_RETENTION_MAX_MB='1', ARTIFACT_ORPHAN_GRACE_SECONDS='0')\n"
        "from app.config import get_settings; get_settings.cache_clear()\n"
        "from app.persistence import artifacts, compact_artifacts\n"
        "orig_val = getattr(compact_artifacts, 'validate_and_refresh_lease_for_commit', None)\n"
        "if orig_val is not None:\n"
        "  def short_val(lid, req, adir=None, **kw):\n"
        "    return orig_val(lid, req, adir, min_commit_ttl_seconds=0.35)\n"
        "  compact_artifacts.validate_and_refresh_lease_for_commit = short_val\n"
        "orig_connect = sqlite3.connect\n"
        "class _Proxy:\n"
        "  def __init__(self, inner): self._inner = inner\n"
        "  @property\n"
        "  def row_factory(self): return self._inner.row_factory\n"
        "  @row_factory.setter\n"
        "  def row_factory(self, v): self._inner.row_factory = v\n"
        "  def execute(self, sql, *a, **kw):\n"
        "    if sql.strip().upper().startswith('COMMIT'):\n"
        "      print(f'READY_FOR_SUSPEND:{os.getpid()}', flush=True)\n"
        f"      while not os.path.exists({resume_flag!r}):\n"
        "        time.sleep(0.01)\n"
        "    return self._inner.execute(sql, *a, **kw)\n"
        "  def __getattr__(self, n): return getattr(self._inner, n)\n"
        f"compact_artifacts.sqlite3.connect = lambda *a, **kw: _Proxy(orig_connect(*a, **kw)) if a and os.path.abspath(str(a[0])) == os.path.abspath({db_file!r}) else orig_connect(*a, **kw)\n"
        f"summary = compact_artifacts.compact_database_imagery({db_file!r}, {art_dir!r}, backup=False, allow_custom_artifacts_dir=True, lease_ttl_seconds=0.35)\n"
        "print('COMPACT_DONE:' + json.dumps(summary), flush=True)\n"
    )

    child = subprocess.Popen(
        [sys.executable, "-c", child_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert child.stdout is not None

    susp_token = None
    try:
        child_os_pid = None
        while True:
            ln = child.stdout.readline()
            assert ln, f"Child exited prematurely: {child.stderr.read() if child.stderr else ''}"
            if ln.strip().startswith("READY_FOR_SUSPEND:"):
                child_os_pid = int(ln.strip().split(":", 1)[1])
                break

        # Freeze the actual worker OS process at kernel level (venv stub PID may differ from worker PID!)
        susp_token = _suspend_process(child_os_pid)
        susp_started = time.monotonic()

        # 1. Prune while suspended < original TTL (0.35s)
        r_short = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
        assert r_short["removed"] == 0, f"Short-suspension prune removed blobs: {r_short}"

        # 2. Wait significantly longer than TTL (and any 1.0s min commit runway) so wall-clock expires completely
        ldir = os.path.join(art_dir, ".leases")
        lease_jsons = [os.path.join(ldir, f) for f in os.listdir(ldir) if f.endswith(".json") and not f.startswith(".")]
        assert lease_jsons, "Expected active compaction lease file on disk during suspension"
        with open(lease_jsons[0], "r", encoding="utf-8") as fh:
            disk_exp = float(json.load(fh)["expires_at"])
        remaining = disk_exp - time.time()
        if remaining > -0.15:
            time.sleep(min(2.0, remaining + 0.25))
        with open(lease_jsons[0], "r", encoding="utf-8") as fh:
            disk_exp_after_sleep = float(json.load(fh)["expires_at"])
        assert disk_exp_after_sleep == disk_exp, "Heartbeat renewed while child should have been OS-suspended!"
        assert disk_exp_after_sleep < time.time(), "Lease did not pass wall-clock expiry while child suspended"

        r_long = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
        assert r_long["removed"] == 0, f"Long-suspension prune removed live owner blobs: {r_long}"
    finally:
        if susp_token is not None:
            _resume_process(susp_token)
            susp_token = None
        with open(resume_flag, "w", encoding="utf-8") as fh:
            fh.write("go")

    out, err = child.communicate(timeout=30)
    assert child.returncode == 0, err + out
    done_ln = [ln for ln in out.splitlines() if ln.startswith("COMPACT_DONE:")][-1]
    summary = json.loads(done_ln[len("COMPACT_DONE:"):])
    assert summary["rows_compacted"] == 12

    # Every committed DB row MUST still resolve every image cleanly and deep audit must be OK
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "50")
    get_settings.cache_clear()
    for rid, row_shas in expected.items():
        doc = pdb.load_investigation(rid)
        assert doc is not None
        for kind, field in artifacts.IMAGERY_KINDS.items():
            blob = artifacts.resolve_investigation_imagery_bytes(doc, kind, art_dir)
            assert blob is not None and hashlib.sha256(blob).hexdigest() == row_shas[field]
    deep = artifacts.audit_artifacts(art_dir, deep=True)
    assert deep["status"] == "OK", deep
    assert deep["missing_referenced_count"] == 0


# ---------------------------------------------------------------------------
# Objective A — Test B: Owner Process Crash Releases Lock & Cleans Up
# ---------------------------------------------------------------------------
def test_cp016c_obj_a_test_b_owner_process_crash_releases_lock_and_cleans_up(monkeypatch, tmp_path):
    art_dir = str(tmp_path / "crash_art")
    db_file = str(tmp_path / "crash.db")
    monkeypatch.setenv("ARTIFACTS_DIR", art_dir)
    monkeypatch.setenv("DATABASE_PATH", db_file)
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.init_db()

    # Keep referenced investigation > 1 MB so max_mb=1 triggers once dead orphan expires
    stay_png = _png_bytes(4201, size=(1200, 1200))
    stay_meta = artifacts.store_png_bytes(stay_png, art_dir)
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations VALUES ('stay_inv', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            (json.dumps({"id": "stay_inv", "satellite": {"imagery_artifacts": {"original": {"sha256": stay_meta["sha256"], "bytes": stay_meta["bytes"]}}}}),),
        )

    orphan_png = _png_bytes(4202, size=(240, 240))
    orphan_sha = hashlib.sha256(orphan_png).hexdigest()
    artifacts.store_png_bytes(orphan_png, art_dir)
    old = time.time() - 120
    os.utime(artifacts._blob_path(orphan_sha, art_dir), (old, old))

    crash_script = (
        f"import os, sys, time; sys.path.insert(0, {BACKEND_DIR!r})\n"
        f"os.environ.update(ARTIFACTS_DIR={art_dir!r}, DATABASE_ENABLED='false', ENV_PROVIDER='synthetic')\n"
        "from app.persistence import artifacts\n"
        f"lid = artifacts.acquire_artifact_lease([{orphan_sha!r}], {art_dir!r}, ttl_seconds=0.25, auto_renew=False)\n"
        "print('ACQUIRED:' + str(lid), flush=True)\n"
        "sys.stdin.readline()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", crash_script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    ln = proc.stdout.readline()
    assert ln.startswith("ACQUIRED:")
    lid = ln.split(":", 1)[1].strip()

    # Unexpected termination (SIGKILL / TerminateProcess): OS closes owner-liveness lock automatically!
    proc.kill()
    proc.wait(timeout=10)

    # Sleep past 0.25s TTL -> abandoned expired lease & dead owner lock must be cleaned cleanly
    time.sleep(0.35)
    r = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
    assert r["removed"] >= 1
    assert artifacts.load_png_bytes(orphan_sha, art_dir) is None
    assert artifacts.load_png_bytes(stay_meta["sha256"], art_dir) == stay_png
    assert not os.path.lexists(os.path.join(art_dir, ".leases", f"{lid}.json"))
    assert not os.path.lexists(os.path.join(art_dir, ".leases", f"{lid}.owner.lock"))

    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "50")
    get_settings.cache_clear()
    deep = artifacts.audit_artifacts(art_dir, deep=True)
    assert deep["status"] == "OK", deep
    assert deep["missing_referenced_count"] == 0


# ---------------------------------------------------------------------------
# Objective A — Test C: Concurrent Active Owner & Multiple Pruners
# ---------------------------------------------------------------------------
def test_cp016c_obj_a_test_c_concurrent_owner_and_multiple_pruners(monkeypatch, tmp_path):
    art_dir = str(tmp_path / "multi_art")
    db_file = str(tmp_path / "multi.db")
    monkeypatch.setenv("ARTIFACTS_DIR", art_dir)
    monkeypatch.setenv("DATABASE_PATH", db_file)
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.init_db()

    anchor_png = _png_bytes(4301, size=(1200, 1200))
    anchor_meta = artifacts.store_png_bytes(anchor_png, art_dir)
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations VALUES ('multi_anchor', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            (json.dumps({"id": "multi_anchor", "satellite": {"imagery_artifacts": {"original": {"sha256": anchor_meta["sha256"], "bytes": anchor_meta["bytes"]}}}}),),
        )

    live_png = _png_bytes(4302, size=(256, 256))
    live_sha = hashlib.sha256(live_png).hexdigest()
    artifacts.store_png_bytes(live_png, art_dir)
    old = time.time() - 120
    os.utime(artifacts._blob_path(live_sha, art_dir), (old, old))

    # Active owner disables auto_renew so its 0.25s TTL expires, yet stays alive holding owner lock
    owner_script = (
        f"import os, sys; sys.path.insert(0, {BACKEND_DIR!r})\n"
        f"os.environ.update(ARTIFACTS_DIR={art_dir!r}, DATABASE_ENABLED='false', ENV_PROVIDER='synthetic')\n"
        "from app.persistence import artifacts\n"
        f"lid = artifacts.acquire_artifact_lease([{live_sha!r}], {art_dir!r}, ttl_seconds=0.25, auto_renew=False)\n"
        "print('OWNER_LOCKED:' + str(lid), flush=True)\n"
        "sys.stdin.readline()\n"
        f"artifacts.release_artifact_lease(lid, {art_dir!r})\n"
        "print('OWNER_RELEASED', flush=True)\n"
    )
    owner = subprocess.Popen([sys.executable, "-c", owner_script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert owner.stdout is not None and owner.stdin is not None
    ln = owner.stdout.readline()
    assert ln.startswith("OWNER_LOCKED:")
    lid = ln.split(":", 1)[1].strip()

    try:
        # Sleep past 0.25s TTL then hammer with TWO concurrent separate-process pruners
        time.sleep(0.35)
        prune_cmd = (
            f"import json, os, sys; sys.path.insert(0, {BACKEND_DIR!r})\n"
            f"os.environ.update(DATABASE_PATH={db_file!r}, ARTIFACTS_DIR={art_dir!r}, ENV_PROVIDER='synthetic')\n"
            "from app.persistence import artifacts\n"
            "out = [artifacts.prune_artifacts(max_mb=1, max_age_days=1, grace_seconds=0) for _ in range(3)]\n"
            "print('PRUNES:' + json.dumps(out), flush=True)\n"
        )
        p1 = subprocess.Popen([sys.executable, "-c", prune_cmd], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p2 = subprocess.Popen([sys.executable, "-c", prune_cmd], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        o1, e1 = p1.communicate(timeout=30)
        o2, e2 = p2.communicate(timeout=30)
        assert p1.returncode == 0, e1 + o1
        assert p2.returncode == 0, e2 + o2
        for raw_o in (o1, o2):
            ln_p = [x for x in raw_o.splitlines() if x.startswith("PRUNES:")][-1]
            results = json.loads(ln_p[len("PRUNES:"):])
            assert all(r["removed"] == 0 and r["errors"] == 0 for r in results), results
        assert artifacts.load_png_bytes(live_sha, art_dir) == live_png
    finally:
        try:
            owner.stdin.write("RELEASE\n")
            owner.stdin.flush()
            owner.stdin.close()
        except OSError:
            pass
        owner.stdin = None
        out_own, err_own = owner.communicate(timeout=15)
    assert owner.returncode == 0, err_own + out_own

    # Once owner released explicitly, pruning removes the unreferenced blob cleanly
    r_after = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
    assert r_after["removed"] >= 1
    assert artifacts.load_png_bytes(live_sha, art_dir) is None
    assert not os.path.lexists(os.path.join(art_dir, ".leases", f"{lid}.owner.lock"))


# ---------------------------------------------------------------------------
# Objective B — F03 Phase-2 Pruning-Order Race
# ---------------------------------------------------------------------------
def test_cp016c_obj_b_f03_phase2_pruning_order_race(monkeypatch, tmp_path):
    """Commits a DB investigation and releases its pre-commit lease strictly BETWEEN Phase 2's
    initial entry and the completion of `_collect_lease_refs()`, with `os.utime` failing and
    aged duplicate blob under `max_mb=1, grace=0`. Pruner MUST detect the post-lease DB write
    and never delete the newly committed image."""
    art_dir = str(tmp_path / "f03_art")
    db_file = str(tmp_path / "f03.db")
    monkeypatch.setenv("ARTIFACTS_DIR", art_dir)
    monkeypatch.setenv("DATABASE_PATH", db_file)
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()
    pdb.reset_schema_cache()

    with pdb._connect() as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
    pdb.init_db()

    # >1 MB referenced anchor so capacity cap forces aggressive pruning
    anchor_png = _png_bytes(4401, size=(1200, 1200))
    anchor_meta = artifacts.store_png_bytes(anchor_png, art_dir)
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations VALUES ('f03_anchor', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            (json.dumps({"id": "f03_anchor", "satellite": {"imagery_artifacts": {"original": {"sha256": anchor_meta["sha256"], "bytes": anchor_meta["bytes"]}}}}),),
        )

    # Aged blob B currently orphaned on disk
    victim_png = _png_bytes(4402, size=(280, 280))
    v_meta = artifacts.store_png_bytes(victim_png, art_dir)
    v_sha = v_meta["sha256"]
    old = time.time() - 300
    os.utime(artifacts._blob_path(v_sha, art_dir), (old, old))

    # Force os.utime to fail during commit/dedup so grace=0/aged mtime cannot save B accidentally
    orig_utime = artifacts.os.utime
    monkeypatch.setattr(artifacts.os, "utime", lambda *a, **k: (_ for _ in ()).throw(PermissionError("forced utime failure")))

    # Phase 1 runs with ZERO lease protecting `v_sha`, so `v_sha` IS placed in `victims`.
    # Then inside Phase 2 (AFTER Phase 2's entry `_db_change_signature()` check passed, BEFORE
    # `_collect_lease_refs()` finishes), writer acquires lease, stores/verifies DB commit, and
    # releases lease — exact F03 Phase-2 pruning-order race!
    orig_collect_leases = artifacts._collect_lease_refs
    collect_calls = {"n": 0}
    injected = {"done": False}

    def hooked_collect_leases(root, now, *, prune_expired=False):
        collect_calls["n"] += 1
        # Call #1 is Phase 1 (outside .retention.lock). Call #2 is inside Phase 2 (.retention.lock),
        # which runs AFTER Phase 2's initial `_db_change_signature()` check in the old code!
        if prune_expired and collect_calls["n"] == 2 and not injected["done"]:
            injected["done"] = True
            writer_lid = artifacts.acquire_artifact_lease([v_sha], art_dir, ttl_seconds=60.0)
            assert writer_lid is not None
            try:
                with pdb._connect() as conn:
                    conn.execute(
                        "INSERT INTO investigations VALUES ('f03_committed', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
                        (json.dumps({"id": "f03_committed", "satellite": {"imagery_artifacts": {"original": {"sha256": v_sha, "bytes": v_meta["bytes"]}}}}),),
                    )
                pdb._bump_db_write_seq()
            finally:
                artifacts.release_artifact_lease(writer_lid, art_dir)
        return orig_collect_leases(root, now, prune_expired=prune_expired)

    monkeypatch.setattr(artifacts, "_collect_lease_refs", hooked_collect_leases)
    try:
        prune_res = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
    finally:
        monkeypatch.setattr(artifacts, "_collect_lease_refs", orig_collect_leases)
        monkeypatch.setattr(artifacts.os, "utime", orig_utime)

    assert injected["done"] is True
    assert prune_res["removed"] == 0, prune_res
    assert prune_res["status"] in ("OK", "OVER_CAPACITY_REFERENCED"), prune_res
    assert artifacts.load_png_bytes(v_sha, art_dir) == victim_png

    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "50")
    get_settings.cache_clear()
    deep = artifacts.audit_artifacts(art_dir, deep=True)
    assert deep["status"] == "OK", deep
    assert deep["missing_referenced_count"] == 0


# ---------------------------------------------------------------------------
# Objective C — Lease Runway Preserved Across Repeated Renewal
# ---------------------------------------------------------------------------
def test_cp016c_obj_c_lease_runway_not_shortened_by_heartbeat_renewal():
    art_dir = get_settings().artifacts_dir
    png = _png_bytes(4501, size=(64, 64))
    meta = artifacts.store_png_bytes(png, art_dir)
    sha = meta["sha256"]

    lid = artifacts.acquire_artifact_lease([sha], art_dir, ttl_seconds=0.4, auto_renew=True)
    assert lid is not None
    try:
        artifacts.validate_and_refresh_lease_for_commit(lid, {sha}, art_dir, min_commit_ttl_seconds=30.0)
        lease_file = os.path.join(art_dir, ".leases", f"{lid}.json")
        with open(lease_file, "r", encoding="utf-8") as fh:
            exp_after_commit_val = float(json.load(fh)["expires_at"])

        # Repeated short-TTL renewals (direct + heartbeat) MUST NOT overwrite 30s runway down to 0.4s
        for _ in range(5):
            assert artifacts.renew_artifact_lease(lid, art_dir, ttl_seconds=0.4) is True
        time.sleep(0.35)

        with open(lease_file, "r", encoding="utf-8") as fh:
            exp_after_renewals = float(json.load(fh)["expires_at"])
        assert exp_after_renewals >= exp_after_commit_val, (
            f"Renewal shortened commit runway: {exp_after_renewals} < {exp_after_commit_val}"
        )
        with artifacts._LEASE_LOCK:
            assert artifacts._INFLIGHT_LEASES[lid][2] >= exp_after_commit_val
    finally:
        artifacts.release_artifact_lease(lid, art_dir)


# ---------------------------------------------------------------------------
# Objective D — Isolated Tests for All 3 Pre-COMMIT Validation Branches
# ---------------------------------------------------------------------------
def test_cp016c_obj_d_1_isolates_required_shas_subset_check():
    """Disk & memory match (`disk_shas == mem_shas == {sha_1}`), unexpired, ONLY `req_shas - disk_shas` triggers!"""
    art_dir = get_settings().artifacts_dir
    sha_1 = _sha_seed(4601)
    sha_2 = _sha_seed(4602)
    lid = artifacts.acquire_artifact_lease([sha_1], art_dir, ttl_seconds=60.0)
    assert lid is not None
    try:
        with pytest.raises(artifacts.LeaseValidationError, match="missing.*required"):
            artifacts.validate_and_refresh_lease_for_commit(lid, {sha_1, sha_2}, art_dir)
    finally:
        artifacts.release_artifact_lease(lid, art_dir)


def test_cp016c_obj_d_2_isolates_commit_min_runway_refresh():
    """Valid consistent lease covering all req_shas with short remaining TTL MUST be extended to min_commit_ttl_seconds."""
    art_dir = get_settings().artifacts_dir
    sha_1 = _sha_seed(4603)
    lid = artifacts.acquire_artifact_lease([sha_1], art_dir, ttl_seconds=0.5)
    assert lid is not None
    try:
        t0 = time.time()
        artifacts.validate_and_refresh_lease_for_commit(lid, {sha_1}, art_dir, min_commit_ttl_seconds=30.0)
        lease_file = os.path.join(art_dir, ".leases", f"{lid}.json")
        with open(lease_file, "r", encoding="utf-8") as fh:
            disk_exp = float(json.load(fh)["expires_at"])
        assert disk_exp >= (t0 + 29.0)
        with artifacts._LEASE_LOCK:
            assert artifacts._INFLIGHT_LEASES[lid][2] >= (t0 + 29.0)
    finally:
        artifacts.release_artifact_lease(lid, art_dir)


def test_cp016c_obj_d_3_isolates_disk_vs_memory_consistency_check(monkeypatch, tmp_path):
    """Both disk & memory cover 100% of `req_shas`, valid & unexpired, ONLY `disk_shas != mem_shas` catches mismatch!"""
    art_dir = str(tmp_path / "d3_art")
    db_file = str(tmp_path / "d3.db")
    monkeypatch.setenv("ARTIFACTS_DIR", art_dir)
    monkeypatch.setenv("DATABASE_PATH", db_file)
    get_settings.cache_clear()
    pdb.reset_schema_cache()

    _seed_legacy_inline_db(db_file, ["d3_row"], seed_base=4650, wal_mode=True)
    extra_sha = _sha_seed(4699)
    orig_val = compact_artifacts.validate_and_refresh_lease_for_commit

    def add_extra_on_disk_only(lid, req_shas, adir=None, **kw):
        lpath = os.path.join(art_dir, ".leases", f"{lid}.json")
        with open(lpath, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        # Disk is a strict SUPERSET of mem_shas & req_shas -> req_shas - disk_shas is empty!
        doc["shas"] = sorted(set(doc["shas"]) | {extra_sha})
        with open(lpath, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        return orig_val(lid, req_shas, adir, **kw)

    monkeypatch.setattr(compact_artifacts, "validate_and_refresh_lease_for_commit", add_extra_on_disk_only)
    with pytest.raises(artifacts.LeaseValidationError, match="do not match in-memory"):
        compact_artifacts.compact_database_imagery(db_file, art_dir, backup=False, allow_custom_artifacts_dir=True)

    # DB rolled back cleanly
    doc = pdb.load_investigation("d3_row")
    assert doc is not None and "imagery_artifacts" not in doc["satellite"]


# ---------------------------------------------------------------------------
# Objective E — Post-COMMIT Cleanup Correctness & Connection Close Guarantee
# ---------------------------------------------------------------------------
def test_cp016c_obj_e_post_commit_lease_release_failure_and_rollback_cleanup(monkeypatch, tmp_path):
    art_dir = str(tmp_path / "obe_art")
    db_ok = str(tmp_path / "obe_ok.db")
    monkeypatch.setenv("ARTIFACTS_DIR", art_dir)
    monkeypatch.setenv("DATABASE_PATH", db_ok)
    get_settings.cache_clear()
    pdb.reset_schema_cache()

    expected = _seed_legacy_inline_db(db_ok, ["obe_1", "obe_2"], seed_base=4700, wal_mode=True)

    orig_release = compact_artifacts.release_artifact_lease
    orig_connect = sqlite3.connect
    close_calls = {"ok": 0, "rb": 0}
    rb_calls = {"n": 0}
    captured_lid: list[str] = []

    class _TrackedConn:
        def __init__(self, inner, bucket):
            self._inner = inner
            self._bucket = bucket

        @property
        def row_factory(self):
            return self._inner.row_factory

        @row_factory.setter
        def row_factory(self, v):
            self._inner.row_factory = v

        def close(self):
            close_calls[self._bucket] += 1
            return self._inner.close()

        def execute(self, sql, *a, **kw):
            if self._bucket == "rb" and sql.strip().upper().startswith("ROLLBACK"):
                rb_calls["n"] += 1
                if rb_calls["n"] >= 2:  # Skip initial exclusivity probe ROLLBACK; fail on actual error ROLLBACK
                    raise sqlite3.OperationalError("simulated rollback failure")
            return self._inner.execute(sql, *a, **kw)

        def __getattr__(self, n):
            return getattr(self._inner, n)

    def broken_post_commit_release(lid, adir=None):
        captured_lid.append(str(lid))
        # Simulate release error AFTER freeing/or before freeing to verify both outcome and handle cleanup
        raise OSError("simulated post-commit release failure")

    monkeypatch.setattr(compact_artifacts, "release_artifact_lease", broken_post_commit_release)
    monkeypatch.setattr(
        compact_artifacts.sqlite3,
        "connect",
        lambda *a, **kw: (
            _TrackedConn(orig_connect(*a, **kw), "ok")
            if a and os.path.abspath(str(a[0])) == os.path.abspath(db_ok)
            else orig_connect(*a, **kw)
        ),
    )
    try:
        summary = compact_artifacts.compact_database_imagery(
            db_ok, art_dir, backup=False, allow_custom_artifacts_dir=True, lease_ttl_seconds=0.35
        )
    finally:
        monkeypatch.setattr(compact_artifacts, "release_artifact_lease", orig_release)
        monkeypatch.setattr(compact_artifacts.sqlite3, "connect", orig_connect)

    # DB transaction committed cleanly -> MUST report committed=True & non-silent cleanup_warnings, NOT raise!
    assert summary["committed"] is True
    assert summary["rows_compacted"] == 2
    assert summary["cleanup_warnings"] and "simulated post-commit release failure" in summary["cleanup_warnings"][0]
    assert close_calls["ok"] == 1
    for rid, rshas in expected.items():
        doc = pdb.load_investigation(rid)
        assert doc is not None
        for kind, field in artifacts.IMAGERY_KINDS.items():
            blob = artifacts.resolve_investigation_imagery_bytes(doc, kind, art_dir)
            assert blob is not None and hashlib.sha256(blob).hexdigest() == rshas[field]

    # Clean up the simulated unreleased lease and confirm future audit works cleanly
    if captured_lid:
        orig_release(captured_lid[0], art_dir)
    assert artifacts.audit_artifacts(art_dir, deep=True)["status"] == "OK"

    # Case 2: Pre-commit failure + ROLLBACK failure + release failure -> original exception propagates & conn closes!
    db_rb = str(tmp_path / "obe_rb.db")
    monkeypatch.setenv("DATABASE_PATH", db_rb)
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    _seed_legacy_inline_db(db_rb, ["rb_only"], seed_base=4800, wal_mode=True)

    monkeypatch.setattr(
        compact_artifacts,
        "validate_and_refresh_lease_for_commit",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("pre-commit abort root cause")),
    )
    monkeypatch.setattr(compact_artifacts, "release_artifact_lease", broken_post_commit_release)
    monkeypatch.setattr(
        compact_artifacts.sqlite3,
        "connect",
        lambda *a, **kw: (
            _TrackedConn(orig_connect(*a, **kw), "rb")
            if a and os.path.abspath(str(a[0])) == os.path.abspath(db_rb)
            else orig_connect(*a, **kw)
        ),
    )
    try:
        with pytest.raises(RuntimeError, match="pre-commit abort root cause"):
            compact_artifacts.compact_database_imagery(db_rb, art_dir, backup=False, allow_custom_artifacts_dir=True)
    finally:
        monkeypatch.setattr(compact_artifacts, "release_artifact_lease", orig_release)
        monkeypatch.setattr(compact_artifacts.sqlite3, "connect", orig_connect)
    assert close_calls["rb"] == 1
