"""
CP-01.6G — Cross-Process Persistence & Post-COMMIT Hardening Tests:
  1. Genuine multi-process CAS stale-update rejection (`409 Conflict`, 0 rows touched, `_STORE` unchanged)
  2. Cross-process DB-backed write-sequence visibility & zero-grace pruning preservation
  3. Non-vacuous Test E (`sig_before` captured after `os.stat` freeze) + `_WRITE_SEQ_DEGRADED` recovery
  4. Independent fault-injection tests for EVERY post-COMMIT bookkeeping helper
  5. Concurrent ContextVar `_LAST_SAVE_RESULT` isolation across threads
  6. Bounded `_INV_UPDATE_LOCKS` / `_INV_VERSIONS` registries with no eviction-vs-lock race
  7. Small correctness fixes (500 invalid server candidate, consistent 503 mandatory unavailable, 404 not_found)
"""
from __future__ import annotations

import base64
import io
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from PIL import Image

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.config import get_settings
from app.investigation import orchestrator
from app.main import app
from app.persistence import artifacts, db as pdb


def _png_bytes(seed: int, size: tuple[int, int] = (48, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (seed % 251, (seed * 7) % 251, (seed * 13) % 251)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _isolated_cp016g_env(monkeypatch, tmp_path):
    art_dir = str(tmp_path / "artifacts")
    db_file = str(tmp_path / "cp016g.db")
    monkeypatch.setenv("ARTIFACTS_DIR", art_dir)
    monkeypatch.setenv("DATABASE_PATH", db_file)
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_MANDATORY", "false")
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("ARTIFACT_DECOUPLING_ENABLED", "true")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    monkeypatch.setenv("ENV_PROVIDER", "synthetic")
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.reset_persistence_cleanup_metrics()
    pdb.init_db()
    orchestrator._STORE.clear()
    artifacts.reset_lock_metrics()
    artifacts.invalidate_artifact_health_cache()
    yield art_dir, db_file
    orchestrator._STORE.clear()
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.reset_persistence_cleanup_metrics()
    artifacts.invalidate_artifact_health_cache()


# ---------------------------------------------------------------------------
# 1. Genuine two-process CAS stale-overwrite prevention (SQLite + API handlers)
# ---------------------------------------------------------------------------
def test_cp016g_cross_process_cas_stale_overwrite_rejected(tmp_path):
    db_file = get_settings().database_path
    art_dir = get_settings().artifacts_dir

    # Seed investigation into shared isolated SQLite database
    client = TestClient(app)
    r_init = client.post("/api/spill/detect", params={"mode": "demo"})
    assert r_init.status_code == 200
    inv_id = r_init.json()["id"]
    initial_version = pdb.get_investigation_db_version(inv_id)
    assert initial_version == 1

    sync_dir = tmp_path / "ipc_sync"
    sync_dir.mkdir()
    checked_out_p1 = sync_dir / "p1_checked_out"
    checked_out_p2 = sync_dir / "p2_checked_out"
    p1_committed = sync_dir / "p1_committed"
    res1_file = sync_dir / "p1_res.json"
    res2_file = sync_dir / "p2_res.json"

    worker_script = "\n".join(
        [
            "import json, os, pathlib, sys, time",
            f"sys.path.insert(0, {BACKEND_DIR!r})",
            "from fastapi.testclient import TestClient",
            "from app.main import app",
            "from app.ais import pipeline as ais_pipeline",
            "from app.investigation import orchestrator",
            "from app.persistence import db as pdb",
            "role = sys.argv[1]",
            "radius = float(sys.argv[2])",
            f"inv_id = {inv_id!r}",
            f"c1 = pathlib.Path({str(checked_out_p1)!r})",
            f"c2 = pathlib.Path({str(checked_out_p2)!r})",
            f"p1_done = pathlib.Path({str(p1_committed)!r})",
            "out_path = pathlib.Path(sys.argv[3])",
            "orig_reconstruct = ais_pipeline.reconstruct_trajectories",
            "def synced_reconstruct(*a, **kw):",
            "    if role == 'p1':",
            "        c1.write_text('ready')",
            "        deadline = time.time() + 15.0",
            "        while not c2.exists():",
            "            assert time.time() < deadline",
            "            time.sleep(0.02)",
            "    else:",
            "        c2.write_text('ready')",
            "        deadline = time.time() + 15.0",
            "        while not p1_done.exists():",
            "            assert time.time() < deadline",
            "            time.sleep(0.02)",
            "    return orig_reconstruct(*a, **kw)",
            "ais_pipeline.reconstruct_trajectories = synced_reconstruct",
            "client = TestClient(app)",
            "# Snapshot pre-update `_STORE` in p2 cleanly if populated",
            "pre_loaded = orchestrator.get_investigation(inv_id)",
            "pre_ver = getattr(pre_loaded, '_version', None)",
            "pre_radius = pre_loaded.ais_summary['search_radius_km']",
            "resp = client.post('/api/ais/analyze', params={'investigation_id': inv_id, 'search_radius_km': radius, 'time_window_hours': 20.0})",
            "if role == 'p1':",
            "    p1_done.write_text('done')",
            "post_store = orchestrator._STORE.get(inv_id)",
            "out_path.write_text(json.dumps({",
            "    'status_code': resp.status_code,",
            "    'body': resp.json(),",
            "    'pre_ver': pre_ver,",
            "    'pre_radius': pre_radius,",
            "    'post_store_radius': post_store.ais_summary['search_radius_km'] if post_store else None,",
            "    'post_store_ver': getattr(post_store, '_version', None) if post_store else None,",
            "}))",
        ]
    )

    env = os.environ.copy()
    env["DATABASE_PATH"] = db_file
    env["ARTIFACTS_DIR"] = art_dir
    env["DATABASE_ENABLED"] = "true"
    env["ENV_PROVIDER"] = "synthetic"

    p1 = subprocess.Popen([sys.executable, "-c", worker_script, "p1", "140.0", str(res1_file)], env=env)
    p2 = subprocess.Popen([sys.executable, "-c", worker_script, "p2", "25.0", str(res2_file)], env=env)
    rc1 = p1.wait(timeout=30)
    rc2 = p2.wait(timeout=30)
    assert rc1 == 0 and rc2 == 0

    r1 = json.loads(res1_file.read_text())
    r2 = json.loads(res2_file.read_text())

    # Both processes started from identical persisted version=1!
    assert r1["pre_ver"] == 1 and r2["pre_ver"] == 1
    assert r1["pre_radius"] == 50.0 and r2["pre_radius"] == 50.0

    # Process 1 committed cleanly (1 -> 2); Process 2 MUST receive 409 Conflict without mutating `_STORE` or DB!
    assert r1["status_code"] == 200 and r1["body"]["persisted"] is True
    assert r2["status_code"] == 409 and r2["body"]["persisted"] is False
    assert r2["body"].get("conflict") is True
    assert r2["body"].get("state_updated") is False
    assert r2["post_store_radius"] == 50.0, "Stale process must NOT overwrite its `_STORE`"
    assert r2["post_store_ver"] == 1

    # DB holds ONLY Process 1's state at version 2!
    assert pdb.get_investigation_db_version(inv_id) == 2
    loaded = pdb.load_investigation(inv_id)
    assert loaded["ais_summary"]["search_radius_km"] == 140.0
    assert loaded["_version"] == 2

    # Coherent read in parent process detects newer DB version 2 automatically
    parent_refreshed = orchestrator.get_investigation(inv_id)
    assert parent_refreshed.ais_summary["search_radius_km"] == 140.0
    assert parent_refreshed._version == 2


def test_cp016g_sql_level_cas_rejects_stale_expected_version_even_without_precheck():
    client = TestClient(app)
    inv_id = client.post("/api/spill/detect", params={"mode": "demo"}).json()["id"]
    base_inv = orchestrator.get_investigation(inv_id)
    assert pdb.get_investigation_db_version(inv_id) == 1

    # Concurrent winner saves directly at expected_version=1 -> moves DB version 1 -> 2
    cand_win = orchestrator.clone_investigation(base_inv)
    cand_win.ais_summary["search_radius_km"] = 130.0
    assert pdb.save_investigation(cand_win, expected_version=1) is True
    assert pdb.get_investigation_db_version(inv_id) == 2

    # Stale direct `save_investigation` call with expected_version=1 MUST affect 0 rows & fail CAS!
    cand_stale = orchestrator.clone_investigation(base_inv)
    cand_stale.ais_summary["search_radius_km"] = 22.0
    assert pdb.save_investigation(cand_stale, expected_version=1) is False
    res = pdb.get_last_save_result()
    assert res["status"] == "CONFLICT"
    assert res["reason"] == "concurrent_modification"
    assert res["expected_version"] == 1
    assert res["actual_version"] == 2
    assert pdb.load_investigation(inv_id)["ais_summary"]["search_radius_km"] == 130.0


# ---------------------------------------------------------------------------
# 2. Cross-process write-sequence & zero-grace pruning preservation + non-vacuous Test E
# ---------------------------------------------------------------------------
def test_cp016g_cross_process_write_seq_protects_zero_grace_pruning(monkeypatch, tmp_path):
    art_dir = get_settings().artifacts_dir
    db_file = get_settings().database_path

    # Seed >1.2 MB referenced anchor so max_mb=1 aggressively attempts to prune unreferenced blobs
    from PIL import Image as _Img
    import numpy as _np
    rng = _np.random.default_rng(77)
    arr = rng.integers(0, 255, size=(760, 760, 3), dtype=_np.uint8)
    buf = io.BytesIO()
    _Img.fromarray(arr, "RGB").save(buf, format="PNG")
    big_png = buf.getvalue()
    big_sha = artifacts.store_png_bytes(big_png, art_dir)["sha256"]

    class _AnchorInv:
        id = "cp016g_anc"
        owner = "anonymous"

        def to_dict(self):
            return {
                "id": self.id,
                "created_at": "2026-01-01",
                "mode": "demo",
                "candidates": [],
                "satellite": {
                    "detector_provenance": "CLASSICAL",
                    "imagery_artifacts": {"original": {"sha256": big_sha, "bytes": len(big_png), "url": "/x"}},
                },
            }

    assert pdb.save_investigation(_AnchorInv()) is True

    # Aged target blob B currently orphaned on disk
    victim_png = _png_bytes(4242, size=(240, 240))
    victim_sha = artifacts.store_png_bytes(victim_png, art_dir)["sha256"]
    old_ts = time.time() - 600
    os.utime(artifacts._blob_path(victim_sha, art_dir), (old_ts, old_ts))

    # Freeze DB/WAL os.stat in pruner process so timestamps/sizes CANNOT detect another process's commit!
    orig_stat = os.stat
    frozen_stat = os.stat_result((0o100644, 1, 1, 1, 0, 0, 4096, 1700000000, 1700000000, 1700000000))
    child_code = "\n".join(
        [
            "import json, os, sys",
            f"sys.path.insert(0, {BACKEND_DIR!r})",
            f"os.environ.update(ARTIFACTS_DIR={art_dir!r}, DATABASE_PATH={db_file!r}, DATABASE_ENABLED='true', ARTIFACT_DECOUPLING_ENABLED='true', ENV_PROVIDER='synthetic')",
            "from app.persistence import artifacts, db as pdb",
            # Simulate utime failing in child so victim blob stays aged even after lease/save!
            "artifacts.os.utime = lambda *a, **k: None",
            "class _ChildInv:",
            "    id = 'cp016g_child_committed'",
            "    owner = 'anonymous'",
            "    def to_dict(self):",
            "        return {",
            "            'id': self.id, 'created_at': '2026-12-11', 'mode': 'demo', 'candidates': [],",
            f"            'satellite': {{'detector_provenance': 'CLASSICAL', 'imagery_artifacts': {{'original': {{'sha256': {victim_sha!r}, 'bytes': {len(victim_png)}, 'url': '/y'}}}}}},",
            "        }",
            "assert pdb.save_investigation(_ChildInv()) is True",
        ]
    )

    orig_acq_lock = artifacts._acquire_artifact_lock
    child_ran = {"done": False}

    @contextmanager
    def _inject_child_commit_before_phase2(root):
        if not child_ran["done"]:
            child_ran["done"] = True
            subprocess.run([sys.executable, "-c", child_code], check=True, timeout=20)
        with orig_acq_lock(root):
            yield

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            artifacts.os,
            "stat",
            lambda p, *a, **k: frozen_stat if str(p).endswith(("cp016g.db", "cp016g.db-wal")) else orig_stat(p, *a, **k),
        )
        mp.setattr(artifacts, "_acquire_artifact_lock", _inject_child_commit_before_phase2)
        prune_res = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)

    assert child_ran["done"] is True
    assert prune_res["removed"] == 0, prune_res
    assert artifacts.load_png_bytes(victim_sha, art_dir) == victim_png

    deep = artifacts.audit_artifacts(art_dir, deep=True)
    assert deep["status"] == "OK" and deep["missing_referenced_count"] == 0


def test_cp016g_write_seq_read_failure_fails_safe_and_degraded_recovers(monkeypatch):
    png = _png_bytes(505)
    uri = "data:image/png;base64," + base64.b64encode(png).decode("ascii")

    class _Inv:
        def __init__(self, iid):
            self.id = iid
            self.owner = "anonymous"

        def to_dict(self):
            return {
                "id": self.id,
                "created_at": "2026-12-11",
                "mode": "demo",
                "candidates": [],
                "satellite": {"original_image": uri, "detector_provenance": "CLASSICAL"},
            }

    # Unreadable DB write-seq (failure injected below get_persisted_db_write_seq) MUST
    # return (None, False) and produce differing fail-safe signatures across calls.
    orig_connect = pdb._connect
    with pytest.MonkeyPatch.context() as mp:
        @contextmanager
        def _broken_meta_read_connect():
            with orig_connect() as conn:
                class _FailingMetaConn:
                    def __getattr__(self, name):
                        return getattr(conn, name)

                    def execute(self, sql, params=()):
                        if "persistence_meta" in sql and sql.lstrip().upper().startswith("SELECT"):
                            raise sqlite3.OperationalError("simulated persistence_meta read failure")
                        return conn.execute(sql, params)

                yield _FailingMetaConn()

        mp.setattr(pdb, "_connect", _broken_meta_read_connect)
        assert pdb.get_persisted_db_write_seq() == (None, False)
        s1 = artifacts._db_change_signature()
        s2 = artifacts._db_change_signature()
        assert s1 != s2

    # Degraded `_bump_db_write_seq` sets transient degraded flag -> subsequent healthy bump recovers!
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pdb, "_bump_db_write_seq", lambda: (_ for _ in ()).throw(RuntimeError("seq err")))
        assert pdb.save_investigation(_Inv("deg_1")) is True
        m1 = pdb.get_persistence_cleanup_metrics()
        assert m1["write_seq_degraded"] is True
        assert m1["write_seq_bump_failures"] == 1

    assert pdb.save_investigation(_Inv("deg_2")) is True
    m2 = pdb.get_persistence_cleanup_metrics()
    assert m2["write_seq_degraded"] is False, "Subsequent healthy bump clears transient degraded state"
    assert m2["write_seq_bump_failures"] == 1, "Cumulative audit failure count stays preserved"


# ---------------------------------------------------------------------------
# 3. Independent fault-injection tests for EVERY post-COMMIT bookkeeping helper
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "helper_case",
    [
        "bump_db_write_seq",
        "record_write_seq_degradation",
        "record_cleanup_metric",
        "invalidate_artifact_health_cache",
        "release_artifact_lease",
        "prune_artifacts",
        "log_warning",
        "conn_close",
        "get_last_save_result_in_orchestrator",
    ],
)
def test_cp016g_every_post_commit_helper_failure_keeps_commit_and_store_intact(monkeypatch, helper_case):
    client = TestClient(app)
    inv_id = client.post("/api/spill/detect", params={"mode": "demo"}).json()["id"]
    assert pdb.get_investigation_db_version(inv_id) == 1

    before_ver = pdb.get_investigation_db_version(inv_id)
    warn_calls = {"n": 0}
    with pytest.MonkeyPatch.context() as mp:
        # Give inline imagery or decoupled state; make helper fail AFTER commit!
        if helper_case == "bump_db_write_seq":
            mp.setattr(pdb, "_bump_db_write_seq", lambda: (_ for _ in ()).throw(RuntimeError("seq boom")))
        elif helper_case == "record_write_seq_degradation":
            mp.setattr(pdb, "_bump_db_write_seq", lambda: (_ for _ in ()).throw(RuntimeError("seq boom")))
            mp.setattr(pdb, "_record_write_seq_degradation", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("deg recorder boom")))
        elif helper_case == "record_cleanup_metric":
            mp.setattr(pdb, "_bump_db_write_seq", lambda: (_ for _ in ()).throw(RuntimeError("seq boom")))
            mp.setattr(pdb, "_record_cleanup_metric", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("metric boom")))
        elif helper_case == "invalidate_artifact_health_cache":
            mp.setattr(artifacts, "invalidate_artifact_health_cache", lambda: (_ for _ in ()).throw(RuntimeError("cache boom")))
        elif helper_case == "release_artifact_lease":
            mp.setattr(artifacts, "release_artifact_lease", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("lease release boom")))
        elif helper_case == "prune_artifacts":
            # Seed inline image change on candidate so `decoupled_changed` runs post-commit prune!
            png = _png_bytes(808)
            uri = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
            cur_inv = orchestrator._STORE[inv_id]
            cur_inv.satellite["original_image"] = uri
            cur_inv.satellite.pop("imagery_artifacts", None)
            assert pdb.save_investigation(cur_inv) is True
            before_ver = pdb.get_investigation_db_version(inv_id)
            mp.setattr(artifacts, "prune_artifacts", lambda *a, **kw: (_ for _ in ()).throw(OSError("prune boom")))
        elif helper_case == "log_warning":
            # Force a genuine post-COMMIT warning emission and make _log.warning itself fail.
            mp.setattr(pdb, "_bump_db_write_seq", lambda: (_ for _ in ()).throw(RuntimeError("seq boom")))

            def _boom_warn(*a, **kw):
                warn_calls["n"] += 1
                raise RuntimeError("log boom")

            mp.setattr(pdb._log, "warning", _boom_warn)
        elif helper_case == "conn_close":
            orig_sqlite_connect = sqlite3.connect

            class _CloseBoomAfterCommitConn:
                def __init__(self, inner):
                    object.__setattr__(self, "_inner", inner)

                def __getattr__(self, name):
                    return getattr(self._inner, name)

                def __setattr__(self, name, value):
                    setattr(self._inner, name, value)

                def close(self):
                    self._inner.close()
                    raise OSError("close boom post commit")

            mp.setattr(pdb.sqlite3, "connect", lambda *a, **kw: _CloseBoomAfterCommitConn(orig_sqlite_connect(*a, **kw)))
        elif helper_case == "get_last_save_result_in_orchestrator":
            # Raise strictly when commit_investigation_update calls get_last_save_result AFTER save_investigation
            orig_get_last = pdb.get_last_save_result
            calls = {"n": 0}

            def _boom_on_second_read():
                calls["n"] += 1
                if calls["n"] >= 1:
                    raise RuntimeError("metadata read boom post commit")
                return orig_get_last()

            mp.setattr(pdb, "get_last_save_result", _boom_on_second_read)

        r = client.post("/api/ais/analyze", params={"investigation_id": inv_id, "search_radius_km": 133.0, "time_window_hours": 19.0})

    if helper_case == "log_warning":
        assert warn_calls["n"] >= 1
    assert r.status_code == 200, f"{helper_case} failed API response: {r.status_code} {r.text}"
    assert r.json()["persisted"] is True
    assert orchestrator._STORE[inv_id].ais_summary["search_radius_km"] == 133.0
    assert orchestrator._STORE[inv_id]._version == before_ver + 1
    assert pdb.get_investigation_db_version(inv_id) == before_ver + 1
    assert pdb.load_investigation(inv_id)["ais_summary"]["search_radius_km"] == 133.0
    assert artifacts._OWNER_LOCK_HANDLES == {}


# ---------------------------------------------------------------------------
# 4. Concurrent ContextVar `_LAST_SAVE_RESULT` isolation
# ---------------------------------------------------------------------------
def test_cp016g_concurrent_contextvar_last_save_result_isolation(monkeypatch):
    barrier = threading.Barrier(2, timeout=10.0)
    orig_connect = pdb._connect

    @contextmanager
    def _synced_connect():
        with orig_connect() as conn:
            yield conn
        # Synchronize AFTER commit & before reading `get_last_save_result()`
        barrier.wait()

    monkeypatch.setattr(pdb, "_connect", _synced_connect)

    seen: dict[str, dict | None] = {}
    errors: list[BaseException] = []

    def _worker(iid: str, seed: int):
        try:
            class _WInv:
                id = iid
                owner = "anonymous"

                def to_dict(self):
                    return {
                        "id": self.id,
                        "created_at": "2026-12-11",
                        "mode": "demo",
                        "candidates": [],
                        "satellite": {"detector_provenance": f"CLASSICAL_{seed}"},
                    }

            assert pdb.save_investigation(_WInv()) is True
            seen[iid] = pdb.get_last_save_result()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=_worker, args=("ctx_inv_alpha", 1))
    t2 = threading.Thread(target=_worker, args=("ctx_inv_beta", 2))
    t1.start()
    t2.start()
    t1.join(timeout=15.0)
    t2.join(timeout=15.0)
    assert errors == []
    assert seen["ctx_inv_alpha"]["investigation_id"] == "ctx_inv_alpha"
    assert seen["ctx_inv_beta"]["investigation_id"] == "ctx_inv_beta"


# ---------------------------------------------------------------------------
# 5. Bounded lock & version registries + eviction-vs-lock race safety
# ---------------------------------------------------------------------------
def test_cp016g_bounded_registries_and_eviction_lock_race():
    # Create/insert >2.5x `_STORE.max_entries` investigations and verify registries stay bounded!
    total_to_insert = orchestrator._STORE.max_entries * 2 + 40
    for i in range(total_to_insert):
        iid = f"bound_inv_{i}"
        inv = orchestrator.Investigation(
            id=iid,
            created_at="2026-12-11",
            mode="demo",
            data_sources={},
            satellite={},
            environment={},
            drift={"probable_origin": None},
            ais_summary={},
            candidates=[],
        )
        with orchestrator._acquire_investigation_update_lock(iid):
            orchestrator._STORE[iid] = inv
            with orchestrator._INV_UPDATE_LOCKS_GUARD:
                orchestrator._INV_VERSIONS[iid] = 1

    stats = orchestrator.get_registry_stats()
    assert stats["store_count"] <= orchestrator._STORE.max_entries
    assert stats["update_lock_count"] == 0
    assert stats["version_registry_count"] <= orchestrator._STORE.max_entries

    # Concurrency test: Thread 1 holds target lock while Thread 2 waits; Thread 3 evicts target from `_STORE`
    target_id = "evict_race_target"
    orchestrator._STORE[target_id] = orchestrator.Investigation(
        id=target_id, created_at="2026-12-11", mode="demo",
        data_sources={}, satellite={}, environment={}, drift={}, ais_summary={}, candidates=[],
    )
    t1_entered = threading.Event()
    t1_release = threading.Event()
    t2_waiting = threading.Event()
    timeline: list[str] = []

    def _holder():
        with orchestrator._acquire_investigation_update_lock(target_id):
            timeline.append("t1_enter")
            t1_entered.set()
            assert t1_release.wait(timeout=10.0)
            timeline.append("t1_exit")

    def _waiter():
        assert t1_entered.wait(timeout=10.0)
        t2_waiting.set()
        with orchestrator._acquire_investigation_update_lock(target_id):
            timeline.append("t2_enter")
            timeline.append("t2_exit")

    def _evictor():
        assert t2_waiting.wait(timeout=10.0)
        time.sleep(0.05)  # allow _waiter to enter slot.refs += 1 and block on slot.lock
        for j in range(orchestrator._STORE.max_entries + 20):
            orchestrator._STORE[f"evictor_filler_{j}"] = orchestrator.Investigation(
                id=f"evictor_filler_{j}", created_at="2026-12-11", mode="demo",
                data_sources={}, satellite={}, environment={}, drift={}, ais_summary={}, candidates=[],
            )
        assert target_id not in orchestrator._STORE
        timeline.append("evicted_while_locked")
        t1_release.set()

    th1 = threading.Thread(target=_holder)
    th2 = threading.Thread(target=_waiter)
    th3 = threading.Thread(target=_evictor)
    th1.start()
    th2.start()
    th3.start()
    th1.join(timeout=15.0)
    th2.join(timeout=15.0)
    th3.join(timeout=15.0)

    # Mutual exclusion MUST be preserved even across eviction!
    assert timeline.index("t1_enter") < timeline.index("evicted_while_locked") < timeline.index("t1_exit") < timeline.index("t2_enter")
    assert orchestrator.get_registry_stats()["update_lock_count"] == 0


# ---------------------------------------------------------------------------
# 6. Small correctness fixes (`500` server candidate, `503` mandatory unavailable, `404` not_found)
# ---------------------------------------------------------------------------
def test_cp016g_small_correctness_fixes(monkeypatch):
    client = TestClient(app)
    inv_id = client.post("/api/spill/detect", params={"mode": "demo"}).json()["id"]

    # 1. Invalid server-generated candidate -> HTTP 500 (not 400!), `_STORE` untouched
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            orchestrator,
            "validate_investigation_candidate",
            lambda _c: (_ for _ in ()).throw(ValueError("corrupt server candidate")),
        )
        r_bad_cand = client.post("/api/ais/analyze", params={"investigation_id": inv_id, "search_radius_km": 95.0})
        assert r_bad_cand.status_code == 500
        assert orchestrator._STORE[inv_id].ais_summary["search_radius_km"] == 50.0

    # 2. Consistent 503 when DATABASE_MANDATORY=true and DB is UNAVAILABLE (connection error)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("DATABASE_MANDATORY", "true")
        get_settings.cache_clear()

        @contextmanager
        def _unavail():
            raise sqlite3.OperationalError("unable to open database file")
            yield  # pragma: no cover

        mp.setattr(pdb, "_connect", _unavail)
        r_unavail = client.post("/api/ais/analyze", params={"investigation_id": inv_id, "search_radius_km": 88.0})
        assert r_unavail.status_code == 503
        assert r_unavail.json()["persisted"] is False
        assert r_unavail.json()["persistence_status"] == "UNAVAILABLE"
        assert "Mandatory persistence failed" in r_unavail.json()["detail"]

        r_unavail_attr = client.post(
            f"/api/attribution/analyze?investigation_id={inv_id}",
            json={"spatial_proximity": 50},
        )
        assert r_unavail_attr.status_code == 503
        assert "Mandatory persistence failed" in r_unavail_attr.json()["detail"]

    # 3. `not_found` returns accurate 404 message
    from app.main import _build_update_failure_response
    nf_resp = _build_update_failure_response(
        None,
        {"status_code": 404, "not_found": True, "persistence_status": "NOT_FOUND", "reason": "investigation_not_found"},
        "AIS re-analysis",
    )
    assert nf_resp.status_code == 404
    assert "not found" in json.loads(nf_resp.body.decode())["detail"].lower()
