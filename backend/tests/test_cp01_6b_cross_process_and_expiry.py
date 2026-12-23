r"""
CP-01.6B Regression Tests — Cross-Process Lease Locking, Expiry Fail-Closed,
Compaction Pre-Commit Lease Validation, Extension Fail-Closed, and Nested Lock Re-Entrancy:
  - N1: Real second-process `.leases.lock` contention, expiry-vs-renewal race, concurrent cross-process scan
  - N2: Expired leases fail closed on renew/extend, clear heartbeat ownership, and read-only audits never strip active heartbeats
  - F07: Compaction validates lease existence, expiry, consistency, and full SHA coverage immediately before COMMIT
  - F08: Caller-owned lease extension failure aborts compaction without fallback lease & rolls back cleanly
  - N4: Nested `_acquire_lease_lock` re-entrancy on same thread never hits 10s OS-lock self-deadlock

All tests run strictly against isolated `tmp_path` SQLite DBs and artifact directories. `backend/data/app.db` is never touched.
"""
from __future__ import annotations

import base64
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
def _isolated_cp016b_env(tmp_path, monkeypatch):
    art_dir = tmp_path / "artifacts"
    db_file = tmp_path / "test_cp016b.db"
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
    return hashlib.sha256(f"cp016b-seed-{n}".encode("utf-8")).hexdigest()


def _seed_legacy_inline_db(db_path: str, row_ids: list[str], *, seed_base: int = 100) -> dict[str, dict[str, str]]:
    conn = sqlite3.connect(db_path)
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
            "created_at": f"2026-03-01T00:00:{idx % 60:02d}",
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


def _spawn_lock_holder(art_dir: str, *, extend_lease_id: str | None = None, extend_sha: str | None = None) -> subprocess.Popen:
    script = (
        f"import os, sys; sys.path.insert(0, {BACKEND_DIR!r})\n"
        f"os.environ.update(ARTIFACTS_DIR={art_dir!r}, DATABASE_ENABLED='false', ENV_PROVIDER='synthetic')\n"
        "from app.persistence import artifacts\n"
        f"art_dir = {art_dir!r}\n"
        f"ext_lid = {extend_lease_id!r}\n"
        f"ext_sha = {extend_sha!r}\n"
        "with artifacts._acquire_lease_lock(art_dir):\n"
        "    if ext_lid and ext_sha:\n"
        "        ok = artifacts.extend_artifact_lease(ext_lid, [ext_sha], art_dir)\n"
        "        assert ok, 'holder extend failed'\n"
        "    print('LOCKED', flush=True)\n"
        "    sys.stdin.readline()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None and proc.stdin is not None
    while True:
        line = proc.stdout.readline()
        assert line, f"Lock holder exited early: {proc.stderr.read()}"
        if line.strip() == "LOCKED":
            return proc


def _release_lock_holder(proc: subprocess.Popen) -> None:
    try:
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.write("RELEASE\n")
            proc.stdin.flush()
            proc.stdin.close()
    except OSError:
        pass
    rc = proc.wait(timeout=15)
    assert rc == 0, f"Lock holder failed: {proc.stderr.read() if proc.stderr else ''}"


# ---------------------------------------------------------------------------
# N4: Nested lease lock acquisition must never self-deadlock on OS handle
# ---------------------------------------------------------------------------
def test_cp016b_n4_nested_lease_lock_no_os_self_deadlock():
    art_dir = get_settings().artifacts_dir
    sha_1 = _sha_seed(1)
    sha_2 = _sha_seed(2)
    lease_id = artifacts.acquire_artifact_lease([sha_1], art_dir, ttl_seconds=20.0)
    assert lease_id is not None

    try:
        t0 = time.perf_counter()
        with artifacts._acquire_lease_lock(art_dir):
            with artifacts._acquire_lease_lock(art_dir):
                assert artifacts.extend_artifact_lease(lease_id, [sha_2], art_dir) is True
                assert artifacts.renew_artifact_lease(lease_id, art_dir, ttl_seconds=25.0) is True
        elapsed = time.perf_counter() - t0
        assert elapsed < 1.5, f"Nested lease lock stalled/self-deadlocked ({elapsed:.3f}s)"

        # Prove outer lock STILL blocks a second OS process when held!
        with artifacts._acquire_lease_lock(art_dir):
            probe_code = (
                f"import os, sys, time; sys.path.insert(0, {BACKEND_DIR!r})\n"
                f"os.environ.update(ARTIFACTS_DIR={art_dir!r}, DATABASE_ENABLED='false', ENV_PROVIDER='synthetic')\n"
                "from app.persistence import artifacts\n"
                # Override wait deadline via fast monkeypatch? Wait: use non-blocking OS lock probe to prove lock IS held!
                "import msvcrt\n"
                f"fh = open(os.path.join({art_dir!r}, '.leases.lock'), 'a+b')\n"
                "try:\n"
                "    fh.seek(0)\n"
                "    try:\n"
                "        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)\n"
                "        print('UNLOCKED', flush=True)\n"
                "    except OSError:\n"
                "        print('HELD', flush=True)\n"
                "finally:\n"
                "    fh.close()\n"
            )
            if os.name == "nt":
                proc = subprocess.run([sys.executable, "-c", probe_code], capture_output=True, text=True, timeout=15)
                assert proc.returncode == 0, proc.stderr
                assert proc.stdout.strip().splitlines()[-1] == "HELD"
    finally:
        artifacts.release_artifact_lease(lease_id, art_dir)


# ---------------------------------------------------------------------------
# N1: Real cross-process lock contention (renew, scan, release, expiry vs prune)
# ---------------------------------------------------------------------------
def test_cp016b_n1_test_a_real_second_process_lock_contention():
    art_dir = get_settings().artifacts_dir
    sha_1 = _sha_seed(10)
    sha_2 = _sha_seed(11)
    lease_id = artifacts.acquire_artifact_lease([sha_1], art_dir, ttl_seconds=20.0)
    assert lease_id is not None

    holder = _spawn_lock_holder(art_dir, extend_lease_id=lease_id, extend_sha=sha_2)
    renew_done = threading.Event()
    out: dict[str, object] = {}
    try:
        def do_renew():
            try:
                out["ok"] = artifacts.renew_artifact_lease(lease_id, art_dir, ttl_seconds=30.0)
            except BaseException as exc:
                out["exc"] = exc
            finally:
                renew_done.set()

        t = threading.Thread(target=do_renew)
        t.start()
        # While external process holds .leases.lock, renew MUST wait on the OS lock!
        assert renew_done.wait(timeout=0.35) is False, "renew bypassed active second-process OS lock!"
    finally:
        _release_lock_holder(holder)

    assert renew_done.wait(timeout=5.0) is True
    t.join(timeout=5.0)
    assert "exc" not in out
    assert out.get("ok") is True

    # Authoritative disk state extended by holder MUST be preserved on disk and synced to memory
    lease_path = os.path.join(art_dir, ".leases", f"{lease_id}.json")
    with open(lease_path, "r", encoding="utf-8") as fh:
        assert {sha_1, sha_2}.issubset(set(json.load(fh)["shas"]))
    with artifacts._LEASE_LOCK:
        mem = artifacts._INFLIGHT_LEASES.get(lease_id)
    assert mem is not None and {sha_1, sha_2}.issubset(mem[1])
    artifacts.release_artifact_lease(lease_id, art_dir)


def test_cp016b_n1_test_a_scan_and_release_serialize_against_second_process_lock():
    art_dir = get_settings().artifacts_dir
    sha_1 = _sha_seed(12)
    lease_id = artifacts.acquire_artifact_lease([sha_1], art_dir, ttl_seconds=20.0)
    assert lease_id is not None
    lease_path = os.path.join(art_dir, ".leases", f"{lease_id}.json")

    # 1. Verify _collect_lease_refs (prune lease scan) blocks on second-process OS lock
    holder1 = _spawn_lock_holder(art_dir)
    scan_done = threading.Event()
    scan_out: dict[str, object] = {}
    try:
        def do_scan():
            try:
                scan_out["refs"] = artifacts._collect_lease_refs(art_dir, time.time(), prune_expired=True)
            except BaseException as exc:
                scan_out["exc"] = exc
            finally:
                scan_done.set()

        ts = threading.Thread(target=do_scan)
        ts.start()
        assert scan_done.wait(timeout=0.35) is False, "lease scan bypassed second-process OS lock!"
    finally:
        _release_lock_holder(holder1)
    assert scan_done.wait(timeout=5.0) is True
    ts.join(timeout=5.0)
    assert "exc" not in scan_out
    assert sha_1 in scan_out["refs"]  # type: ignore[operator]

    # 2. Verify release_artifact_lease blocks on second-process OS lock
    holder2 = _spawn_lock_holder(art_dir)
    rel_done = threading.Event()
    rel_out: dict[str, object] = {}
    try:
        def do_release():
            try:
                artifacts.release_artifact_lease(lease_id, art_dir)
            except BaseException as exc:
                rel_out["exc"] = exc
            finally:
                rel_done.set()

        tr = threading.Thread(target=do_release)
        tr.start()
        assert rel_done.wait(timeout=0.35) is False, "release bypassed second-process OS lock!"
        assert os.path.lexists(lease_path)
    finally:
        _release_lock_holder(holder2)
    assert rel_done.wait(timeout=5.0) is True
    tr.join(timeout=5.0)
    assert "exc" not in rel_out
    assert not os.path.lexists(lease_path)


def test_cp016b_n1_test_b_expiry_pruning_vs_renewal_separate_processes(monkeypatch):
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()
    art_dir = get_settings().artifacts_dir
    db_path = get_settings().database_path
    pdb.init_db()

    # Anchor >1 MB referenced blob so retention cap forces cleanup of any unleased expired blob
    anchor_png = _png_bytes(9001, size=(1200, 1200))
    anchor_meta = artifacts.store_png_bytes(anchor_png, art_dir)
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations VALUES ('n1b_anchor', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            (json.dumps({"id": "n1b_anchor", "satellite": {"imagery_artifacts": {"original": {"sha256": anchor_meta["sha256"], "bytes": anchor_meta["bytes"]}}}}),),
        )

    for round_idx in range(3):
        victim_png = _png_bytes(9100 + round_idx, size=(300, 300))
        v_meta = artifacts.store_png_bytes(victim_png, art_dir)
        v_sha = v_meta["sha256"]
        old = time.time() - 120
        os.utime(artifacts._blob_path(v_sha, art_dir), (old, old))

        # Acquire 0.25s lease in a short-lived exited subprocess (simulating abandoned/crashed owner)
        # so its owner-liveness lock is released cleanly by OS exit when expiry arrives.
        acq_cmd = (
            f"import os, sys; sys.path.insert(0, {BACKEND_DIR!r})\n"
            f"os.environ.update(ARTIFACTS_DIR={art_dir!r}, DATABASE_ENABLED='false', ENV_PROVIDER='synthetic')\n"
            "from app.persistence import artifacts\n"
            f"lid = artifacts.acquire_artifact_lease([{v_sha!r}], {art_dir!r}, ttl_seconds=0.25, auto_renew=False)\n"
            "print('LID:' + str(lid), flush=True)\n"
            "os._exit(0)\n"
        )
        p_acq = subprocess.run([sys.executable, "-c", acq_cmd], capture_output=True, text=True, timeout=20)
        assert p_acq.returncode == 0, p_acq.stderr + p_acq.stdout
        lid = [ln for ln in p_acq.stdout.splitlines() if ln.startswith("LID:")][-1].split(":", 1)[1].strip()
        time.sleep(0.32)

        prune_cmd = (
            f"import json, os, sys; sys.path.insert(0, {BACKEND_DIR!r})\n"
            f"os.environ.update(DATABASE_PATH={db_path!r}, ARTIFACTS_DIR={art_dir!r}, ENV_PROVIDER='synthetic')\n"
            "from app.persistence import artifacts\n"
            "res = artifacts.prune_artifacts(max_mb=1, max_age_days=1, grace_seconds=0)\n"
            "print('PRUNE:' + json.dumps(res), flush=True)\n"
        )
        renew_cmd = (
            f"import json, os, sys; sys.path.insert(0, {BACKEND_DIR!r})\n"
            f"os.environ.update(ARTIFACTS_DIR={art_dir!r}, DATABASE_ENABLED='false', ENV_PROVIDER='synthetic')\n"
            "from app.persistence import artifacts\n"
            f"ok = artifacts.renew_artifact_lease({lid!r}, {art_dir!r}, ttl_seconds=30.0)\n"
            "print('RENEW:' + json.dumps({'ok': ok}), flush=True)\n"
        )
        p_prune = subprocess.Popen([sys.executable, "-c", prune_cmd], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p_renew = subprocess.Popen([sys.executable, "-c", renew_cmd], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p_out, p_err = p_prune.communicate(timeout=20)
        r_out, r_err = p_renew.communicate(timeout=20)
        assert p_prune.returncode == 0, p_err + p_out
        assert p_renew.returncode == 0, r_err + r_out

        renew_line = [ln for ln in r_out.splitlines() if ln.startswith("RENEW:")][-1]
        prune_line = [ln for ln in p_out.splitlines() if ln.startswith("PRUNE:")][-1]
        prune_res = json.loads(prune_line[len("PRUNE:"):])
        assert json.loads(renew_line[len("RENEW:"):])["ok"] is False
        assert prune_res["status"] in ("OK", "OVER_CAPACITY_REFERENCED")
        assert prune_res["removed"] >= 1
        assert not os.path.lexists(os.path.join(art_dir, ".leases", f"{lid}.json"))
        # Also verify owner memory state does NOT allow late revival either
        assert artifacts.renew_artifact_lease(lid, art_dir, ttl_seconds=30.0) is False
        assert not os.path.lexists(os.path.join(art_dir, ".leases", f"{lid}.json"))
        assert artifacts.load_png_bytes(v_sha, art_dir) is None


def test_cp016b_n1_test_c_concurrent_cross_process_lease_scan_and_updates():
    art_dir = get_settings().artifacts_dir
    db_path = get_settings().database_path
    pdb.init_db()
    png = _png_bytes(9501, size=(128, 128))
    meta = artifacts.store_png_bytes(png, art_dir)
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations VALUES ('scan_inv', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            (json.dumps({"id": "scan_inv", "satellite": {"imagery_artifacts": {"original": {"sha256": meta["sha256"], "bytes": meta["bytes"]}}}}),),
        )

    scanner_code = (
        f"import json, os, sys; sys.path.insert(0, {BACKEND_DIR!r})\n"
        f"os.environ.update(DATABASE_PATH={db_path!r}, ARTIFACTS_DIR={art_dir!r}, ENV_PROVIDER='synthetic')\n"
        "from app.persistence import artifacts\n"
        "errors = []\n"
        "scans = 0\n"
        "for line in sys.stdin:\n"
        "  if line.strip() == 'STOP':\n"
        "    break\n"
        "  res = artifacts.audit_artifacts(deep=False)\n"
        "  scans += 1\n"
        "  if res['status'] != 'OK':\n"
        "    errors.append(res)\n"
        "  print('SCANNED:' + json.dumps({'scans': scans, 'status': res['status']}), flush=True)\n"
        "print('FINAL:' + json.dumps({'scans': scans, 'errors': errors}), flush=True)\n"
    )
    scanner = subprocess.Popen(
        [sys.executable, "-c", scanner_code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert scanner.stdin is not None and scanner.stdout is not None

    scan_stop = threading.Event()
    scan_results: list[dict] = []

    def pump_scans():
        while not scan_stop.is_set():
            try:
                scanner.stdin.write("SCAN\n")
                scanner.stdin.flush()
                ln = scanner.stdout.readline()
                if ln.startswith("SCANNED:"):
                    scan_results.append(json.loads(ln[len("SCANNED:"):]))
            except OSError:
                break

    t_scan = threading.Thread(target=pump_scans)
    t_scan.start()
    try:
        for i in range(30):
            raw_blob = _png_bytes(10_000 + i, size=(48, 48))
            b_meta = artifacts.store_png_bytes(raw_blob, art_dir)
            ext_blob = _png_bytes(20_000 + i, size=(48, 48))
            e_meta = artifacts.store_png_bytes(ext_blob, art_dir)
            lid = artifacts.acquire_artifact_lease([b_meta["sha256"]], art_dir, ttl_seconds=10.0)
            assert lid is not None
            assert artifacts.extend_artifact_lease(lid, [e_meta["sha256"]], art_dir) is True
            assert artifacts.renew_artifact_lease(lid, art_dir, ttl_seconds=15.0) is True
            artifacts.release_artifact_lease(lid, art_dir)
    finally:
        scan_stop.set()
        t_scan.join(timeout=10.0)
        try:
            scanner.stdin.write("STOP\n")
            scanner.stdin.flush()
            scanner.stdin.close()
        except OSError:
            pass
        scanner.stdin = None
        out_s, err_s = scanner.communicate(timeout=15)

    assert scanner.returncode == 0, err_s + out_s
    assert len(scan_results) >= 1
    assert all(item["status"] == "OK" for item in scan_results), scan_results
    deep = artifacts.audit_artifacts(art_dir, deep=True)
    assert deep["status"] == "OK"
    assert deep["missing_referenced_count"] == 0


# ---------------------------------------------------------------------------
# N2: Expired leases must fail closed + read-only audit must not destroy heartbeat
# ---------------------------------------------------------------------------
def test_cp016b_n2_expired_lease_cannot_be_revived_and_clears_heartbeat():
    art_dir = get_settings().artifacts_dir
    sha_1 = _sha_seed(501)
    sha_2 = _sha_seed(502)

    # 1. Expired lease without auto_renew -> renew and extend MUST fail closed cleanly
    lid = artifacts.acquire_artifact_lease([sha_1], art_dir, ttl_seconds=0.25, auto_renew=False)
    assert lid is not None
    lease_file = os.path.join(art_dir, ".leases", f"{lid}.json")
    time.sleep(0.35)

    assert artifacts.renew_artifact_lease(lid, art_dir, ttl_seconds=30.0) is False
    assert artifacts.extend_artifact_lease(lid, [sha_2], art_dir, ttl_seconds=30.0) is False
    with artifacts._LEASE_LOCK:
        assert lid not in artifacts._INFLIGHT_LEASES
    with artifacts._LEASE_RENEWAL_THREADS_LOCK:
        assert lid not in artifacts._LEASE_RENEWAL_REGISTRY

    # If file still exists on disk cleanly, its expires_at MUST NOT have been bumped!
    if os.path.exists(lease_file):
        with open(lease_file, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        assert float(doc["expires_at"]) < time.time()
    artifacts.release_artifact_lease(lid, art_dir)

    # 2. Stalled auto-renew heartbeat past expiry -> rejection clears heartbeat registry permanently
    lid_hb = artifacts.acquire_artifact_lease([sha_1], art_dir, ttl_seconds=0.25, auto_renew=True)
    assert lid_hb is not None
    with artifacts._LEASE_RENEWAL_THREADS_LOCK:
        assert lid_hb in artifacts._LEASE_RENEWAL_REGISTRY
        # Push next_renew_at far out to simulate heartbeat thread stall past TTL
        rdir, ttl_s, _ = artifacts._LEASE_RENEWAL_REGISTRY[lid_hb]
        artifacts._LEASE_RENEWAL_REGISTRY[lid_hb] = (rdir, ttl_s, time.monotonic() + 60.0)

    time.sleep(0.35)
    assert artifacts.renew_artifact_lease(lid_hb, art_dir, ttl_seconds=30.0) is False
    with artifacts._LEASE_RENEWAL_THREADS_LOCK:
        assert lid_hb not in artifacts._LEASE_RENEWAL_REGISTRY
    with artifacts._LEASE_LOCK:
        assert lid_hb not in artifacts._INFLIGHT_LEASES
    artifacts.release_artifact_lease(lid_hb, art_dir)

    # 3. Read-only audit (`prune_expired=False`) MUST NOT destroy legitimate heartbeat ownership
    # even if in-memory `mem_exp` lagged behind an authoritative on-disk renewal by another process!
    ro_blob = _png_bytes(9550, size=(48, 48))
    ro_meta = artifacts.store_png_bytes(ro_blob, art_dir)
    lid_ro = artifacts.acquire_artifact_lease([ro_meta["sha256"]], art_dir, ttl_seconds=5.0, auto_renew=True)
    assert lid_ro is not None
    try:
        # Simulate external process renewing on disk, while owner in-memory tuple has stale past mem_exp
        with artifacts._LEASE_LOCK:
            norm_r, shas_r, _ = artifacts._INFLIGHT_LEASES[lid_ro]
            artifacts._INFLIGHT_LEASES[lid_ro] = (norm_r, shas_r, time.time() - 5.0)
        audit_res = artifacts.audit_artifacts(art_dir, deep=False)
        assert audit_res["status"] == "OK"
        with artifacts._LEASE_RENEWAL_THREADS_LOCK:
            assert lid_ro in artifacts._LEASE_RENEWAL_REGISTRY
        assert os.path.isfile(os.path.join(art_dir, ".leases", f"{lid_ro}.json"))
        # Active lease remains valid & renewable after read-only audit
        assert artifacts.renew_artifact_lease(lid_ro, art_dir, ttl_seconds=10.0) is True
    finally:
        artifacts.release_artifact_lease(lid_ro, art_dir)


# ---------------------------------------------------------------------------
# F07: Compaction must validate lease validity immediately before COMMIT
# ---------------------------------------------------------------------------
def test_cp016b_f07_compaction_commit_lease_validation_cases(monkeypatch, tmp_path):
    art_dir = str(tmp_path / "f07_art")
    monkeypatch.setenv("ARTIFACTS_DIR", art_dir)
    get_settings.cache_clear()

    # Pre-existing referenced investigation must survive EVERY failure intact!
    anchor_png = _png_bytes(777, size=(200, 200))
    anchor_meta = artifacts.store_png_bytes(anchor_png, art_dir)
    anchor_sha = anchor_meta["sha256"]

    def setup_db(tag: str) -> tuple[str, dict[str, dict[str, str]]]:
        db_file = str(tmp_path / f"f07_{tag}.db")
        monkeypatch.setenv("DATABASE_PATH", db_file)
        get_settings.cache_clear()
        pdb.reset_schema_cache()
        exp = _seed_legacy_inline_db(db_file, [f"{tag}_1", f"{tag}_2"], seed_base=7000)
        with pdb._connect() as conn:
            conn.execute(
                "INSERT INTO investigations VALUES (?, '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
                (
                    f"anchor_{tag}",
                    json.dumps(
                        {
                            "id": f"anchor_{tag}",
                            "satellite": {"imagery_artifacts": {"original": {"sha256": anchor_sha, "bytes": anchor_meta["bytes"]}}},
                        }
                    ),
                ),
            )
        return db_file, exp

    def assert_inline_preserved_and_clean(db_file: str, row_ids: list[str]) -> None:
        conn = sqlite3.connect(db_file)
        conn.row_factory = sqlite3.Row
        try:
            for rid in row_ids:
                row = conn.execute("SELECT data_json FROM investigations WHERE id = ?", (rid,)).fetchone()
                doc = json.loads(row["data_json"])
                assert "imagery_artifacts" not in doc["satellite"]
                assert doc["satellite"]["original_image"].startswith("data:image/png;base64,")
        finally:
            conn.close()
        ldir = os.path.join(art_dir, ".leases")
        active = [f for f in os.listdir(ldir) if not f.startswith(".") and f.endswith(".json")] if os.path.isdir(ldir) else []
        assert active == []
        assert artifacts.load_png_bytes(anchor_sha, art_dir) == anchor_png

    # 1. Valid lease before COMMIT -> succeeds cleanly
    db_ok, exp_ok = setup_db("ok")
    summary = compact_artifacts.compact_database_imagery(db_ok, art_dir, backup=False, allow_custom_artifacts_dir=True)
    assert summary["rows_compacted"] == 2
    assert artifacts.audit_artifacts(art_dir, deep=True)["status"] == "OK"

    # 2–5. Intercept right before COMMIT to simulate: expired, deleted, missing-SHA, I/O error
    orig_connect = sqlite3.connect

    for case in ("expired", "removed", "incomplete_shas", "io_error"):
        db_c, exp_c = setup_db(case)
        mutated = {"done": False}
        orig_read = artifacts._read_authoritative_lease_file

        class _PreCommitSabotageProxy:
            def __init__(self, inner):
                self._inner = inner

            @property
            def row_factory(self):
                return self._inner.row_factory

            @row_factory.setter
            def row_factory(self, val):
                self._inner.row_factory = val

            def execute(self, sql, *args, **kwargs):
                if sql.strip().upper().startswith("COMMIT") and not mutated["done"]:
                    mutated["done"] = True
                    raise AssertionError("COMMIT should never execute when pre-commit lease validation fails!")
                return self._inner.execute(sql, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        orig_validate = compact_artifacts.validate_and_refresh_lease_for_commit

        def sabotaged_validate(lid, req_shas, adir=None, **kw):
            ldir = os.path.join(art_dir, ".leases")
            lpath = os.path.join(ldir, f"{lid}.json")
            if case == "expired":
                with open(lpath, "r", encoding="utf-8") as fh:
                    doc = json.load(fh)
                doc["expires_at"] = time.time() - 5.0
                with open(lpath, "w", encoding="utf-8") as fh:
                    json.dump(doc, fh)
            elif case == "removed":
                os.remove(lpath)
            elif case == "incomplete_shas":
                with open(lpath, "r", encoding="utf-8") as fh:
                    doc = json.load(fh)
                doc["shas"] = doc["shas"][:-1]
                with open(lpath, "w", encoding="utf-8") as fh:
                    json.dump(doc, fh)
            elif case == "io_error":
                monkeypatch.setattr(
                    artifacts,
                    "_read_authoritative_lease_file",
                    lambda *a, **k: (_ for _ in ()).throw(OSError("simulated disk read failure")),
                )
            try:
                return orig_validate(lid, req_shas, adir, **kw)
            finally:
                monkeypatch.setattr(artifacts, "_read_authoritative_lease_file", orig_read)

        monkeypatch.setattr(compact_artifacts, "validate_and_refresh_lease_for_commit", sabotaged_validate)
        monkeypatch.setattr(
            compact_artifacts.sqlite3,
            "connect",
            lambda *a, **kw: (
                _PreCommitSabotageProxy(orig_connect(*a, **kw))
                if a and os.path.abspath(str(a[0])) == os.path.abspath(db_c)
                else orig_connect(*a, **kw)
            ),
        )
        try:
            with pytest.raises((artifacts.LeaseValidationError, OSError)):
                compact_artifacts.compact_database_imagery(db_c, art_dir, backup=False, allow_custom_artifacts_dir=True)
        finally:
            monkeypatch.setattr(compact_artifacts, "validate_and_refresh_lease_for_commit", orig_validate)
            monkeypatch.setattr(compact_artifacts.sqlite3, "connect", orig_connect)

        assert_inline_preserved_and_clean(db_c, list(exp_c.keys()))

    # 6. Separate-process prune competes at COMMIT boundary under tight max_mb=1, grace=0 cap -> 0 missing images
    art_commit_dir = str(tmp_path / "f07_commit_art")
    db_commit = str(tmp_path / "f07_commit.db")
    monkeypatch.setenv("ARTIFACTS_DIR", art_commit_dir)
    monkeypatch.setenv("DATABASE_PATH", db_commit)
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    exp_commit = _seed_legacy_inline_db(db_commit, ["cmp_c1", "cmp_c2"], seed_base=7500)
    big_png = _png_bytes(7599, size=(1200, 1200))
    big_meta = artifacts.store_png_bytes(big_png, art_commit_dir)
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations VALUES ('cmp_big', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            (json.dumps({"id": "cmp_big", "satellite": {"imagery_artifacts": {"original": {"sha256": big_meta["sha256"], "bytes": big_meta["bytes"]}}}}),),
        )

    commit_prune_res: list[dict] = []

    class _CommitPruneProxy:
        def __init__(self, inner):
            self._inner = inner

        @property
        def row_factory(self):
            return self._inner.row_factory

        @row_factory.setter
        def row_factory(self, val):
            self._inner.row_factory = val

        def execute(self, sql, *args, **kwargs):
            if sql.strip().upper().startswith("COMMIT") and not commit_prune_res:
                code = (
                    f"import json, os, sys; sys.path.insert(0, {BACKEND_DIR!r})\n"
                    f"os.environ.update(DATABASE_PATH={db_commit!r}, ARTIFACTS_DIR={art_commit_dir!r}, ENV_PROVIDER='synthetic')\n"
                    "from app.persistence import artifacts\n"
                    "print('PRUNE:' + json.dumps(artifacts.prune_artifacts(max_mb=1, max_age_days=1, grace_seconds=0)), flush=True)\n"
                )
                proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)
                assert proc.returncode == 0, proc.stderr + proc.stdout
                ln = [x for x in proc.stdout.splitlines() if x.startswith("PRUNE:")][-1]
                commit_prune_res.append(json.loads(ln[len("PRUNE:"):]))
            return self._inner.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(
        compact_artifacts.sqlite3,
        "connect",
        lambda *a, **kw: (
            _CommitPruneProxy(orig_connect(*a, **kw))
            if a and os.path.abspath(str(a[0])) == os.path.abspath(db_commit)
            else orig_connect(*a, **kw)
        ),
    )
    try:
        res_cmp = compact_artifacts.compact_database_imagery(
            db_commit, art_commit_dir, backup=False, allow_custom_artifacts_dir=True, lease_ttl_seconds=0.35
        )
    finally:
        monkeypatch.setattr(compact_artifacts.sqlite3, "connect", orig_connect)
    assert res_cmp["rows_compacted"] == 2
    assert len(commit_prune_res) == 1 and commit_prune_res[0]["removed"] == 0
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "50")
    get_settings.cache_clear()
    deep_cmp = artifacts.audit_artifacts(art_commit_dir, deep=True)
    assert deep_cmp["status"] == "OK"
    assert deep_cmp["missing_referenced_count"] == 0


# ---------------------------------------------------------------------------
# F08: Caller-owned lease extension failure fails closed without fallback
# ---------------------------------------------------------------------------
def test_cp016b_f08_extension_failure_aborts_compaction_without_fallback_and_rolls_back(monkeypatch, tmp_path):
    art_dir = str(tmp_path / "f08_art")
    db_file = str(tmp_path / "f08.db")
    monkeypatch.setenv("ARTIFACTS_DIR", art_dir)
    monkeypatch.setenv("DATABASE_PATH", db_file)
    get_settings.cache_clear()
    pdb.reset_schema_cache()

    expected = _seed_legacy_inline_db(db_file, ["f08_1", "f08_2"], seed_base=8000)

    orig_acquire = artifacts.acquire_artifact_lease
    orig_extend = artifacts.extend_artifact_lease
    acquire_calls = {"n": 0}
    extend_calls = {"n": 0}

    def counted_acquire(*a, **kw):
        acquire_calls["n"] += 1
        return orig_acquire(*a, **kw)

    def fail_on_row2_extend(*a, **kw):
        extend_calls["n"] += 1
        if extend_calls["n"] == 2:
            return False
        return orig_extend(*a, **kw)

    monkeypatch.setattr(artifacts, "acquire_artifact_lease", counted_acquire)
    monkeypatch.setattr(compact_artifacts, "acquire_artifact_lease", counted_acquire)
    monkeypatch.setattr(artifacts, "extend_artifact_lease", fail_on_row2_extend)

    with pytest.raises(RuntimeError, match="could not be extended"):
        compact_artifacts.compact_database_imagery(db_file, art_dir, backup=False, allow_custom_artifacts_dir=True)

    assert acquire_calls["n"] == 1, "Must NEVER silently acquire a fallback lease when caller-owned extension fails!"
    ldir = os.path.join(art_dir, ".leases")
    active = [f for f in os.listdir(ldir) if not f.startswith(".") and f.endswith(".json")] if os.path.isdir(ldir) else []
    assert active == []

    # Transaction rolled back: row 1 (even though decoupled pre-commit) and row 2 both remain inline
    for rid in expected:
        doc = pdb.load_investigation(rid)
        assert doc is not None
        assert "imagery_artifacts" not in doc["satellite"]
        assert doc["satellite"]["original_image"].startswith("data:image/png;base64,")

    # Also test decouple_investigation_imagery directly keeps caller's active lease intact when extend fails
    monkeypatch.setattr(artifacts, "extend_artifact_lease", orig_extend)
    sha_keep = _sha_seed(888)
    lid = artifacts.acquire_artifact_lease([sha_keep], art_dir, ttl_seconds=20.0)
    assert lid is not None
    try:
        monkeypatch.setattr(artifacts, "extend_artifact_lease", lambda *a, **kw: False)
        sample_raw = _png_bytes(889, size=(32, 32))
        payload = {"id": "direct_f08", "satellite": {"original_image": _png_data_uri(sample_raw)}}
        with pytest.raises(RuntimeError, match="could not be extended"):
            artifacts.decouple_investigation_imagery(payload, "direct_f08", art_dir, hold_lease=True, lease_id=lid)
        # Existing lease protection MUST still be intact!
        assert os.path.isfile(os.path.join(ldir, f"{lid}.json"))
        with artifacts._LEASE_LOCK:
            assert lid in artifacts._INFLIGHT_LEASES
    finally:
        monkeypatch.setattr(artifacts, "extend_artifact_lease", orig_extend)
        artifacts.release_artifact_lease(lid, art_dir)
