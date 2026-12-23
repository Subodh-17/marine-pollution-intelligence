"""
CP-01.6H — Investigation Creation Collision, SQL-Level CAS Proof, Stale Refresh,
Registry Eviction Lifecycle, Mutant Gaps & Remaining 6G Findings.

All tests run strictly against isolated `tmp_path` SQLite files and artifact directories.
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
import uuid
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
from app.persistence import artifacts, compact_artifacts, db as pdb


def _png_bytes(seed: int, size: tuple[int, int] = (48, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (seed % 251, (seed * 7) % 251, (seed * 13) % 251)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _isolated_cp016h_env(monkeypatch, tmp_path):
    art_dir = str(tmp_path / "artifacts")
    db_file = str(tmp_path / "cp016h.db")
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
# A. Full UUID4 creation, forced cross-owner collisions & multi-process create
# ---------------------------------------------------------------------------
def test_cp016h_full_uuid_forced_collision_different_owners(monkeypatch):
    alice_inv = orchestrator.run_investigation(mode="demo", owner="alice", search_radius_km=55.0)
    parsed_a = uuid.UUID(alice_inv.id)
    assert parsed_a.version == 4
    assert len(alice_inv.id) == 36
    assert alice_inv.persisted is True

    alice_db_before = pdb.load_investigation(alice_inv.id)
    assert alice_db_before["_owner"] == "alice"
    assert alice_db_before["_version"] == 1
    seq_before, ok_before = pdb.get_persisted_db_write_seq()
    assert ok_before is True and seq_before == 1

    # Force Bob's creation to collide with Alice's UUID both in-memory check and SQL insert-only!
    orig_uuid4 = orchestrator.uuid.uuid4
    fresh_bob_uuid = uuid.uuid4()
    seq_ids = iter([parsed_a, parsed_a, fresh_bob_uuid])

    def _colliding_uuid4():
        if sys._getframe(1).f_code.co_name == "run_investigation":
            return next(seq_ids, orig_uuid4())
        return orig_uuid4()

    monkeypatch.setattr(orchestrator.uuid, "uuid4", _colliding_uuid4)

    # Clear Alice from `_STORE` too so collision MUST hit SQL-level insert-only CAS in db.py!
    with orchestrator._STORE._lock:
        orchestrator._STORE.pop(alice_inv.id, None)

    bob_inv = orchestrator.run_investigation(mode="demo", owner="bob", search_radius_km=95.0)
    assert bob_inv.id == str(fresh_bob_uuid)
    assert bob_inv.id != alice_inv.id
    assert bob_inv.owner == "bob"
    assert bob_inv.persisted is True

    # Alice's DB row MUST remain untouched (owner, created_at, payload, version=1)!
    alice_db_after = pdb.load_investigation(alice_inv.id)
    assert alice_db_after["_owner"] == "alice"
    assert alice_db_after["created_at"] == alice_db_before["created_at"]
    assert alice_db_after["ais_summary"]["search_radius_km"] == 55.0
    assert alice_db_after["_version"] == 1

    # Bob got fresh row at version=1 and persisted write_seq incremented atomically
    bob_db = pdb.load_investigation(bob_inv.id)
    assert bob_db["_owner"] == "bob"
    assert bob_db["_version"] == 1
    assert bob_db["ais_summary"]["search_radius_km"] == 95.0
    seq_after, ok_after = pdb.get_persisted_db_write_seq()
    assert ok_after is True and seq_after == seq_before + 1

    # Exhausted collision retries raise PersistenceError without clobbering Alice's DB row
    monkeypatch.setattr(
        orchestrator.uuid,
        "uuid4",
        lambda: parsed_a if sys._getframe(1).f_code.co_name == "run_investigation" else orig_uuid4(),
    )
    with pytest.raises(pdb.PersistenceError, match="collided repeatedly"):
        orchestrator.run_investigation(mode="demo", owner="mallory", search_radius_km=12.0)
    alice_db_final = pdb.load_investigation(alice_inv.id)
    assert alice_db_final["_owner"] == "alice"
    assert alice_db_final["ais_summary"]["search_radius_km"] == 55.0


def test_cp016h_legacy_short_id_update_still_preserved():
    # Legacy investigation ID created prior to full-UUID switch remains loadable & updatable
    class _LegacyInv:
        id = "legacy8a"
        owner = "alice"

        def to_dict(self):
            return {
                "id": "legacy8a",
                "created_at": "2026-01-01T00:00:00",
                "mode": "demo",
                "data_sources": {},
                "satellite": {"detector_provenance": "CLASSICAL_DARK_SPOT"},
                "environment": None,
                "drift": {"observed": {"lat": 19.05, "lon": 71.2}},
                "ais_summary": {"search_radius_km": 40.0, "time_window_hours": 12.0},
                "candidates": [],
                "progress_log": [],
                "config_used": {},
                "processing_time_ms": 1.0,
            }

    assert pdb.save_investigation(_LegacyInv()) is True
    loaded = orchestrator.get_investigation("legacy8a")
    assert loaded is not None and loaded.id == "legacy8a"
    snap, tok = orchestrator.checkout_investigation_for_update(loaded)
    snap.ais_summary["search_radius_km"] = 75.0
    res = orchestrator.commit_investigation_update("legacy8a", tok, snap)
    assert res["ok"] is True
    assert pdb.load_investigation("legacy8a")["ais_summary"]["search_radius_km"] == 75.0


def test_cp016h_cross_process_concurrent_creation_no_overwrite(tmp_path):
    db_file = get_settings().database_path
    art_dir = get_settings().artifacts_dir

    # Seed pre-existing collision target owned by "seed_owner"
    seed_uuid = uuid.uuid4()
    seed_inv = orchestrator.Investigation(
        id=str(seed_uuid),
        created_at="2026-01-01T00:00:00",
        mode="demo",
        data_sources={},
        satellite={"detector_provenance": "CLASSICAL_DARK_SPOT"},
        environment=None,
        drift={"observed": {"lat": 19.05, "lon": 71.2}},
        ais_summary={"search_radius_km": 33.0},
        candidates=[],
        owner="seed_owner",
    )
    with pdb.expected_save_version(0, insert_only=True):
        assert pdb.save_investigation(seed_inv) is True

    sync_dir = tmp_path / "create_sync"
    sync_dir.mkdir()
    r1_file = sync_dir / "c1.json"
    r2_file = sync_dir / "c2.json"

    # Both independent processes attempt the exact same colliding initial UUID first,
    # then a distinct fresh UUID, proving DB insert-only CAS preserves seed_owner and both commit cleanly.
    worker_script = "\n".join(
        [
            "import json, pathlib, sys, uuid",
            f"sys.path.insert(0, {BACKEND_DIR!r})",
            "from app.investigation import orchestrator",
            "from app.persistence import db as pdb",
            "owner = sys.argv[1]",
            "out_path = pathlib.Path(sys.argv[2])",
            f"shared_colliding = uuid.UUID({str(seed_uuid)!r})",
            "real_uuid4 = orchestrator.uuid.uuid4",
            "calls = {'n': 0}",
            "def first_collides():",
            "    calls['n'] += 1",
            "    if calls['n'] <= 2:",
            "        return shared_colliding",
            "    return real_uuid4()",
            "orchestrator.uuid.uuid4 = first_collides",
            "inv = orchestrator.run_investigation(mode='demo', owner=owner, search_radius_km=60.0)",
            "out_path.write_text(json.dumps({'id': inv.id, 'owner': inv.owner, 'persisted': inv.persisted}))",
        ]
    )
    env = os.environ.copy()
    env["DATABASE_PATH"] = db_file
    env["ARTIFACTS_DIR"] = art_dir
    env["DATABASE_ENABLED"] = "true"
    env["ENV_PROVIDER"] = "synthetic"

    p1 = subprocess.Popen([sys.executable, "-c", worker_script, "worker_one", str(r1_file)], env=env)
    p2 = subprocess.Popen([sys.executable, "-c", worker_script, "worker_two", str(r2_file)], env=env)
    assert p1.wait(timeout=30) == 0
    assert p2.wait(timeout=30) == 0

    d1 = json.loads(r1_file.read_text())
    d2 = json.loads(r2_file.read_text())
    assert d1["persisted"] is True and d2["persisted"] is True
    assert len({str(seed_uuid), d1["id"], d2["id"]}) == 3

    seed_after = pdb.load_investigation(str(seed_uuid))
    assert seed_after["_owner"] == "seed_owner"
    assert seed_after["ais_summary"]["search_radius_km"] == 33.0
    assert pdb.load_investigation(d1["id"])["_owner"] == "worker_one"
    assert pdb.load_investigation(d2["id"])["_owner"] == "worker_two"


# ---------------------------------------------------------------------------
# B. Deterministic two-process SQL-level CAS proof & Legacy version-0 CAS
# ---------------------------------------------------------------------------
def test_cp016h_two_process_sql_level_cas_barrier_and_409(tmp_path):
    db_file = get_settings().database_path
    art_dir = get_settings().artifacts_dir

    client = TestClient(app)
    inv_id = client.post("/api/spill/detect", params={"mode": "demo"}).json()["id"]
    assert pdb.get_investigation_db_version(inv_id) == 1

    sync_dir = tmp_path / "sql_cas_sync"
    sync_dir.mkdir()
    precheck_p1 = sync_dir / "p1_precheck_done"
    precheck_p2 = sync_dir / "p2_precheck_done"
    p1_sql_done = sync_dir / "p1_sql_done"
    res1_file = sync_dir / "res1.json"
    res2_file = sync_dir / "res2.json"

    # Synchronize strictly AFTER orchestrator `get_investigation_db_version` pre-checks
    # and immediately BEFORE `pdb.save_investigation` hits SQL CAS!
    worker_script = "\n".join(
        [
            "import json, pathlib, sys, time",
            f"sys.path.insert(0, {BACKEND_DIR!r})",
            "from fastapi.testclient import TestClient",
            "from app.main import app",
            "from app.investigation import orchestrator",
            "from app.persistence import db as pdb",
            "role = sys.argv[1]",
            "radius = float(sys.argv[2])",
            f"inv_id = {inv_id!r}",
            f"b1 = pathlib.Path({str(precheck_p1)!r})",
            f"b2 = pathlib.Path({str(precheck_p2)!r})",
            f"d1 = pathlib.Path({str(p1_sql_done)!r})",
            "out_path = pathlib.Path(sys.argv[3])",
            "orig_save = pdb.save_investigation",
            "save_entered = {'n': 0}",
            "def barrier_save(inv, *a, **kw):",
            "    save_entered['n'] += 1",
            "    if role == 'p1':",
            "        b1.write_text('past_precheck')",
            "        deadline = time.time() + 15.0",
            "        while not b2.exists():",
            "            assert time.time() < deadline",
            "            time.sleep(0.01)",
            "    else:",
            "        b2.write_text('past_precheck')",
            "        deadline = time.time() + 15.0",
            "        while not d1.exists():",
            "            assert time.time() < deadline",
            "            time.sleep(0.01)",
            "    res = orig_save(inv, *a, **kw)",
            "    if role == 'p1':",
            "        d1.write_text('committed')",
            "    return res",
            "pdb.save_investigation = barrier_save",
            "# Note orchestrator holds a direct ref to `_db.save_investigation` as default arg or resolves `_db.save_investigation` dynamically:",
            "client = TestClient(app)",
            "resp = client.post('/api/ais/analyze', params={'investigation_id': inv_id, 'search_radius_km': radius, 'time_window_hours': 20.0})",
            "st = orchestrator._STORE.get(inv_id)",
            "out_path.write_text(json.dumps({",
            "    'status_code': resp.status_code,",
            "    'body': resp.json(),",
            "    'save_entered': save_entered['n'],",
            "    'store_radius': st.ais_summary['search_radius_km'] if st else None,",
            "    'store_ver': getattr(st, '_version', None) if st else None,",
            "}))",
        ]
    )
    env = os.environ.copy()
    env["DATABASE_PATH"] = db_file
    env["ARTIFACTS_DIR"] = art_dir
    env["DATABASE_ENABLED"] = "true"
    env["ENV_PROVIDER"] = "synthetic"

    p1 = subprocess.Popen([sys.executable, "-c", worker_script, "p1", "145.0", str(res1_file)], env=env)
    p2 = subprocess.Popen([sys.executable, "-c", worker_script, "p2", "35.0", str(res2_file)], env=env)
    assert p1.wait(timeout=30) == 0
    assert p2.wait(timeout=30) == 0

    r1 = json.loads(res1_file.read_text())
    r2 = json.loads(res2_file.read_text())

    # Both processes genuinely reached SQL-level `pdb.save_investigation` past pre-check!
    assert r1["save_entered"] == 1
    assert r2["save_entered"] == 1
    assert r1["status_code"] == 200 and r1["body"]["persisted"] is True
    assert r2["status_code"] == 409 and r2["body"]["persisted"] is False
    assert r2["body"].get("conflict") is True
    assert r2["body"].get("state_updated") is False
    assert r2["store_radius"] == 50.0
    assert r2["store_ver"] == 1

    assert pdb.get_investigation_db_version(inv_id) == 2
    assert pdb.load_investigation(inv_id)["ais_summary"]["search_radius_km"] == 145.0


def test_cp016h_legacy_version_zero_cas_and_409_mapping():
    # Insert legacy row WITHOUT any row in `investigation_versions`
    legacy_payload = json.dumps(
        {
            "id": "legacy_no_ver",
            "created_at": "2026-01-01T00:00:00",
            "mode": "demo",
            "data_sources": {},
            "satellite": {"detector_provenance": "CLASSICAL_DARK_SPOT"},
            "environment": None,
            "drift": {
                "observed": {"lat": 19.05, "lon": 71.2, "timestamp": "2026-01-01T00:00:00"},
                "probable_origin": {"lat": 19.05, "lon": 71.2, "timestamp": "2026-01-01T00:00:00"},
                "environment_source": "SYNTHETIC",
            },
            "ais_summary": {"search_radius_km": 42.0, "time_window_hours": 10.0},
            "candidates": [],
            "progress_log": [],
            "config_used": {},
            "processing_time_ms": 1.0,
        }
    )
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations (id, created_at, mode, owner, detector_provenance, processing_time_ms, candidate_count, data_json, attribution_status) "
            "VALUES ('legacy_no_ver', '2026-01-01T00:00:00', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            (legacy_payload,),
        )
        conn.execute("DELETE FROM investigation_versions WHERE investigation_id = 'legacy_no_ver'")

    assert pdb.get_investigation_db_version("legacy_no_ver") == 0
    inv = orchestrator.get_investigation("legacy_no_ver")
    assert inv is not None and inv._version == 0

    cand_a, tok_a = orchestrator.checkout_investigation_for_update(inv)
    cand_b, tok_b = orchestrator.checkout_investigation_for_update(inv)
    assert tok_a["version"] == 0 and tok_b["version"] == 0

    cand_a.ais_summary["search_radius_km"] = 111.0
    res_a = orchestrator.commit_investigation_update("legacy_no_ver", tok_a, cand_a)
    assert res_a["ok"] is True
    assert pdb.get_investigation_db_version("legacy_no_ver") == 1

    # Direct stale SQL CAS call against version 0 maps to HTTP 409 when routed via API handler/orchestrator
    client = TestClient(app)
    with pytest.MonkeyPatch.context() as mp:
        # Force orchestrator pre-check to pass stale db_ver=0 so SQL CAS conflict maps to 409
        mp.setattr(pdb, "get_investigation_db_version", lambda _id: 0)
        orchestrator._STORE["legacy_no_ver"]._version = 0
        with orchestrator._INV_UPDATE_LOCKS_GUARD:
            orchestrator._INV_VERSIONS["legacy_no_ver"] = 0
        resp = client.post(
            "/api/ais/analyze",
            params={"investigation_id": "legacy_no_ver", "search_radius_km": 19.0, "time_window_hours": 10.0},
        )
    assert resp.status_code == 409
    assert resp.json()["conflict"] is True
    assert pdb.get_investigation_db_version("legacy_no_ver") == 1
    assert pdb.load_investigation("legacy_no_ver")["ais_summary"]["search_radius_km"] == 111.0


def test_cp016h_mutant_proof_missing_expected_version_or_predicate_fails(monkeypatch):
    # Mutant 1: Removing `expected_save_version` binding silently overwrites!
    inv = orchestrator.run_investigation(mode="demo")
    snap = orchestrator.clone_investigation(inv)
    snap2 = orchestrator.clone_investigation(inv)
    snap.ais_summary["search_radius_km"] = 160.0
    assert pdb.save_investigation(snap, expected_version=1) is True

    # With binding intact -> rejects!
    snap2.ais_summary["search_radius_km"] = 20.0
    assert pdb.save_investigation(snap2, expected_version=1) is False
    # If expected_save_version binding is removed (no-op ContextVar) -> fails by overwriting!
    @contextmanager
    def _noop_binding(_v, **_kw):
        yield

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pdb, "expected_save_version", _noop_binding)
        c, tok = orchestrator.checkout_investigation_for_update(orchestrator.get_investigation(inv.id))
        # Simulate another writer advancing DB version after precheck -> binding missing -> overwrites!
        winner = orchestrator.clone_investigation(c)
        winner.ais_summary["search_radius_km"] = 177.0
        assert pdb.save_investigation(winner, expected_version=tok["version"]) is True
        mp.setattr(pdb, "get_investigation_db_version", lambda _id: tok["version"])
        c.ais_summary["search_radius_km"] = 11.0
        mutated_res = orchestrator.commit_investigation_update(inv.id, tok, c)
        assert mutated_res["ok"] is True, "Sanity check: dropping expected_save_version allows silent overwrite"

    # Mutant 2: Removing SQL `WHERE version = ?` predicate allows silent overwrite even with expected_version!
    class _UnpredicatedConn:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def execute(self, sql, params=()):
            if "WHERE investigation_id = ? AND version = ?" in sql:
                sql = sql.replace("WHERE investigation_id = ? AND version = ?", "WHERE investigation_id = ?")
                params = (params[0],)
            return self._inner.execute(sql, params)

    orig_connect = pdb._connect

    @contextmanager
    def _unpredicated_connect():
        with orig_connect() as c:
            yield _UnpredicatedConn(c)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pdb, "_connect", _unpredicated_connect)
        stale_cand = orchestrator.clone_investigation(inv)
        stale_cand.ais_summary["search_radius_km"] = 9.0
        # Would return False with predicate; without SQL predicate it overwrites cleanly!
        assert pdb.save_investigation(stale_cand, expected_version=1) is True


# ---------------------------------------------------------------------------
# C. Stale v2 refresh publication must never overwrite published v3
# ---------------------------------------------------------------------------
def test_cp016h_stale_v2_refresh_never_overwrites_published_v3(monkeypatch):
    inv = orchestrator.run_investigation(mode="demo")
    inv_id = inv.id

    # Advance DB to v2 (simulate external process update while parent `_STORE` still has v1)
    ext_v2 = orchestrator.clone_investigation(inv)
    ext_v2.ais_summary["search_radius_km"] = 80.0
    assert pdb.save_investigation(ext_v2, expected_version=1) is True

    # Reset in-memory version back to v1 cleanly
    with orchestrator._STORE._lock:
        orchestrator._STORE[inv_id] = inv
        inv._version = 1
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        orchestrator._INV_VERSIONS[inv_id] = 1

    orig_load = pdb.load_investigation
    reader_loaded_v2 = threading.Event()
    writer_published_v3 = threading.Event()

    def _paused_load(iid):
        data = orig_load(iid)
        if iid == inv_id and data is not None and data.get("_version") == 2 and not reader_loaded_v2.is_set():
            reader_loaded_v2.set()
            assert writer_published_v3.wait(timeout=10.0)
        return data

    monkeypatch.setattr(pdb, "load_investigation", _paused_load)

    reader_out: list[object] = []

    def _reader():
        reader_out.append(orchestrator.get_investigation(inv_id))

    t_read = threading.Thread(target=_reader)
    t_read.start()
    assert reader_loaded_v2.wait(timeout=10.0)

    # While reader holds stale v2 snapshot, writer advances DB 2 -> 3 and publishes v3 into `_STORE`!
    ext_v3 = orchestrator.clone_investigation(ext_v2)
    ext_v3.ais_summary["search_radius_km"] = 185.0
    assert pdb.save_investigation(ext_v3, expected_version=2) is True
    orchestrator._publish_investigation_atomic(inv_id, ext_v3, 3, require_monotonic=False)
    writer_published_v3.set()

    t_read.join(timeout=10.0)
    assert len(reader_out) == 1
    # Published `_STORE` and `_INV_VERSIONS` MUST retain v3 (`185.0`), never revert to v2 (`80.0`)!
    assert orchestrator._STORE[inv_id]._version == 3
    assert orchestrator._STORE[inv_id].ais_summary["search_radius_km"] == 185.0
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        assert orchestrator._INV_VERSIONS[inv_id] == 3
    assert reader_out[0]._version == 3


# ---------------------------------------------------------------------------
# D. Eviction registry lifecycle, late-arrival no-split & bounded churn
# ---------------------------------------------------------------------------
def test_cp016h_evicted_in_flight_update_cleans_version_and_late_arrival_no_split():
    target_id = "evict_version_target"
    orchestrator._STORE[target_id] = orchestrator.Investigation(
        id=target_id, created_at="2026-12-11", mode="demo",
        data_sources={}, satellite={}, environment={}, drift={}, ais_summary={}, candidates=[],
    )
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        orchestrator._INV_VERSIONS[target_id] = 5

    t1_entered = threading.Event()
    t2_waiting = threading.Event()
    t3_evicted = threading.Event()
    t4_waiting = threading.Event()
    release_t1 = threading.Event()
    timeline: list[str] = []

    def _holder():
        with orchestrator._acquire_investigation_update_lock(target_id):
            timeline.append("t1_enter")
            t1_entered.set()
            assert t4_waiting.wait(timeout=10.0)
            time.sleep(0.03)
            timeline.append("t1_exit")

    def _waiter():
        assert t1_entered.wait(timeout=10.0)
        t2_waiting.set()
        with orchestrator._acquire_investigation_update_lock(target_id):
            timeline.append("t2_enter")
            timeline.append("t2_exit")

    def _evictor():
        assert t2_waiting.wait(timeout=10.0)
        for j in range(orchestrator._STORE.max_entries + 15):
            orchestrator._STORE[f"evict_fill_{j}"] = orchestrator.Investigation(
                id=f"evict_fill_{j}", created_at="2026-12-11", mode="demo",
                data_sources={}, satellite={}, environment={}, drift={}, ais_summary={}, candidates=[],
            )
        assert target_id not in orchestrator._STORE
        t3_evicted.set()

    def _late_arrival():
        assert t3_evicted.wait(timeout=10.0)
        # Arrives AFTER eviction while t1/t2 still active -> MUST reuse existing `_LockSlot` (no lock split!)
        with orchestrator._INV_UPDATE_LOCKS_GUARD:
            slot = orchestrator._INV_UPDATE_LOCKS.get(target_id)
            assert slot is not None and slot.refs >= 2
        t4_waiting.set()
        release_t1.set()
        with orchestrator._acquire_investigation_update_lock(target_id):
            timeline.append("t4_enter")
            timeline.append("t4_exit")

    threads = [
        threading.Thread(target=_holder),
        threading.Thread(target=_waiter),
        threading.Thread(target=_evictor),
        threading.Thread(target=_late_arrival),
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=15.0)

    # Strictly serialized across eviction + late arrival
    assert timeline.index("t1_exit") < timeline.index("t2_enter")
    assert timeline.index("t1_exit") < timeline.index("t4_enter")
    # Once final active update exits & `target_id` is absent from `_STORE`, `_INV_VERSIONS` MUST NOT leak!
    assert target_id not in orchestrator._INV_VERSIONS
    assert target_id not in orchestrator._INV_UPDATE_LOCKS


def test_cp016h_repeated_create_update_evict_churn_bounded():
    total = orchestrator._STORE.max_entries * 3 + 25
    for i in range(total):
        iid = f"churn_{i}"
        inv = orchestrator.Investigation(
            id=iid, created_at="2026-12-11", mode="demo",
            data_sources={}, satellite={}, environment={}, drift={"observed": {"lat": 19.05, "lon": 71.2}},
            ais_summary={"search_radius_km": 50.0}, candidates=[],
        )
        orchestrator._publish_investigation_atomic(iid, inv, 1, require_monotonic=False)
        snap, tok = orchestrator.checkout_investigation_for_update(inv)
        snap.ais_summary["search_radius_km"] = 65.0
        orchestrator.commit_investigation_update(
            iid, tok, snap, save_fn=lambda _c: True
        )

    stats = orchestrator.get_registry_stats()
    assert stats["store_count"] <= orchestrator._STORE.max_entries
    assert stats["update_lock_count"] == 0
    assert stats["version_registry_count"] <= orchestrator._STORE.max_entries


# ---------------------------------------------------------------------------
# E. ContextVar vs plain-global proof + Compaction same-tx write_seq proof
# ---------------------------------------------------------------------------
def test_cp016h_contextvar_isolation_vs_plain_global_proof(monkeypatch):
    # First: prove plain global replacement FAILS under the exact synchronized post-set pre-read race
    class _PlainGlobalSlot:
        def __init__(self):
            self._v = None

        def set(self, val):
            self._v = val

        def get(self):
            return self._v

        def reset(self, _tok):
            pass

    def _run_synced(use_plain_global: bool) -> dict[str, dict | None]:
        barrier = threading.Barrier(2, timeout=10.0)
        orig_bump = pdb._bump_db_write_seq

        with pytest.MonkeyPatch.context() as mp:
            if use_plain_global:
                mp.setattr(pdb, "_LAST_SAVE_RESULT", _PlainGlobalSlot())

            def _sync_after_commit():
                orig_bump()

            # Wait strictly right BEFORE returning from `save_investigation` AFTER `_LAST_SAVE_RESULT.set` in finally!
            orig_save = pdb.save_investigation

            def _save_then_barrier(inv, *a, **kw):
                res = orig_save(inv, *a, **kw)
                barrier.wait()
                return res

            seen: dict[str, dict | None] = {}
            errors: list[BaseException] = []

            def _w(iid: str):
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
                                "satellite": {"detector_provenance": "CLASSICAL"},
                            }

                    assert _save_then_barrier(_WInv()) is True
                    seen[iid] = pdb.get_last_save_result()
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)

            mp.setattr(pdb, "_bump_db_write_seq", _sync_after_commit)
            t1 = threading.Thread(target=_w, args=("ctx_global_a",))
            t2 = threading.Thread(target=_w, args=("ctx_global_b",))
            t1.start()
            t2.start()
            t1.join(timeout=15.0)
            t2.join(timeout=15.0)
            assert errors == []
            return seen

    # Real ContextVar passes with isolated values
    isolated_seen = _run_synced(use_plain_global=False)
    assert isolated_seen["ctx_global_a"]["investigation_id"] == "ctx_global_a"
    assert isolated_seen["ctx_global_b"]["investigation_id"] == "ctx_global_b"

    # Plain global replacement contaminates at least one thread cleanly!
    global_seen = _run_synced(use_plain_global=True)
    assert (
        global_seen["ctx_global_a"]["investigation_id"]
        == global_seen["ctx_global_b"]["investigation_id"]
    ), "Plain shared global failed to contaminate concurrent calls under barrier!"


def test_cp016h_compaction_increments_persisted_write_seq_same_tx(monkeypatch):
    art_dir = get_settings().artifacts_dir
    db_file = get_settings().database_path

    # Seed legacy row with inline PNG
    png = _png_bytes(909)
    uri = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    payload = json.dumps(
        {
            "id": "cmp_seq_row",
            "created_at": "2026-01-01",
            "mode": "demo",
            "satellite": {"original_image": uri, "processed_image": uri, "detection_overlay": uri},
        }
    )
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations VALUES ('cmp_seq_row', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            (payload,),
        )

    seq_before, ok_before = pdb.get_persisted_db_write_seq()
    assert ok_before is True

    # Intercept COMMIT inside compaction conn to prove `persistence_meta['write_seq']` already
    # incremented INSIDE the same SQLite transaction PRIOR to `COMMIT;`!
    orig_connect = sqlite3.connect
    pre_commit_seq_seen: list[int | None] = []

    class _TxSpyConn:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        @property
        def row_factory(self):
            return self._inner.row_factory

        @row_factory.setter
        def row_factory(self, val):
            self._inner.row_factory = val

        def execute(self, sql, *a, **kw):
            if sql.strip().upper().startswith("COMMIT"):
                r = self._inner.execute("SELECT int_value FROM persistence_meta WHERE key = 'write_seq'").fetchone()
                pre_commit_seq_seen.append(int(r[0]) if r else None)
            return self._inner.execute(sql, *a, **kw)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            compact_artifacts.sqlite3,
            "connect",
            lambda *a, **kw: _TxSpyConn(orig_connect(*a, **kw))
            if a and os.path.abspath(str(a[0])) == os.path.abspath(db_file)
            else orig_connect(*a, **kw),
        )
        summary = compact_artifacts.compact_database_imagery(
            db_file, art_dir, backup=False, allow_custom_artifacts_dir=True
        )

    assert summary["rows_compacted"] == 1
    assert summary["committed"] is True
    assert pre_commit_seq_seen == [seq_before + 1]
    seq_after, ok_after = pdb.get_persisted_db_write_seq()
    assert ok_after is True and seq_after == seq_before + 1

    # Re-running when rows_compacted == 0 must NOT bump write_seq unnecessarily
    summary_noop = compact_artifacts.compact_database_imagery(
        db_file, art_dir, backup=False, allow_custom_artifacts_dir=True
    )
    assert summary_noop["rows_compacted"] == 0
    assert pdb.get_persisted_db_write_seq() == (seq_after, True)


# ---------------------------------------------------------------------------
# F. Remaining 6G findings (BaseException publication, readonly read paths, PG savepoints)
# ---------------------------------------------------------------------------
def test_cp016h_base_exception_post_commit_updates_store_without_swallowing(monkeypatch):
    class _PostCommitAsyncCancel(BaseException):
        pass

    inv = orchestrator.run_investigation(mode="demo")
    snap, tok = orchestrator.checkout_investigation_for_update(inv)
    snap.ais_summary["search_radius_km"] = 144.0

    # Inject BaseException inside post-COMMIT `_bump_db_write_seq` after SQLite COMMIT succeeded
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            pdb,
            "_bump_db_write_seq",
            lambda: (_ for _ in ()).throw(_PostCommitAsyncCancel("cancel after commit")),
        )
        with pytest.raises(_PostCommitAsyncCancel, match="cancel after commit"):
            orchestrator.commit_investigation_update(inv.id, tok, snap)

    # DB committed AND `_STORE` + `_INV_VERSIONS` MUST reflect newly committed state (never left stale!)
    assert pdb.get_investigation_db_version(inv.id) == 2
    assert pdb.load_investigation(inv.id)["ais_summary"]["search_radius_km"] == 144.0
    assert orchestrator._STORE[inv.id]._version == 2
    assert orchestrator._STORE[inv.id].ais_summary["search_radius_km"] == 144.0
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        assert orchestrator._INV_VERSIONS[inv.id] == 2
    assert artifacts._OWNER_LOCK_HANDLES == {}


def test_cp016h_read_paths_zero_ddl_writes_on_initialized_db(monkeypatch):
    inv = orchestrator.run_investigation(mode="demo")
    inv_id = inv.id
    pdb.reset_schema_cache()

    orig_sqlite_connect = sqlite3.connect
    ddl_or_dml_on_reads: list[str] = []

    class _ReadOnlyAuditConn(sqlite3.Connection):
        def execute(self, sql, *a, **kw):
            u = sql.strip().upper()
            if (
                u.startswith(("CREATE ", "ALTER ", "INSERT ", "UPDATE ", "DELETE ", "BEGIN IMMEDIATE"))
                or "JOURNAL_MODE" in u
            ):
                ddl_or_dml_on_reads.append(sql.strip())
            return super().execute(sql, *a, **kw)

        def executescript(self, sql):
            ddl_or_dml_on_reads.append(f"SCRIPT:{sql[:40]}")
            return super().executescript(sql)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            pdb.sqlite3,
            "connect",
            lambda *a, **kw: orig_sqlite_connect(*a, factory=_ReadOnlyAuditConn, **kw),
        )
        assert pdb.get_persisted_db_write_seq()[1] is True
        pdb.reset_schema_cache()
        assert pdb.get_investigation_db_version(inv_id) == 1
        pdb.reset_schema_cache()
        assert pdb.load_investigation(inv_id) is not None
        pdb.reset_schema_cache()
        refs, cnt = pdb.collect_persisted_artifact_refs()
        assert cnt == 1 and isinstance(refs, set)

    assert ddl_or_dml_on_reads == [], f"Read path performed unexpected DDL/DML: {ddl_or_dml_on_reads}"


def test_cp016h_postgres_migration_failure_rolls_back_savepoint_and_skips_cache():
    executed: list[str] = []

    class _FakePGCur:
        rowcount = 1

        def executescript(self, sql):
            executed.append("executescript(_SCHEMA)")

        def execute(self, sql, params=()):
            executed.append(sql.strip())
            if "idx_investigations_owner_status" in sql:
                raise RuntimeError("simulated PG index creation failure")
            return self

        def fetchone(self):
            return None

    fake_url = "postgresql://user:secret@localhost:5432/test_mig_fail"
    pdb._initialized_paths.discard(fake_url)
    cur = _FakePGCur()
    pdb._ensure_schema_postgres(cur, fake_url)

    assert "ROLLBACK TO SAVEPOINT _sp_pg_inv_mig;" in executed
    assert fake_url not in pdb._initialized_paths, "Failed PG migration must NEVER cache DB as initialized!"
