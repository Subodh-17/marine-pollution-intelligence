"""
CP-01.6K Phase 1 — Close CP-01.6J Outer Post-COMMIT Test and Recovery Gaps.

Exercises real end-to-end `save_investigation` wrap-and-raise recovery (without
relying solely on internal-helper injection), exact CP-01.6I mutant killing,
DB reload recovery after first cache publication failure, wrong-ID metadata
rejection, heartbeat live-owner filtering, compaction lease-release fallback,
and read-only legacy availability status.
"""
from __future__ import annotations

import base64
import getpass
import inspect
import io
import os
import re
import sqlite3
import stat
import subprocess
import sys
import textwrap
import threading

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import get_settings
from app.investigation import orchestrator
from app.main import app
from app.persistence import artifacts, compact_artifacts, db as pdb


@pytest.fixture(autouse=True)
def _isolated_phase1_env(tmp_path, monkeypatch):
    art_dir = str(tmp_path / "p1_artifacts")
    db_file = str(tmp_path / "p1.db")
    monkeypatch.setenv("ARTIFACTS_DIR", art_dir)
    monkeypatch.setenv("DATABASE_PATH", db_file)
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_MANDATORY", "false")
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("ENV_PROVIDER", "synthetic")
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.reset_persistence_cleanup_metrics()
    pdb.init_db()
    orchestrator._STORE.clear()
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        orchestrator._INV_VERSIONS.clear()
    with artifacts._LEASE_RENEWAL_THREADS_LOCK:
        artifacts._LEASE_RENEWAL_REGISTRY.clear()
    with artifacts._LEASE_LOCK:
        artifacts._INFLIGHT_LEASES.clear()
        artifacts._OWNER_LOCK_HANDLES.clear()
    artifacts.reset_lock_metrics()
    artifacts.invalidate_artifact_health_cache()
    yield art_dir, db_file
    orchestrator._STORE.clear()
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        orchestrator._INV_VERSIONS.clear()
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.reset_persistence_cleanup_metrics()
    artifacts.invalidate_artifact_health_cache()


def _valid_png_data_uri(seed: int = 5) -> str:
    buf = io.BytesIO()
    img = Image.new("L", (24, 24), color=(seed * 41) % 255)
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _set_readonly(path: str, readonly: bool) -> None:
    if os.name == "nt":
        user = getpass.getuser()
        if readonly:
            os.chmod(path, stat.S_IREAD)
            subprocess.run(
                ["icacls", path, "/deny", f"{user}:(W,D,WD,AD,WEA,WA)"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            subprocess.run(
                ["icacls", path, "/remove:d", user],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    else:
        os.chmod(path, (stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH) if readonly else 0o644)


# ---------------------------------------------------------------------------
# 1. Creation outer recovery: real save_investigation commits, then raises
# ---------------------------------------------------------------------------
def test_cp016k_creation_real_save_commits_then_raises_reconciles_and_no_duplicates():
    client = TestClient(app)
    real_save = pdb.save_investigation

    def _create_with_retry_on_5xx():
        resp = client.post("/api/spill/detect", params={"mode": "demo"})
        if resp.status_code >= 500:
            resp = client.post("/api/spill/detect", params={"mode": "demo"})
        return resp

    # Case A: Real `save_investigation` commits to SQLite and THEN raises ordinary Exception
    committed_ids_a: list[str] = []

    def _commit_then_raise_a(inv, **kw):
        ok = real_save(inv, **kw)
        assert ok is True
        committed_ids_a.append(inv.id)
        assert pdb.load_investigation(inv.id) is not None
        raise RuntimeError("outer post-commit failure after real save_investigation")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pdb, "save_investigation", _commit_then_raise_a)
        r_a = _create_with_retry_on_5xx()

    assert r_a.status_code == 200, r_a.text
    body_a = r_a.json()
    assert len(committed_ids_a) == 1
    inv_id_a = committed_ids_a[0]
    assert body_a["id"] == inv_id_a
    assert body_a["persisted"] is True
    assert not body_a.get("cache_reconciliation_incomplete", False)
    assert pdb.get_investigation_db_version(inv_id_a) == 1
    assert inv_id_a in orchestrator._STORE
    assert orchestrator._STORE[inv_id_a]._version == 1
    assert len(pdb.list_investigations()) == 1

    # Case B: Real `save_investigation` commits then raises AND `_publish_investigation_atomic` also fails
    # -> HTTP 200 with persistence metadata & cache-reconciliation warning, zero duplicate creation
    committed_ids_b: list[str] = []

    def _commit_then_raise_b(inv, **kw):
        ok = real_save(inv, **kw)
        assert ok is True
        committed_ids_b.append(inv.id)
        raise RuntimeError("outer post-commit tail exception")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pdb, "save_investigation", _commit_then_raise_b)
        mp.setattr(
            orchestrator,
            "_publish_investigation_atomic",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("cache store outage")),
        )
        r_b = _create_with_retry_on_5xx()

    assert r_b.status_code == 200, r_b.text
    body_b = r_b.json()
    assert len(committed_ids_b) == 1
    inv_id_b = committed_ids_b[0]
    assert body_b["id"] == inv_id_b
    assert body_b["persisted"] is True
    assert body_b.get("cache_reconciliation_incomplete") is True
    assert "cache reconciliation was incomplete" in (body_b.get("persistence_warning") or "")
    assert pdb.get_investigation_db_version(inv_id_b) == 1
    assert len(pdb.list_investigations()) == 2
    assert inv_id_b not in orchestrator._STORE

    # Once store fault clears, lookup reconciles `_STORE` cleanly from DB
    loaded = orchestrator.get_investigation(inv_id_b)
    assert loaded is not None and loaded._version == 1 and inv_id_b in orchestrator._STORE


# ---------------------------------------------------------------------------
# 2. Update outer recovery: real save commits then raises + kill 6I mutant
# ---------------------------------------------------------------------------
def _real_update_save_then_raise_scenario(commit_fn):
    inv = orchestrator.run_investigation(mode="demo", owner="upd_recovery_owner")
    inv_id = inv.id
    snap, tok = orchestrator.checkout_investigation_for_update(inv)
    snap.ais_summary["search_radius_km"] = 84.5
    real_save = pdb.save_investigation

    def _save_commits_then_raises(cand):
        ok = real_save(cand)
        assert ok is True
        assert pdb.get_investigation_db_version(inv_id) == 2
        raise RuntimeError("post-commit tail exception during real save")

    res = commit_fn(inv_id, tok, snap, save_fn=_save_commits_then_raises)
    assert res["ok"] is True
    assert res["persisted"] is True
    assert res["persistence_status"] == "PERSISTED"
    assert pdb.get_investigation_db_version(inv_id) == 2
    db_row = pdb.load_investigation(inv_id)
    assert db_row["ais_summary"]["search_radius_km"] == 84.5
    assert orchestrator._STORE[inv_id]._version == 2
    assert orchestrator._STORE[inv_id].ais_summary["search_radius_km"] == 84.5


def test_cp016k_update_real_save_commits_then_raises_converges_via_api_and_kills_6i_mutant():
    client = TestClient(app)
    inv_id = client.post("/api/spill/detect", params={"mode": "demo"}).json()["id"]
    real_save = pdb.save_investigation

    def _upd_save_commits_then_raises(inv, **kw):
        ok = real_save(inv, **kw)
        assert ok is True
        assert pdb.get_investigation_db_version(inv_id) == 2
        raise RuntimeError("outer update tail error after real commit")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pdb, "save_investigation", _upd_save_commits_then_raises)
        r = client.post(
            "/api/ais/analyze",
            params={"investigation_id": inv_id, "search_radius_km": 91.25, "time_window_hours": 14.0},
        )

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["persisted"] is True
    assert body["persistence_status"] == "PERSISTED"
    assert pdb.get_investigation_db_version(inv_id) == 2
    assert pdb.load_investigation(inv_id)["ais_summary"]["search_radius_km"] == 91.25
    assert orchestrator._STORE[inv_id]._version == 2
    assert orchestrator._STORE[inv_id].ais_summary["search_radius_km"] == 91.25
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        assert orchestrator._INV_VERSIONS[inv_id] == 2

    # Direct orchestrator scenario passes cleanly
    _real_update_save_then_raise_scenario(orchestrator.commit_investigation_update)

    # Exact CP-01.6I outer re-raise mutant MUST fail `_real_update_save_then_raise_scenario`!
    src = textwrap.dedent(inspect.getsource(orchestrator.commit_investigation_update))
    mutated_src, n_sub = re.subn(
        r"except Exception:\n\s+is_committed, save_meta = _extract_committed_meta\(saved or committed_in_db, inv_id\)\n"
        r"\s+if not is_committed:\n\s+raise\n\s+saved = True\n\s+committed_in_db = True",
        "except Exception:\n            raise",
        src,
        count=1,
    )
    assert n_sub == 1, "Expected CP-01.6J outer recovery block in commit_investigation_update"
    ns = dict(vars(orchestrator))
    exec(compile(mutated_src, "<cp016i_mutant>", "exec"), ns)
    mutant_commit = ns["commit_investigation_update"]

    with pytest.raises(RuntimeError, match="post-commit tail exception during real save"):
        _real_update_save_then_raise_scenario(mutant_commit)


# ---------------------------------------------------------------------------
# 3. Remaining CP-01.6K Phase 1 recovery tests
# ---------------------------------------------------------------------------
def test_cp016k_db_reload_recovery_after_failed_first_cache_publication():
    real_save = pdb.save_investigation
    inv = orchestrator.run_investigation(mode="demo", owner="reload_owner")
    inv_id = inv.id

    # Modify persisted DB state during real save so we prove recovery reloaded from DB
    def _save_with_db_canonical_field(cand):
        ok = real_save(cand)
        assert ok is True
        with pdb._connect() as conn:
            row = pdb.load_investigation(inv_id)
            row["ais_summary"]["recovery_marker"] = "from_authoritative_db"
            import json
            conn.execute(
                "UPDATE investigations SET data_json = ? WHERE id = ?",
                (json.dumps(row, default=str), inv_id),
            )
        return True

    orig_pub = orchestrator._publish_investigation_atomic
    pub_attempts = {"n": 0}

    def _fail_first_pub(iid, cand, ver, **kw):
        pub_attempts["n"] += 1
        if pub_attempts["n"] == 1:
            raise RuntimeError("first publish aborted")
        return orig_pub(iid, cand, ver, **kw)

    snap, tok = orchestrator.checkout_investigation_for_update(inv)
    snap.ais_summary["search_radius_km"] = 67.0
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(orchestrator, "_publish_investigation_atomic", _fail_first_pub)
        res = orchestrator.commit_investigation_update(
            inv_id, tok, snap, save_fn=_save_with_db_canonical_field
        )

    assert res["ok"] is True and res["persisted"] is True
    assert res["cache_reconciliation_incomplete"] is False
    assert any("post_commit_cache_publication_failed" in w for w in res["cleanup_warnings"])
    assert pub_attempts["n"] == 2
    assert orchestrator._STORE[inv_id]._version == 2
    assert orchestrator._STORE[inv_id].ais_summary.get("recovery_marker") == "from_authoritative_db"


def test_cp016k_metadata_for_different_investigation_id_is_rejected():
    pdb._LAST_SAVE_RESULT.set(
        {
            "investigation_id": "other-investigation-id",
            "committed": True,
            "persisted": True,
            "status": "PERSISTED",
            "new_version": 9,
        }
    )
    committed, meta = orchestrator._extract_committed_meta(False, "target-investigation-id")
    assert committed is False
    assert meta is None


def test_cp016k_heartbeat_live_owner_filtering_drops_unowned_and_renews_live():
    art_dir = get_settings().artifacts_dir
    png = base64.b64decode(_valid_png_data_uri().split(",", 1)[1])
    meta = artifacts.store_png_bytes(png, art_dir)
    live_lid = artifacts.acquire_artifact_lease([meta["sha256"]], art_dir, ttl_seconds=1.5, auto_renew=False)
    assert live_lid is not None

    unowned_lid = "phantom-unowned-lease-id"
    renewed_lids: list[str] = []

    def _fake_renew(lid, rdir=None, *, ttl_seconds=None, _require_live_owner=False):
        assert _require_live_owner is True
        renewed_lids.append(lid)
        artifacts._LEASE_RENEWAL_STOP.set()
        return True

    with artifacts._LEASE_RENEWAL_THREADS_LOCK:
        artifacts._LEASE_RENEWAL_STOP.clear()
        artifacts._LEASE_RENEWAL_REGISTRY.clear()
        artifacts._LEASE_RENEWAL_REGISTRY[unowned_lid] = (art_dir, 1.0, 0.0)
        artifacts._LEASE_RENEWAL_REGISTRY[live_lid] = (art_dir, 1.5, 0.0)

    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(artifacts, "renew_artifact_lease", _fake_renew)
            artifacts._LEASE_RENEWAL_WAKE.set()
            artifacts._lease_heartbeat_loop()

        assert unowned_lid not in renewed_lids
        assert live_lid in renewed_lids
        with artifacts._LEASE_RENEWAL_THREADS_LOCK:
            assert unowned_lid not in artifacts._LEASE_RENEWAL_REGISTRY
    finally:
        artifacts._LEASE_RENEWAL_STOP.clear()
        artifacts._LEASE_RENEWAL_REGISTRY.clear()
        artifacts.release_artifact_lease(live_lid, art_dir)


def test_cp016k_compaction_lease_release_fallback(tmp_path):
    db_file = str(tmp_path / "compact_fallback.db")
    art_dir = str(tmp_path / "compact_art")
    with sqlite3.connect(db_file) as conn:
        conn.executescript(pdb._SCHEMA)
        payload = {
            "id": "comp_row_1",
            "created_at": "2026-12-11T10:00:00",
            "mode": "demo",
            "satellite": {
                "original_image": _valid_png_data_uri(3),
                "processed_image": _valid_png_data_uri(4),
                "detection_overlay": _valid_png_data_uri(5),
            },
            "candidates": [],
        }
        import json
        conn.execute(
            "INSERT INTO investigations (id, created_at, mode, owner, detector_provenance, processing_time_ms, candidate_count, data_json, attribution_status) "
            "VALUES (?, ?, 'demo', 'anonymous', 'CLASSICAL', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            ("comp_row_1", "2026-12-11T10:00:00", json.dumps(payload)),
        )
        conn.commit()

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            compact_artifacts,
            "release_artifact_lease",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError("simulated compaction lease release error")),
        )
        res = compact_artifacts.compact_database_imagery(
            db_file,
            art_dir,
            dry_run=False,
            vacuum=False,
            backup=False,
            allow_custom_artifacts_dir=True,
        )

    assert res["committed"] is True
    assert res["rows_compacted"] == 1
    assert res["cleanup_incomplete"] is True
    assert any("Post-commit lease release failed" in w for w in res["cleanup_warnings"])
    assert artifacts._OWNER_LOCK_HANDLES == {}
    with artifacts._LEASE_LOCK:
        assert artifacts._INFLIGHT_LEASES == {}
    with artifacts._LEASE_RENEWAL_THREADS_LOCK:
        assert artifacts._LEASE_RENEWAL_REGISTRY == {}


def test_cp016k_readonly_legacy_save_returns_unavailable_status(tmp_path, monkeypatch):
    import pathlib

    ro_db = tmp_path / "readonly_legacy.db"
    monkeypatch.setenv("DATABASE_PATH", str(ro_db))
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_MANDATORY", "false")
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.init_db()

    inv = orchestrator.run_investigation(mode="demo", owner="ro_owner")
    assert pdb.load_investigation(inv.id) is not None

    def _ro_connect():
        uri = pathlib.Path(ro_db).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
        conn.row_factory = sqlite3.Row

        class _Ctx:
            def __enter__(self):
                return conn

            def __exit__(self, *args):
                conn.close()
                return False

        return _Ctx()

    monkeypatch.setattr(pdb, "_connect", _ro_connect)

    # Legacy save path (`expected_version=None`) must classify readonly as UNAVAILABLE
    inv.ais_summary["search_radius_km"] = 123.0
    ok = pdb.save_investigation(inv)
    assert ok is False
    last = pdb.get_last_save_result()
    assert last is not None
    assert last["committed"] is False
    assert last["persisted"] is False
    assert last["status"] == "UNAVAILABLE"
    assert last["reason"] == "database_readonly"

    # Versioned update (`commit_investigation_update`) also surfaces 503 UNAVAILABLE
    snap, tok = orchestrator.checkout_investigation_for_update(inv)
    snap.ais_summary["search_radius_km"] = 124.0
    upd_res = orchestrator.commit_investigation_update(
        inv.id, tok, snap, save_fn=lambda c: pdb.save_investigation(c)
    )
    assert upd_res["ok"] is False
    assert upd_res["status_code"] == 503
    assert upd_res["persistence_status"] == "UNAVAILABLE"
    assert upd_res["reason"] == "database_readonly"
