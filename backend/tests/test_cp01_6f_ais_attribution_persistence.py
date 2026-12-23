"""
CP-01.6F — AIS/Attribution Persistence Consistency and Commit Semantics Tests:
  - Test A: `/api/ais/analyze` persistence failure preserves `_STORE` & DB, fails explicitly
  - Test B: `/api/attribution/analyze` (gated & normal) persistence failure preserves `_STORE` & DB
  - Test C: Candidate updates only publish into `_STORE` strictly AFTER `save_investigation()` commits
  - Test D: Deterministic barrier concurrency prevents stale candidates overwriting newer commits
  - Test E: Post-COMMIT `_bump_db_write_seq()` failure still returns `True`, keeps pruning safe & observable
  - Test F: Other post-COMMIT exceptions (cache invalidation, release, logging, prune, close) preserve `True`
  - Test G: Pre-COMMIT integrity / DB failures never publish and never mask original exceptions
"""
from __future__ import annotations

import copy
import hashlib
import io
import os
import sqlite3
import sys
import threading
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
def _isolated_cp016f_env(monkeypatch, tmp_path):
    art_dir = str(tmp_path / "artifacts")
    db_file = str(tmp_path / "cp016f.db")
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
    pdb.init_db()
    orchestrator._STORE.clear()
    artifacts.reset_lock_metrics()
    artifacts.invalidate_artifact_health_cache()
    yield art_dir, db_file
    orchestrator._STORE.clear()
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    artifacts.invalidate_artifact_health_cache()


def _seed_demo_via_api(client: TestClient) -> dict:
    resp = client.post("/api/spill/detect", params={"mode": "demo"})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _seed_gated_investigation_with_stale_candidate(inv_id: str = "cp016f_gated_inv") -> orchestrator.Investigation:
    from datetime import datetime, timezone
    from app.scoring.attribution import VesselCandidate

    now_iso = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    stale = VesselCandidate(
        mmsi="999888777",
        vessel_name="MV SENTINEL STALE",
        vessel_type="Cargo",
        imo="9998887",
        min_distance_km=1.2,
        closest_approach_time=now_iso,
        time_delta_hours=0.5,
        final_score=88.5,
        breakdown=[],
        behavior_flags=[],
        evidence_summary=["Sentinel pre-existing candidate"],
        trajectory_points=[{"lat": 19.0, "lon": 71.0, "timestamp": now_iso}],
    )
    inv = orchestrator.Investigation(
        id=inv_id,
        created_at=now_iso,
        mode="demo",
        data_sources={
            "satellite": "test",
            "ais": "test",
            "environment": "test",
            "detection_method": "CLASSICAL",
            "drift_method": "test",
            "attribution_method": "test",
        },
        satellite={
            "geometry": {"area_px": 500, "area_km2": 0.5, "centroid_lat": 19.0, "centroid_lon": 71.0},
            "attribution_gating": {
                "gated": True,
                "status": "ABSTAINED_LOOKALIKE",
                "reason": "Lookalike detected; vessel attribution withheld.",
                "oil_status": "LOOKALIKE",
                "mask_area_px": 500,
            },
            "attribution_status": "ABSTAINED_LOOKALIKE",
        },
        environment={},
        drift={
            "probable_origin": {"lat": 19.0, "lon": 71.0, "timestamp": now_iso},
            "observed": {"lat": 19.0, "lon": 71.0, "timestamp": now_iso},
        },
        ais_summary={"search_radius_km": 50.0, "time_window_hours": 12.0, "attribution_gated": True},
        candidates=[stale],
        persisted=True,
    )
    assert pdb.save_investigation(inv) is True
    orchestrator._STORE[inv_id] = inv
    return inv


# ---------------------------------------------------------------------------
# Test A — `/api/ais/analyze` persistence failure
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("mandatory", [False, True])
def test_cp016f_test_a_ais_analyze_persistence_failure(monkeypatch, mandatory):
    client = TestClient(app)
    inv_dict = _seed_demo_via_api(client)
    inv_id = inv_dict["id"]

    orig_store_dict = copy.deepcopy(orchestrator._STORE[inv_id].to_dict())
    orig_db_dict = copy.deepcopy(pdb.load_investigation(inv_id))
    assert orig_store_dict["ais_summary"]["search_radius_km"] == 50.0

    monkeypatch.setenv("DATABASE_MANDATORY", "true" if mandatory else "false")
    get_settings.cache_clear()

    save_calls = {"n": 0}

    def fail_save(inv_obj):
        save_calls["n"] += 1
        return False

    monkeypatch.setattr(pdb, "save_investigation", fail_save)

    resp = client.post(
        "/api/ais/analyze",
        params={"investigation_id": inv_id, "search_radius_km": 150.0, "time_window_hours": 25.0},
    )

    assert save_calls["n"] == 1
    assert resp.status_code >= 500, f"Failed save must not return 200 OK: got {resp.status_code} {resp.text}"
    body = resp.json()
    assert body.get("persisted") is False
    if mandatory:
        assert "Mandatory persistence failed" in body["detail"]

    # Both `_STORE` and DB must still hold exact pre-failure state!
    assert orchestrator._STORE[inv_id].to_dict()["ais_summary"] == orig_store_dict["ais_summary"]
    assert orchestrator._STORE[inv_id].to_dict()["candidates"] == orig_store_dict["candidates"]
    assert pdb.load_investigation(inv_id) == orig_db_dict

    # Subsequent reads reflect the unchanged committed state
    refetched = client.get(f"/api/spill/{inv_id}").json()
    assert refetched["ais_summary"]["search_radius_km"] == 50.0
    assert refetched["candidates"] == orig_store_dict["candidates"]


# ---------------------------------------------------------------------------
# Test B — `/api/attribution/analyze` & gated path persistence failure
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("mandatory", [False, True])
def test_cp016f_test_b_attribution_analyze_persistence_failure(monkeypatch, mandatory):
    client = TestClient(app)
    inv_dict = _seed_demo_via_api(client)
    inv_id = inv_dict["id"]

    orig_store_dict = copy.deepcopy(orchestrator._STORE[inv_id].to_dict())
    orig_db_dict = copy.deepcopy(pdb.load_investigation(inv_id))

    monkeypatch.setenv("DATABASE_MANDATORY", "true" if mandatory else "false")
    get_settings.cache_clear()

    skewed = {
        "spatial_proximity": 0,
        "temporal_correlation": 0,
        "trajectory_consistency": 0,
        "heading_consistency": 0,
        "speed_consistency": 0,
        "behavioural_anomalies": 100,
        "ais_continuity": 0,
        "data_completeness": 0,
    }
    monkeypatch.setattr(pdb, "save_investigation", lambda inv_obj: False)

    resp = client.post(f"/api/attribution/analyze?investigation_id={inv_id}", json=skewed)
    assert resp.status_code >= 500, f"Failed save must not return 200 OK: got {resp.status_code} {resp.text}"
    body = resp.json()
    assert body.get("persisted") is False
    if mandatory:
        assert "Mandatory persistence failed" in body["detail"]

    assert orchestrator._STORE[inv_id].to_dict()["candidates"] == orig_store_dict["candidates"]
    assert pdb.load_investigation(inv_id) == orig_db_dict


@pytest.mark.parametrize("mandatory", [False, True])
def test_cp016f_test_b_gated_attribution_persistence_failure(monkeypatch, mandatory):
    inv = _seed_gated_investigation_with_stale_candidate()
    inv_id = inv.id
    orig_store_dict = copy.deepcopy(orchestrator._STORE[inv_id].to_dict())
    orig_db_dict = copy.deepcopy(pdb.load_investigation(inv_id))

    monkeypatch.setenv("DATABASE_MANDATORY", "true" if mandatory else "false")
    get_settings.cache_clear()
    monkeypatch.setattr(pdb, "save_investigation", lambda inv_obj: False)

    client = TestClient(app)
    resp = client.post(
        f"/api/attribution/analyze?investigation_id={inv_id}",
        json={"spatial_proximity": 60, "temporal_correlation": 40},
    )
    assert resp.status_code >= 500, f"Failed gated save must not return 200 OK: got {resp.status_code} {resp.text}"
    assert resp.json().get("persisted") is False

    # Neither `_STORE` nor DB purged the pre-existing state when save failed
    assert len(orchestrator._STORE[inv_id].candidates) == 1
    assert orchestrator._STORE[inv_id].to_dict()["candidates"] == orig_store_dict["candidates"]
    assert pdb.load_investigation(inv_id) == orig_db_dict


def test_cp016f_validation_failure_leaves_state_unchanged(monkeypatch):
    client = TestClient(app)
    inv_dict = _seed_demo_via_api(client)
    inv_id = inv_dict["id"]
    orig_candidates = copy.deepcopy(orchestrator._STORE[inv_id].to_dict()["candidates"])
    orig_db = copy.deepcopy(pdb.load_investigation(inv_id))

    save_called = {"n": 0}
    orig_save = pdb.save_investigation
    monkeypatch.setattr(pdb, "save_investigation", lambda *a, **kw: save_called.__setitem__("n", save_called["n"] + 1) or orig_save(*a, **kw))

    for bad_weights in (
        {"not_a_component": 10},
        {"spatial_proximity": -1},
        {"spatial_proximity": True},
        {"spatial_proximity": 0, "temporal_correlation": 0, "trajectory_consistency": 0, "heading_consistency": 0, "speed_consistency": 0, "behavioural_anomalies": 0, "ais_continuity": 0, "data_completeness": 0},
    ):
        r = client.post(f"/api/attribution/analyze?investigation_id={inv_id}", json=bad_weights)
        assert r.status_code == 400
    assert save_called["n"] == 0
    assert orchestrator._STORE[inv_id].to_dict()["candidates"] == orig_candidates
    assert pdb.load_investigation(inv_id) == orig_db


# ---------------------------------------------------------------------------
# Optional persistence distinction (disabled vs unavailable vs integrity)
# ---------------------------------------------------------------------------
def test_cp016f_optional_persistence_distinguished(monkeypatch):
    client = TestClient(app)
    inv_dict = _seed_demo_via_api(client)
    inv_id = inv_dict["id"]
    art_dir = get_settings().artifacts_dir

    # 1. Intentionally disabled memory-only mode (`DATABASE_ENABLED=false`, `DATABASE_MANDATORY=false`)
    monkeypatch.setenv("DATABASE_ENABLED", "false")
    monkeypatch.setenv("DATABASE_MANDATORY", "false")
    get_settings.cache_clear()

    r_mem = client.post("/api/ais/analyze", params={"investigation_id": inv_id, "search_radius_km": 90.0})
    assert r_mem.status_code == 200
    body_mem = r_mem.json()
    assert body_mem["persisted"] is False
    assert body_mem["persistence_mode"] == "memory_only"
    assert body_mem["persistence_status"] == "DISABLED"
    assert orchestrator._STORE[inv_id].ais_summary["search_radius_km"] == 90.0
    assert orchestrator._STORE[inv_id].persisted is False

    # 2. `DATABASE_ENABLED=false` + `DATABASE_MANDATORY=true` -> 503 failure, memory preserved
    monkeypatch.setenv("DATABASE_MANDATORY", "true")
    get_settings.cache_clear()
    r_disabled_mand = client.post("/api/ais/analyze", params={"investigation_id": inv_id, "search_radius_km": 110.0})
    assert r_disabled_mand.status_code == 503
    assert r_disabled_mand.json()["persisted"] is False
    assert orchestrator._STORE[inv_id].ais_summary["search_radius_km"] == 90.0

    # 3. Restore DB enabled and delete an artifact blob so save is rejected for missing/corrupt imagery
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_MANDATORY", "false")
    get_settings.cache_clear()

    # Re-persist state first with healthy artifacts
    r_ok = client.post("/api/ais/analyze", params={"investigation_id": inv_id, "search_radius_km": 75.0})
    assert r_ok.status_code == 200
    assert r_ok.json()["persisted"] is True

    # Delete original artifact blob from disk to trigger integrity failure on re-save
    orig_sha = orchestrator._STORE[inv_id].satellite["imagery_artifacts"]["original"]["sha256"]
    os.remove(artifacts._blob_path(orig_sha, art_dir))

    r_corrupt = client.post("/api/ais/analyze", params={"investigation_id": inv_id, "search_radius_km": 135.0})
    assert r_corrupt.status_code == 500
    body_corrupt = r_corrupt.json()
    assert body_corrupt["persisted"] is False
    assert body_corrupt["persistence_status"] == "INTEGRITY_ERROR"
    assert orchestrator._STORE[inv_id].ais_summary["search_radius_km"] == 75.0


# ---------------------------------------------------------------------------
# Test C — Successful persistence updates `_STORE` ONLY AFTER commit
# ---------------------------------------------------------------------------
def test_cp016f_test_c_store_updated_only_after_save_commit(monkeypatch):
    client = TestClient(app)
    inv_dict = _seed_demo_via_api(client)
    inv_id = inv_dict["id"]

    observed_during_save: dict = {}
    orig_save = pdb.save_investigation

    def spy_save(candidate):
        # At the exact moment `save_investigation()` begins, `_STORE[inv_id]` MUST STILL have old radius=50.0!
        current = orchestrator._STORE[inv_id]
        observed_during_save["store_radius_before_commit"] = current.ais_summary["search_radius_km"]
        observed_during_save["is_different_object"] = (candidate is not current)
        return orig_save(candidate)

    monkeypatch.setattr(pdb, "save_investigation", spy_save)
    r = client.post("/api/ais/analyze", params={"investigation_id": inv_id, "search_radius_km": 150.0, "time_window_hours": 24.0})
    assert r.status_code == 200
    body = r.json()
    assert body["persisted"] is True
    assert observed_during_save["store_radius_before_commit"] == 50.0
    assert observed_during_save["is_different_object"] is True

    # After response, `_STORE` and DB both hold the new candidate
    assert orchestrator._STORE[inv_id].ais_summary["search_radius_km"] == 150.0
    assert pdb.load_investigation(inv_id)["ais_summary"]["search_radius_km"] == 150.0
    assert orchestrator._STORE[inv_id].to_dict()["candidates"] == body["candidates"]
    assert pdb.load_investigation(inv_id)["candidates"] == body["candidates"]

    # Also verify `/api/attribution/analyze` (non-gated) publishes strictly AFTER commit
    attr_observed: dict = {}

    def spy_attr_save(candidate):
        current = orchestrator._STORE[inv_id]
        attr_observed["is_different_object"] = (candidate is not current)
        attr_observed["store_before_commit_top_score"] = current.candidates[0].to_dict()["final_score"]
        return orig_save(candidate)

    monkeypatch.setattr(pdb, "save_investigation", spy_attr_save)
    r_attr = client.post(
        f"/api/attribution/analyze?investigation_id={inv_id}",
        json={
            "spatial_proximity": 0,
            "temporal_correlation": 0,
            "trajectory_consistency": 0,
            "heading_consistency": 0,
            "speed_consistency": 0,
            "behavioural_anomalies": 100,
            "ais_continuity": 0,
            "data_completeness": 0,
        },
    )
    assert r_attr.status_code == 200
    assert r_attr.json()["persisted"] is True
    assert attr_observed["is_different_object"] is True
    assert attr_observed["store_before_commit_top_score"] == body["candidates"][0]["final_score"]
    assert orchestrator._STORE[inv_id].to_dict()["candidates"] == r_attr.json()["candidates"]
    assert pdb.load_investigation(inv_id)["candidates"] == r_attr.json()["candidates"]


# ---------------------------------------------------------------------------
# Test D — Deterministic concurrency test (stale candidate never overwrites newer)
# ---------------------------------------------------------------------------
def test_cp016f_test_d_concurrent_ais_updates_prevent_stale_overwrite(monkeypatch):
    client = TestClient(app)
    inv_dict = _seed_demo_via_api(client)
    inv_id = inv_dict["id"]

    from app.ais import pipeline as ais_pipeline

    barrier = threading.Barrier(2, timeout=10.0)
    orig_reconstruct = ais_pipeline.reconstruct_trajectories

    def synced_reconstruct(*args, **kwargs):
        barrier.wait()
        return orig_reconstruct(*args, **kwargs)

    monkeypatch.setattr(ais_pipeline, "reconstruct_trajectories", synced_reconstruct)

    results: list[tuple[float, int, dict]] = []
    errors: list[BaseException] = []

    def worker(radius: float):
        try:
            with TestClient(app) as local_client:
                resp = local_client.post(
                    "/api/ais/analyze",
                    params={"investigation_id": inv_id, "search_radius_km": radius, "time_window_hours": 20.0},
                )
                results.append((radius, resp.status_code, resp.json()))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=(30.0,))
    t2 = threading.Thread(target=worker, args=(160.0,))
    t1.start()
    t2.start()
    t1.join(timeout=15.0)
    t2.join(timeout=15.0)

    assert errors == [], errors
    assert len(results) == 2

    winners = [item for item in results if item[1] == 200]
    conflicts = [item for item in results if item[1] == 409]
    assert len(winners) == 1, f"Expected 1 winner + 1 conflict, got {results}"
    assert len(conflicts) == 1, f"Expected 1 winner + 1 conflict, got {results}"

    win_radius, _, win_body = winners[0]
    _lose_radius, _, lose_body = conflicts[0]
    assert win_body["persisted"] is True
    assert lose_body["persisted"] is False
    assert lose_body.get("conflict") is True

    # Memory and DB MUST agree with the winner (stale candidate never overwrote winner)
    mem_state = orchestrator._STORE[inv_id].to_dict()
    db_state = pdb.load_investigation(inv_id)
    assert mem_state["ais_summary"]["search_radius_km"] == win_radius
    assert db_state["ais_summary"]["search_radius_km"] == win_radius
    assert mem_state["candidates"] == win_body["candidates"]
    assert db_state["candidates"] == win_body["candidates"]


def test_cp016f_test_d2_concurrent_attribution_updates_prevent_stale_overwrite(monkeypatch):
    client = TestClient(app)
    inv_dict = _seed_demo_via_api(client)
    inv_id = inv_dict["id"]

    from app.ais import pipeline as ais_pipeline

    barrier = threading.Barrier(2, timeout=10.0)
    orig_reconstruct = ais_pipeline.reconstruct_trajectories

    def synced_reconstruct(*args, **kwargs):
        barrier.wait()
        return orig_reconstruct(*args, **kwargs)

    monkeypatch.setattr(ais_pipeline, "reconstruct_trajectories", synced_reconstruct)

    weights_a = {
        "spatial_proximity": 100, "temporal_correlation": 0, "trajectory_consistency": 0,
        "heading_consistency": 0, "speed_consistency": 0, "behavioural_anomalies": 0,
        "ais_continuity": 0, "data_completeness": 0,
    }
    weights_b = {
        "spatial_proximity": 0, "temporal_correlation": 0, "trajectory_consistency": 0,
        "heading_consistency": 0, "speed_consistency": 0, "behavioural_anomalies": 100,
        "ais_continuity": 0, "data_completeness": 0,
    }

    results: list[tuple[str, int, dict]] = []
    errors: list[BaseException] = []

    def worker(label: str, w: dict):
        try:
            with TestClient(app) as local_client:
                resp = local_client.post(f"/api/attribution/analyze?investigation_id={inv_id}", json=w)
                results.append((label, resp.status_code, resp.json()))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=("A", weights_a))
    t2 = threading.Thread(target=worker, args=("B", weights_b))
    t1.start()
    t2.start()
    t1.join(timeout=15.0)
    t2.join(timeout=15.0)

    assert errors == [], errors
    winners = [item for item in results if item[1] == 200]
    conflicts = [item for item in results if item[1] == 409]
    assert len(winners) == 1 and len(conflicts) == 1, results
    _, _, win_body = winners[0]
    _, _, lose_body = conflicts[0]
    assert win_body["persisted"] is True
    assert lose_body["persisted"] is False
    assert lose_body.get("conflict") is True
    assert orchestrator._STORE[inv_id].to_dict()["candidates"] == win_body["candidates"]
    assert pdb.load_investigation(inv_id)["candidates"] == win_body["candidates"]


# ---------------------------------------------------------------------------
# Test E — Post-COMMIT `_bump_db_write_seq()` failure keeps committed=True & pruning safe
# ---------------------------------------------------------------------------
def test_cp016f_test_e_post_commit_write_seq_failure(monkeypatch):
    art_dir = get_settings().artifacts_dir
    png = _png_bytes(1601)
    uri_sha = hashlib.sha256(png).hexdigest()
    import base64
    uri = "data:image/png;base64," + base64.b64encode(png).decode("ascii")

    class _Inv:
        id = "cp016f_seq_fail"
        owner = "anonymous"

        def to_dict(self):
            return {
                "id": self.id,
                "created_at": "2026-12-11T00:00:00",
                "mode": "demo",
                "candidates": [],
                "satellite": {"original_image": uri, "detector_provenance": "CLASSICAL"},
            }

    # Force `_bump_db_write_seq()` to raise AFTER COMMIT!
    monkeypatch.setattr(pdb, "_bump_db_write_seq", lambda: (_ for _ in ()).throw(RuntimeError("seq bump boom")))
    # Freeze filesystem stat timestamps/sizes ONLY on the SQLite DB/WAL files BEFORE reading `sig_before`
    # so pruning change detection CANNOT depend on os.stat mtime changes.
    orig_art_stat = os.stat
    frozen_stat = os.stat_result((0o100644, 1, 1, 1, 0, 0, 4096, 1700000000, 1700000000, 1700000000))

    def _frozen_db_stat(path, *a, **k):
        if str(path).endswith(("cp016f.db", "cp016f.db-wal")):
            return frozen_stat
        return orig_art_stat(path, *a, **k)

    monkeypatch.setattr(artifacts.os, "stat", _frozen_db_stat)
    sig_before = artifacts._db_change_signature()

    warnings_seen: list[dict] = []
    orig_warn = pdb._log.warning
    monkeypatch.setattr(
        pdb._log,
        "warning",
        lambda msg, *a, **kw: (warnings_seen.append({"msg": msg, "extra": kw.get("extra")}), orig_warn(msg, *a, **kw))[-1],
    )

    # Track connection close explicitly
    close_calls = {"n": 0}
    orig_sqlite_connect = sqlite3.connect

    class _CloseTrackerConn:
        def __init__(self, inner):
            object.__setattr__(self, "_inner", inner)

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def __setattr__(self, name, value):
            setattr(self._inner, name, value)

        def close(self):
            close_calls["n"] += 1
            return self._inner.close()

    monkeypatch.setattr(pdb.sqlite3, "connect", lambda *a, **kw: _CloseTrackerConn(orig_sqlite_connect(*a, **kw)))

    ok = pdb.save_investigation(_Inv())
    assert ok is True, "Committed row MUST NOT return False when post-COMMIT _bump_db_write_seq fails!"
    assert close_calls["n"] >= 1, "Database connection must be closed reliably"

    loaded = pdb.load_investigation("cp016f_seq_fail")
    assert loaded is not None
    assert loaded["satellite"]["imagery_artifacts"]["original"]["sha256"] == uri_sha

    last_res = pdb.get_last_save_result()
    assert last_res is not None
    assert last_res["committed"] is True
    assert last_res["cleanup_incomplete"] is True
    assert any("write-sequence" in w.lower() or "seq" in w.lower() for w in last_res["cleanup_warnings"])
    assert any(w["msg"] == "post_save_write_seq_bump_failed" for w in warnings_seen)
    assert pdb.get_persistence_cleanup_metrics()["write_seq_bump_failures"] >= 1
    assert artifacts._OWNER_LOCK_HANDLES == {}

    # Pruning signature MUST still change without relying on filesystem timestamps,
    # and running prune_artifacts MUST preserve the newly committed blob safely!
    sig_after = artifacts._db_change_signature()
    assert sig_after != sig_before
    prune_res = artifacts.prune_artifacts(art_dir, max_mb=1, max_age_days=1, grace_seconds=0)
    assert prune_res["status"] == "OK"
    assert artifacts.load_png_bytes(uri_sha, art_dir) == png


# ---------------------------------------------------------------------------
# Test F — Other post-COMMIT exceptions preserve `True` & close connections
# ---------------------------------------------------------------------------
def test_cp016f_test_f_other_post_commit_cleanup_exceptions(monkeypatch):
    import base64
    png = _png_bytes(1602)
    uri = "data:image/png;base64," + base64.b64encode(png).decode("ascii")

    def _make_inv(iid: str):
        class _Inv:
            id = iid
            owner = "anonymous"

            def to_dict(self):
                return {
                    "id": self.id,
                    "created_at": "2026-12-11T00:00:00",
                    "mode": "demo",
                    "candidates": [],
                    "satellite": {"original_image": uri, "detector_provenance": "CLASSICAL"},
                }

        return _Inv()

    # 1. Cache invalidation raises specifically on post-COMMIT call (call #2; #1 is store_png_bytes pre-commit)
    with pytest.MonkeyPatch.context() as mp:
        inv_calls = {"n": 0}
        orig_inv = artifacts.invalidate_artifact_health_cache

        def _fail_post_commit_cache():
            inv_calls["n"] += 1
            if inv_calls["n"] >= 2:
                raise RuntimeError("cache invalidation failed post-commit")
            return orig_inv()

        mp.setattr(artifacts, "invalidate_artifact_health_cache", _fail_post_commit_cache)
        assert pdb.save_investigation(_make_inv("pc_cache")) is True
        assert pdb.load_investigation("pc_cache") is not None
        res_cache = pdb.get_last_save_result()
        assert res_cache["committed"] is True and res_cache["cleanup_incomplete"] is True

    # 2. Lease release AND warning logger BOTH raise post-commit
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            artifacts,
            "release_artifact_lease",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("release boom")),
        )
        mp.setattr(
            pdb._log,
            "warning",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("logger boom")),
        )
        assert pdb.save_investigation(_make_inv("pc_rel_log")) is True
        assert pdb.load_investigation("pc_rel_log") is not None
        res_rel = pdb.get_last_save_result()
        assert res_rel["committed"] is True and res_rel["cleanup_incomplete"] is True
        assert artifacts._OWNER_LOCK_HANDLES == {}

    # 3. `prune_artifacts` raises post-commit + `conn.close()` raises post-commit
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            artifacts,
            "prune_artifacts",
            lambda *a, **kw: (_ for _ in ()).throw(OSError("prune boom")),
        )

        class _CloseBoomConn:
            def __init__(self, inner):
                object.__setattr__(self, "_inner", inner)

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def __setattr__(self, name, value):
                setattr(self._inner, name, value)

            def execute(self, *a, **kw):
                return self._inner.execute(*a, **kw)

            def commit(self):
                return self._inner.commit()

            def rollback(self):
                return self._inner.rollback()

            def close(self):
                self._inner.close()
                raise OSError("close boom post commit")

        orig_sqlite_connect = sqlite3.connect
        mp.setattr(pdb.sqlite3, "connect", lambda *a, **kw: _CloseBoomConn(orig_sqlite_connect(*a, **kw)))
        assert pdb.save_investigation(_make_inv("pc_close_prune")) is True
        assert pdb.load_investigation("pc_close_prune") is not None
        res_cp = pdb.get_last_save_result()
        assert res_cp["committed"] is True and res_cp["cleanup_incomplete"] is True


# ---------------------------------------------------------------------------
# Test G — Pre-COMMIT failures reject update and never mask original exceptions
# ---------------------------------------------------------------------------
def test_cp016f_test_g_pre_commit_failure_blocks_publish_and_preserves_error(monkeypatch):
    # Part 1: rollback + close errors must NOT mask original pre-commit SQLite error in `_connect_sqlite`
    orig_sqlite_connect = sqlite3.connect

    class _BrokenAllConn:
        def __init__(self, inner):
            object.__setattr__(self, "_inner", inner)

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def __setattr__(self, name, value):
            setattr(self._inner, name, value)

        def execute(self, sql, *a, **kw):
            if "INSERT INTO investigations" in str(sql):
                raise sqlite3.OperationalError("ORIGINAL_PRE_COMMIT_DISK_FULL")
            return self._inner.execute(sql, *a, **kw)

        def executescript(self, *a, **kw):
            return self._inner.executescript(*a, **kw)

        def commit(self):
            return self._inner.commit()

        def rollback(self):
            try:
                self._inner.rollback()
            finally:
                raise OSError("SECONDARY_ROLLBACK_ERROR")

        def close(self):
            try:
                self._inner.close()
            finally:
                raise OSError("SECONDARY_CLOSE_ERROR")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pdb.sqlite3, "connect", lambda *a, **kw: _BrokenAllConn(orig_sqlite_connect(*a, **kw)))
        with pytest.raises(sqlite3.OperationalError, match="ORIGINAL_PRE_COMMIT_DISK_FULL"):
            with pdb._connect() as conn:
                conn.execute("INSERT INTO investigations VALUES ('x', '2026', 'demo', 'anonymous', NULL, 1.0, 0, '{}', 'NOT_RUN')")

    # Part 2: Through real API, pre-commit DB error leaves `_STORE` and DB untouched and returns non-200
    client = TestClient(app)
    inv_dict = _seed_demo_via_api(client)
    inv_id = inv_dict["id"]
    orig_db = copy.deepcopy(pdb.load_investigation(inv_id))

    @contextmanager
    def _failing_write():
        raise sqlite3.OperationalError("simulated pre-commit write failure")
        yield  # pragma: no cover

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pdb, "_connect", _failing_write)
        r_fail = client.post("/api/ais/analyze", params={"investigation_id": inv_id, "search_radius_km": 175.0})
        assert r_fail.status_code >= 500
        assert r_fail.json()["persisted"] is False
        assert orchestrator._STORE[inv_id].ais_summary["search_radius_km"] == 50.0
    assert pdb.load_investigation(inv_id) == orig_db
