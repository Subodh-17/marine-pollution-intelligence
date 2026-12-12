"""
CP-01.6I — Final Persistence Race, Read-Only Legacy Migration & Creation Cleanup Tests.

Covers:
  1. P3-1: Stale committing writer publication (`v2` committed then paused -> `v3` committed
     and published by reader -> `v2` writer resumes -> `_STORE` & `_INV_VERSIONS` stay at `v3`)
     for both update and creation paths.
  2. P3-2: Legacy pre-6G and 219256f SQLite databases perform ZERO DDL/DML/write-probe calls on
     pure read paths (writable & read-only/ACL), without retrying failing DDL on repeated reads.
  3. P3-3: Atomic eviction cleanup re-checking `_STORE` under `_STORE._lock -> _INV_UPDATE_LOCKS_GUARD`
     cannot delete `_INV_VERSIONS` for a concurrently republished investigation.
  4. H18/H20: Independent creation-path post-COMMIT and pre-COMMIT `BaseException` tests verifying
     `_STORE` publication, zero leaked artifact leases / `_OWNER_LOCK_HANDLES`, and signal propagation.
  5. H04: Full collision retry integrity across single-process and multi-process runs (byte/value
     identical DB row on original owner, fresh UUID + artifact URL rebinding on collided run).
  6. H08 & H25 behavior coverage (registry-higher guard monotonicity & memory-only collision retry).
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import uuid

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.config import get_settings
from app.investigation import orchestrator
from app.main import app
from app.persistence import artifacts, db as pdb


@pytest.fixture(autouse=True)
def _isolated_cp016i_env(monkeypatch, tmp_path):
    art_dir = str(tmp_path / "artifacts")
    db_file = str(tmp_path / "cp016i.db")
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
# 1. P3-1: Stale committing-writer v2 must never overwrite published v3
# ---------------------------------------------------------------------------
def test_cp016i_committing_writer_v2_cannot_overwrite_published_v3(monkeypatch):
    inv = orchestrator.run_investigation(mode="demo")
    inv_id = inv.id
    assert inv._version == 1

    cand_v2, tok_v2 = orchestrator.checkout_investigation_for_update(inv)
    cand_v2.ais_summary["search_radius_km"] = 77.0

    v3_published_by_reader = threading.Event()
    orig_save = pdb.save_investigation
    orig_publish = orchestrator._publish_investigation_atomic
    writer_res: dict = {}
    publish_entered = threading.Event()

    def _pause_before_publish(iid, cand, ver, **kw):
        if (
            iid == inv_id
            and int(ver or 0) == 2
            and getattr(cand, "ais_summary", {}).get("search_radius_km") == 77.0
            and not publish_entered.is_set()
        ):
            publish_entered.set()
            assert v3_published_by_reader.wait(timeout=10.0)
        return orig_publish(iid, cand, ver, **kw)

    monkeypatch.setattr(orchestrator, "_publish_investigation_atomic", _pause_before_publish)

    def _writer_w1():
        # Hold W1 right before `_publish_investigation_atomic` while Worker 2 advances DB v2 -> v3
        # and a reader publishes v3 into `_STORE` + `_INV_VERSIONS` (`require_monotonic=True`).
        writer_res["out"] = orchestrator.commit_investigation_update(
            inv_id, tok_v2, cand_v2, save_fn=orig_save
        )

    t_w1 = threading.Thread(target=_writer_w1)
    t_w1.start()
    assert publish_entered.wait(timeout=10.0)

    # Step 2: Another worker commits v3 directly against DB version=2
    cand_v3 = orchestrator.clone_investigation(cand_v2)
    cand_v3._version = 2
    cand_v3.ais_summary["search_radius_km"] = 199.0
    assert orig_save(cand_v3, expected_version=2) is True
    assert pdb.get_investigation_db_version(inv_id) == 3

    # Step 3: Local reader loads v3 from DB and publishes v3 into `_STORE` + `_INV_VERSIONS`
    # Force `_STORE` temporarily stale at v1 to emulate local reader refreshing from DB
    reader_loaded = pdb.load_investigation(inv_id)
    assert reader_loaded["_version"] == 3
    reader_obj = orchestrator._rehydrated_from_dict(reader_loaded)
    orig_publish(inv_id, reader_obj, 3, require_monotonic=True)
    assert orchestrator._STORE[inv_id]._version == 3
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        assert orchestrator._INV_VERSIONS[inv_id] == 3

    # Step 4: Resume original writer W1 attempting to publish its v2 commit
    v3_published_by_reader.set()
    t_w1.join(timeout=10.0)
    assert writer_res["out"]["ok"] is True

    # `_STORE` and `_INV_VERSIONS` MUST stay at v3 (`199.0`), NEVER downgraded to v2 (`77.0`)!
    assert orchestrator._STORE[inv_id]._version == 3
    assert orchestrator._STORE[inv_id].ais_summary["search_radius_km"] == 199.0
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        assert orchestrator._INV_VERSIONS[inv_id] == 3

    # Normal memory-only updates still continue to work cleanly
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("DATABASE_ENABLED", "false")
        get_settings.cache_clear()
        mem_inv = orchestrator.run_investigation(mode="demo")
        mc, mtok = orchestrator.checkout_investigation_for_update(mem_inv)
        mc.ais_summary["search_radius_km"] = 123.0
        mres = orchestrator.commit_investigation_update(mem_inv.id, mtok, mc)
        assert mres["ok"] is True
        assert orchestrator._STORE[mem_inv.id].ais_summary["search_radius_km"] == 123.0


def test_cp016i_creation_committing_writer_v1_cannot_overwrite_published_v3(monkeypatch):
    # Creator W1 commits v1, pauses before publishing -> Worker W2 bumps DB to v3 and reader
    # publishes v3 -> Creator W1 resumes -> `_STORE` & `_INV_VERSIONS` stay at v3!
    orig_publish = orchestrator._publish_investigation_atomic
    paused = threading.Event()
    proceed = threading.Event()
    target_holder: dict[str, str] = {}

    def _pause_create_publish(iid, cand, ver, **kw):
        if int(ver or 0) == 1 and not paused.is_set():
            target_holder["id"] = iid
            paused.set()
            assert proceed.wait(timeout=10.0)
        return orig_publish(iid, cand, ver, **kw)

    monkeypatch.setattr(orchestrator, "_publish_investigation_atomic", _pause_create_publish)
    out: dict[str, object] = {}
    t_c = threading.Thread(
        target=lambda: out.__setitem__("inv", orchestrator.run_investigation(mode="demo", owner="creator"))
    )
    t_c.start()
    assert paused.wait(timeout=10.0)
    iid = target_holder["id"]

    # Concurrent worker bumps DB v1 -> v2 -> v3 and reader publishes v3
    loaded_1 = pdb.load_investigation(iid)
    obj = orchestrator._rehydrated_from_dict(loaded_1)
    obj.ais_summary["search_radius_km"] = 88.0
    assert pdb.save_investigation(obj, expected_version=1) is True
    obj.ais_summary["search_radius_km"] = 188.0
    assert pdb.save_investigation(obj, expected_version=2) is True
    loaded_3 = pdb.load_investigation(iid)
    obj_3 = orchestrator._rehydrated_from_dict(loaded_3)
    orig_publish(iid, obj_3, 3, require_monotonic=True)

    proceed.set()
    t_c.join(timeout=15.0)
    assert out["inv"].id == iid
    assert orchestrator._STORE[iid]._version == 3
    assert orchestrator._STORE[iid].ais_summary["search_radius_km"] == 188.0
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        assert orchestrator._INV_VERSIONS[iid] == 3


# ---------------------------------------------------------------------------
# 2. P3-2: Legacy read paths perform zero DDL/DML/write-probe SQL
# ---------------------------------------------------------------------------
def _seed_legacy_db(db_path: str, *, pre_attribution: bool) -> None:
    if os.path.exists(db_path):
        os.remove(db_path)
    c = sqlite3.connect(db_path)
    if pre_attribution:
        c.executescript(
            """
            CREATE TABLE investigations (
                id TEXT PRIMARY KEY, created_at TEXT NOT NULL, mode TEXT NOT NULL, owner TEXT,
                detector_provenance TEXT, processing_time_ms REAL, candidate_count INTEGER, data_json TEXT NOT NULL
            );
            CREATE INDEX idx_investigations_owner ON investigations(owner);
            CREATE INDEX idx_investigations_created_at ON investigations(created_at);
            CREATE TABLE users (
                username TEXT PRIMARY KEY, password_hash TEXT NOT NULL, salt TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE jobs (
                id TEXT PRIMARY KEY, job_type TEXT NOT NULL, status TEXT NOT NULL, owner TEXT,
                created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT,
                progress_stage TEXT, result_investigation_id TEXT, error TEXT
            );
            CREATE INDEX idx_jobs_status ON jobs(status);
            CREATE INDEX idx_jobs_created_at ON jobs(created_at);
            """
        )
        payload = json.dumps(
            {
                "id": "leg_1",
                "created_at": "2026-01-01T00:00:00",
                "mode": "demo",
                "data_sources": {},
                "satellite": {"attribution_status": "ATTRIBUTION_PERMITTED"},
                "environment": None,
                "drift": {},
                "ais_summary": {},
                "candidates": [],
            }
        )
        c.execute(
            "INSERT INTO investigations VALUES ('leg_1', '2026-01-01T00:00:00', 'demo', 'alice', 'CLASSICAL', 1.0, 0, ?)",
            (payload,),
        )
    else:
        c.executescript(
            """
            CREATE TABLE investigations (
                id TEXT PRIMARY KEY, created_at TEXT NOT NULL, mode TEXT NOT NULL, owner TEXT,
                detector_provenance TEXT, processing_time_ms REAL, candidate_count INTEGER,
                data_json TEXT NOT NULL, attribution_status TEXT
            );
            CREATE INDEX idx_investigations_owner ON investigations(owner);
            CREATE INDEX idx_investigations_created_at ON investigations(created_at);
            CREATE INDEX idx_investigations_owner_status ON investigations(owner, attribution_status);
            CREATE TABLE users (
                username TEXT PRIMARY KEY, password_hash TEXT NOT NULL, salt TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE jobs (
                id TEXT PRIMARY KEY, job_type TEXT NOT NULL, status TEXT NOT NULL, owner TEXT,
                created_at TEXT NOT NULL, updated_at TEXT, started_at TEXT, finished_at TEXT,
                progress_stage TEXT, result_investigation_id TEXT, error TEXT,
                retry_count INTEGER DEFAULT 0, max_retries INTEGER DEFAULT 0, payload_json TEXT
            );
            CREATE INDEX idx_jobs_status ON jobs(status);
            CREATE INDEX idx_jobs_created_at ON jobs(created_at);
            """
        )
        payload = json.dumps(
            {
                "id": "leg_1",
                "created_at": "2026-01-01T00:00:00",
                "mode": "demo",
                "data_sources": {},
                "satellite": {"attribution_status": "ATTRIBUTION_PERMITTED"},
                "environment": None,
                "drift": {},
                "ais_summary": {},
                "candidates": [],
            }
        )
        c.execute(
            "INSERT INTO investigations VALUES ('leg_1', '2026-01-01T00:00:00', 'demo', 'alice', 'CLASSICAL', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            (payload,),
        )
    c.commit()
    c.close()


@pytest.mark.parametrize("pre_attribution", [False, True])
def test_cp016i_legacy_db_read_paths_zero_ddl_and_zero_write_probes(monkeypatch, tmp_path, pre_attribution):
    leg_db = str(tmp_path / f"legacy_{'preattr' if pre_attribution else 'pre6g'}.db")
    _seed_legacy_db(leg_db, pre_attribution=pre_attribution)
    raw_bytes_before = open(leg_db, "rb").read()

    monkeypatch.setenv("DATABASE_PATH", leg_db)
    get_settings.cache_clear()
    pdb.reset_schema_cache()

    orig_sqlite_connect = sqlite3.connect
    write_or_ddl_sql: list[str] = []

    class _StrictReadTraceConn(sqlite3.Connection):
        def execute(self, sql, *a, **kw):
            u = sql.strip().upper()
            if (
                u.startswith(("CREATE ", "ALTER ", "INSERT ", "UPDATE ", "DELETE ", "BEGIN IMMEDIATE"))
                or "JOURNAL_MODE" in u
            ):
                write_or_ddl_sql.append(sql.strip())
            return super().execute(sql, *a, **kw)

        def executescript(self, sql):
            write_or_ddl_sql.append(f"SCRIPT:{sql[:40]}")
            return super().executescript(sql)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            pdb.sqlite3,
            "connect",
            lambda *a, **kw: orig_sqlite_connect(*a, factory=_StrictReadTraceConn, **kw),
        )
        for _ in range(2):
            pdb.reset_schema_cache()
            assert pdb.get_persisted_db_write_seq() == (None, False)
            assert pdb.get_investigation_db_version("leg_1") == 0
            loaded = pdb.load_investigation("leg_1")
            assert loaded is not None and loaded["_version"] == 0 and loaded["_owner"] == "alice"
            assert len(pdb.list_investigations()) == 1
            assert pdb.count_investigations() == 1
            refs, cnt = pdb.collect_persisted_artifact_refs()
            assert cnt == 1 and refs == set()
            assert pdb.find_malformed_investigation_rows() == []

    assert write_or_ddl_sql == [], f"Read path ran DDL/DML/write-probe: {write_or_ddl_sql}"
    assert open(leg_db, "rb").read() == raw_bytes_before

    # Verify read-only legacy DB also stays readable across repeated reads with zero DDL retries
    os.chmod(leg_db, stat.S_IREAD)
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                pdb.sqlite3,
                "connect",
                lambda *a, **kw: orig_sqlite_connect(*a, factory=_StrictReadTraceConn, **kw),
            )
            for _ in range(2):
                pdb.reset_schema_cache()
                assert pdb.get_persisted_db_write_seq() == (None, False)
                assert pdb.get_investigation_db_version("leg_1") == 0
                assert pdb.load_investigation("leg_1")["_version"] == 0
        assert write_or_ddl_sql == []
    finally:
        os.chmod(leg_db, stat.S_IREAD | stat.S_IWRITE)

    # Explicit `init_db()` cleanly migrates and backfills the writable legacy DB!
    pdb.reset_schema_cache()
    pdb.init_db()
    assert pdb.get_persisted_db_write_seq() == (0, True)
    with sqlite3.connect(leg_db) as check_conn:
        tbls = {r[0] for r in check_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        ver_row = check_conn.execute("SELECT version FROM investigation_versions WHERE investigation_id = 'leg_1'").fetchone()
    assert {"investigation_versions", "persistence_meta"}.issubset(tbls)
    assert ver_row == (0,)


# ---------------------------------------------------------------------------
# 3. P3-3: Atomic eviction cleanup preserves concurrently republished entries
# ---------------------------------------------------------------------------
def test_cp016i_atomic_eviction_cleanup_preserves_republished_version(monkeypatch):
    target_id = "evict_repub_target"
    first_inv = orchestrator.Investigation(
        id=target_id, created_at="2026-12-11", mode="demo",
        data_sources={}, satellite={}, environment={}, drift={}, ais_summary={}, candidates=[],
    )
    orchestrator._publish_investigation_atomic(target_id, first_inv, 2, require_monotonic=False)

    cleanup_entered = threading.Event()
    republished_done = threading.Event()
    orig_cleanup = orchestrator._cleanup_evicted_registry_entries

    def _gated_cleanup(keys):
        if target_id in keys and not cleanup_entered.is_set():
            cleanup_entered.set()
            assert republished_done.wait(timeout=10.0)
        return orig_cleanup(keys)

    monkeypatch.setattr(orchestrator, "_cleanup_evicted_registry_entries", _gated_cleanup)

    def _trigger_eviction():
        for j in range(orchestrator._STORE.max_entries + 10):
            fid = f"fill_{j}"
            f_inv = orchestrator.Investigation(
                id=fid, created_at="2026-12-11", mode="demo",
                data_sources={}, satellite={}, environment={}, drift={}, ais_summary={}, candidates=[],
            )
            orchestrator._publish_investigation_atomic(fid, f_inv, 1, require_monotonic=False)

    t_ev = threading.Thread(target=_trigger_eviction)
    t_ev.start()
    assert cleanup_entered.wait(timeout=10.0)

    # Between LRU popitem and `_cleanup_evicted_registry_entries`, Worker B republishes `target_id` at v4!
    repub_inv = orchestrator.Investigation(
        id=target_id, created_at="2026-12-11", mode="demo",
        data_sources={}, satellite={}, environment={}, drift={}, ais_summary={"search_radius_km": 99.0}, candidates=[],
    )
    orchestrator._publish_investigation_atomic(target_id, repub_inv, 4, require_monotonic=True)
    republished_done.set()

    t_ev.join(timeout=15.0)
    # `_INV_VERSIONS[target_id]` and `_STORE[target_id]` MUST remain intact at v4!
    assert target_id in orchestrator._STORE
    assert orchestrator._STORE[target_id]._version == 4
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        assert orchestrator._INV_VERSIONS.get(target_id) == 4


# ---------------------------------------------------------------------------
# 4. H18/H20: Independent creation-path pre-COMMIT & post-COMMIT BaseException
# ---------------------------------------------------------------------------
def test_cp016i_creation_post_commit_base_exception(monkeypatch):
    class _CreatePostCommitCancel(BaseException):
        pass

    created_id_holder: list[str] = []
    orig_bump = pdb._bump_db_write_seq

    def _boom_post_commit():
        last = pdb.get_last_save_result()
        if last and last.get("investigation_id"):
            created_id_holder.append(last["investigation_id"])
        raise _CreatePostCommitCancel("cancelled right after creation COMMIT")

    monkeypatch.setattr(pdb, "_bump_db_write_seq", _boom_post_commit)
    try:
        with pytest.raises(_CreatePostCommitCancel, match="cancelled right after creation COMMIT"):
            orchestrator.run_investigation(mode="demo", owner="creator_post_cancel")
    finally:
        monkeypatch.setattr(pdb, "_bump_db_write_seq", orig_bump)

    # Identify committed investigation from DB
    rows = pdb.list_investigations(owner="creator_post_cancel")
    assert len(rows) == 1
    iid = rows[0]["id"]
    assert pdb.get_investigation_db_version(iid) == 1
    # Committed creation MUST be present in `_STORE` and `_INV_VERSIONS` despite BaseException!
    assert iid in orchestrator._STORE
    assert orchestrator._STORE[iid]._version == 1
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        assert orchestrator._INV_VERSIONS.get(iid) == 1
    # All artifact leases and owner lock handles MUST be released!
    assert artifacts._OWNER_LOCK_HANDLES == {}
    ldir = os.path.join(get_settings().artifacts_dir, ".leases")
    active_leases = [f for f in os.listdir(ldir) if not f.startswith(".")] if os.path.isdir(ldir) else []
    assert active_leases == []


@pytest.mark.parametrize("stage", ["store_png_bytes", "pre_commit_sql"])
def test_cp016i_creation_pre_commit_base_exception(stage):
    class _CreatePreCommitAbort(BaseException):
        pass

    with pytest.MonkeyPatch.context() as mp:
        if stage == "store_png_bytes":
            mp.setattr(
                artifacts,
                "store_png_bytes",
                lambda *_a, **_kw: (_ for _ in ()).throw(_CreatePreCommitAbort("abort mid-artifact-store")),
            )
        else:
            orig_connect = pdb._connect
            from contextlib import contextmanager

            @contextmanager
            def _ctx_abort():
                with orig_connect() as conn:
                    raise _CreatePreCommitAbort("abort before SQL COMMIT")
                    yield conn  # pragma: no cover

            mp.setattr(pdb, "_connect", _ctx_abort)

        with pytest.raises(_CreatePreCommitAbort):
            orchestrator.run_investigation(mode="demo", owner="creator_pre_abort")

    assert pdb.list_investigations(owner="creator_pre_abort") == []
    assert len(orchestrator._STORE) == 0
    assert orchestrator.get_registry_stats()["version_registry_count"] == 0
    assert artifacts._OWNER_LOCK_HANDLES == {}
    ldir = os.path.join(get_settings().artifacts_dir, ".leases")
    active_leases = [f for f in os.listdir(ldir) if not f.startswith(".")] if os.path.isdir(ldir) else []
    assert active_leases == []


# ---------------------------------------------------------------------------
# 5. H04: Full collision retry integrity (DB columns, artifact URLs, multi-proc)
# ---------------------------------------------------------------------------
def _fetch_raw_investigation_row(db_file: str, inv_id: str) -> tuple:
    conn = sqlite3.connect(db_file)
    try:
        return conn.execute(
            "SELECT id, created_at, mode, owner, detector_provenance, processing_time_ms, candidate_count, data_json, attribution_status "
            "FROM investigations WHERE id = ?",
            (inv_id,),
        ).fetchone()
    finally:
        conn.close()


def test_cp016i_full_collision_retry_integrity_single_and_multiprocess(monkeypatch, tmp_path):
    db_file = get_settings().database_path
    alice_inv = orchestrator.run_investigation(mode="demo", owner="alice", search_radius_km=52.0)
    alice_uuid = uuid.UUID(alice_inv.id)
    alice_raw_before = _fetch_raw_investigation_row(db_file, alice_inv.id)
    assert alice_raw_before is not None

    # Evict Alice from `_STORE` so collision MUST trigger SQL-level insert-only conflict & retry!
    with orchestrator._STORE._lock:
        orchestrator._STORE.pop(alice_inv.id, None)

    orig_uuid4 = orchestrator.uuid.uuid4
    bob_uuid = uuid.uuid4()
    seq = iter([alice_uuid, alice_uuid, bob_uuid])
    monkeypatch.setattr(
        orchestrator.uuid,
        "uuid4",
        lambda: next(seq, orig_uuid4()) if sys._getframe(1).f_code.co_name == "run_investigation" else orig_uuid4(),
    )

    bob_inv = orchestrator.run_investigation(mode="demo", owner="bob", search_radius_km=118.0)
    assert bob_inv.id == str(bob_uuid) and bob_inv.id != alice_inv.id
    assert len(bob_inv.id) == 36 and uuid.UUID(bob_inv.id).version == 4

    # 1. Original Alice DB row MUST be byte/value identical across EVERY SQL column!
    alice_raw_after = _fetch_raw_investigation_row(db_file, alice_inv.id)
    assert alice_raw_after == alice_raw_before

    # 2. Bob's payload, stored DB JSON, and imagery_artifacts URLs MUST point exclusively to `bob_inv.id`
    bob_dict = bob_inv.to_dict()
    bob_serialized = json.dumps(bob_dict)
    assert alice_inv.id not in bob_serialized
    for kind in ("original", "processed", "overlay"):
        expected_url = f"/api/spill/{bob_inv.id}/imagery/{kind}"
        assert bob_dict["satellite"]["imagery_artifacts"][kind]["url"] == expected_url
        assert bob_dict["satellite"][artifacts.IMAGERY_KINDS[kind]] == expected_url

    bob_db_raw = _fetch_raw_investigation_row(db_file, bob_inv.id)
    assert bob_db_raw is not None
    assert alice_inv.id not in bob_db_raw[7]  # data_json column

    # 3. Both investigations serve valid PNG imagery via API
    client = TestClient(app)
    r_a = client.get(f"/api/spill/{alice_inv.id}/imagery/original")
    r_b = client.get(f"/api/spill/{bob_inv.id}/imagery/original")
    assert r_a.status_code == 200 and r_a.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert r_b.status_code == 200 and r_b.content.startswith(b"\x89PNG\r\n\x1a\n")

    # 4. Independent child process colliding on Alice's UUID retries cleanly with full artifact/row isolation
    child_out = tmp_path / "h04_child.json"
    art_dir = get_settings().artifacts_dir
    child_code = "\n".join(
        [
            "import json, pathlib, sys, uuid",
            f"sys.path.insert(0, {BACKEND_DIR!r})",
            "from app.investigation import orchestrator",
            "from app.persistence import artifacts",
            "orig_uuid4 = orchestrator.uuid.uuid4",
            f"collide_uuid = uuid.UUID({alice_inv.id!r})",
            "fresh_uuid = orig_uuid4()",
            "seq = iter([collide_uuid, collide_uuid, fresh_uuid])",
            "def _c():",
            "    return next(seq, orig_uuid4()) if sys._getframe(1).f_code.co_name == 'run_investigation' else orig_uuid4()",
            "orchestrator.uuid.uuid4 = _c",
            "inv = orchestrator.run_investigation(mode='demo', owner='carol_proc', search_radius_km=77.0)",
            "d = inv.to_dict()",
            f"pathlib.Path({str(child_out)!r}).write_text(json.dumps({{'id': inv.id, 'doc': d}}))",
        ]
    )
    env = os.environ.copy()
    env.update(DATABASE_PATH=db_file, ARTIFACTS_DIR=art_dir, DATABASE_ENABLED="true", ENV_PROVIDER="synthetic")
    proc = subprocess.run([sys.executable, "-c", child_code], env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    child_data = json.loads(child_out.read_text())
    carol_id = child_data["id"]
    assert carol_id not in (alice_inv.id, bob_inv.id)
    assert _fetch_raw_investigation_row(db_file, alice_inv.id) == alice_raw_before
    assert alice_inv.id not in json.dumps(child_data["doc"])
    for kind in ("original", "processed", "overlay"):
        assert child_data["doc"]["satellite"]["imagery_artifacts"][kind]["url"] == f"/api/spill/{carol_id}/imagery/{kind}"
    carol_row = _fetch_raw_investigation_row(db_file, carol_id)
    assert carol_row is not None and alice_inv.id not in carol_row[7]

    # 5. Even if an existing row lacks an `investigation_versions` entry (legacy/pre-6G origin),
    # `insert_only=True` on `run_investigation` MUST collide cleanly and NEVER overwrite it!
    conn_v0 = sqlite3.connect(db_file)
    try:
        conn_v0.execute("DELETE FROM investigation_versions WHERE investigation_id = ?", (alice_inv.id,))
        conn_v0.commit()
    finally:
        conn_v0.close()
    with orchestrator._STORE._lock:
        orchestrator._STORE.pop(alice_inv.id, None)
    dave_uuid = uuid.uuid4()
    seq_v0 = iter([alice_uuid, alice_uuid, dave_uuid])
    monkeypatch.setattr(
        orchestrator.uuid,
        "uuid4",
        lambda: next(seq_v0, orig_uuid4()) if sys._getframe(1).f_code.co_name == "run_investigation" else orig_uuid4(),
    )
    dave_inv = orchestrator.run_investigation(mode="demo", owner="dave_legacy_row", search_radius_km=64.0)
    assert dave_inv.id == str(dave_uuid) and dave_inv.id != alice_inv.id
    assert _fetch_raw_investigation_row(db_file, alice_inv.id) == alice_raw_before


# ---------------------------------------------------------------------------
# 6. H08 & H25 behavior coverage
# ---------------------------------------------------------------------------
def test_cp016i_h08_registry_higher_guard_and_h25_memory_only_collision(monkeypatch):
    # H08: Even when absent from `_STORE`, if `_INV_VERSIONS[id]` is already higher (e.g. 5),
    # monotonic publication must refuse stale v2 and never lower `_INV_VERSIONS`!
    iid_h08 = "h08_higher_guard"
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        orchestrator._INV_VERSIONS[iid_h08] = 5
    stale_v2 = orchestrator.Investigation(
        id=iid_h08, created_at="2026-12-11", mode="demo",
        data_sources={}, satellite={}, environment={}, drift={}, ais_summary={}, candidates=[],
    )
    res_pub = orchestrator._publish_investigation_atomic(iid_h08, stale_v2, 2, require_monotonic=True)
    assert res_pub is None
    assert iid_h08 not in orchestrator._STORE
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        assert orchestrator._INV_VERSIONS[iid_h08] == 5

    # H25: Memory-only mode (`DATABASE_ENABLED=false`) creation collision triggers retry and protects Alice!
    monkeypatch.setenv("DATABASE_ENABLED", "false")
    get_settings.cache_clear()

    orig_uuid4 = orchestrator.uuid.uuid4
    mem_alice = orchestrator.run_investigation(mode="demo", owner="alice_mem", search_radius_km=44.0)
    mem_bob_uuid = orig_uuid4()
    mem_seq = iter([uuid.UUID(mem_alice.id), mem_bob_uuid])
    monkeypatch.setattr(
        orchestrator.uuid,
        "uuid4",
        lambda: next(mem_seq, None) or orig_uuid4() if sys._getframe(1).f_code.co_name == "run_investigation" else orig_uuid4(),
    )
    mem_bob = orchestrator.run_investigation(mode="demo", owner="bob_mem", search_radius_km=88.0)
    assert mem_bob.id == str(mem_bob_uuid) and mem_bob.id != mem_alice.id
    assert orchestrator._STORE[mem_alice.id].owner == "alice_mem"
    assert orchestrator._STORE[mem_alice.id].ais_summary["search_radius_km"] == 44.0
    assert orchestrator._STORE[mem_bob.id].owner == "bob_mem"

    # H25 concurrent in-flight collision: `_STORE` collides AFTER initial ID allocation -> locked check retries cleanly!
    race_uuid = orig_uuid4()
    fresh_race_uuid = orig_uuid4()
    race_seq = iter([race_uuid, fresh_race_uuid])
    monkeypatch.setattr(
        orchestrator.uuid,
        "uuid4",
        lambda: next(race_seq, None) or orig_uuid4() if sys._getframe(1).f_code.co_name == "run_investigation" else orig_uuid4(),
    )
    from collections import OrderedDict
    from contextlib import contextmanager

    orig_acq = orchestrator._acquire_investigation_update_lock
    published_concurrent = {"done": False}

    @contextmanager
    def _acq_and_race(iid: str):
        with orig_acq(iid):
            if iid == str(race_uuid) and not published_concurrent["done"]:
                published_concurrent["done"] = True
                racer = orchestrator.Investigation(
                    id=str(race_uuid), created_at="2026-12-11", mode="demo",
                    data_sources={}, satellite={}, environment={}, drift={},
                    ais_summary={"search_radius_km": 33.0}, candidates=[], owner="racer_mem",
                )
                with orchestrator._STORE._lock:
                    OrderedDict.__setitem__(orchestrator._STORE, str(race_uuid), racer)
            yield

    monkeypatch.setattr(orchestrator, "_acquire_investigation_update_lock", _acq_and_race)
    mem_carol = orchestrator.run_investigation(mode="demo", owner="carol_mem", search_radius_km=99.0)
    assert published_concurrent["done"] is True
    assert mem_carol.id == str(fresh_race_uuid) and mem_carol.id != str(race_uuid)
    assert orchestrator._STORE[str(race_uuid)].owner == "racer_mem"
    assert orchestrator._STORE[mem_carol.id].owner == "carol_mem"
    if isinstance(mem_carol.satellite.get("imagery_artifacts"), dict):
        assert mem_carol.satellite["imagery_artifacts"]["original"]["url"] == f"/api/spill/{mem_carol.id}/imagery/original"
