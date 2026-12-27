"""
F-02.3 / F-06.1 regression: the command-center incident breakdown, total and
recent list must come from ONE source (the database when enabled), so they
agree with each other after a restart and do not depend on which records
other requests happened to rehydrate into the in-memory store.
"""
from __future__ import annotations

import copy
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.investigation.orchestrator import _STORE, run_investigation
from app.main import app
from app.persistence import db as persistence_db


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    get_settings.cache_clear()
    persistence_db.init_db()
    _STORE.clear()
    yield
    _STORE.clear()
    get_settings.cache_clear()


def _clone_saved(base, new_id, status, owner="anonymous"):
    inv = copy.copy(base)
    inv.id = new_id
    inv.owner = owner
    sat = copy.deepcopy(base.satellite)
    sat.setdefault("attribution_gating", {})["status"] = status
    sat["attribution_status"] = status
    inv.satellite = sat
    assert persistence_db.save_investigation(inv)
    return inv


def _seed_mixed():
    base = run_investigation(mode="demo")  # persisted, ATTRIBUTION_PERMITTED
    assert base.satellite["attribution_status"] == "ATTRIBUTION_PERMITTED"
    base.mode = "real_satellite"
    base.satellite["detector_provenance"] = "ML_REAL_ZENODO_TRAINED"
    assert persistence_db.save_investigation(base)
    with persistence_db._connect() as conn:  # saving never changes the mode
        conn.execute("UPDATE investigations SET mode = 'real_satellite' WHERE id = ?", (base.id,))
    _clone_saved(base, "lookalike01", "ABSTAINED_LOOKALIKE")
    _clone_saved(base, "nooil00001", "ABSTAINED_NO_OIL")
    _clone_saved(base, "uncertain1", "REVIEW_REQUIRED_UNCERTAIN")
    _clone_saved(base, "notrun0001", "NOT_RUN")
    return base


def _incidents(client):
    body = client.get("/api/command-center").json()
    return body["incidents"], body["recent_acquisitions"]


def test_breakdown_matches_total_after_restart():
    base = _seed_mixed()
    _STORE.clear()  # simulated backend restart: nothing cached in memory
    client = TestClient(app)
    inc, recent = _incidents(client)
    assert inc == {
        "total_investigations": 5,
        "confirmed_oil": 1,
        "lookalike_count": 1,
        "no_oil_count": 1,
        "review_required": 1,
    }
    assert {r["id"] for r in recent} == {base.id, "lookalike01", "nooil00001", "uncertain1", "notrun0001"}
    by_id = {r["id"]: r for r in recent}
    assert by_id["lookalike01"]["attribution_status"] == "ABSTAINED_LOOKALIKE"
    assert by_id[base.id]["attribution_status"] == "ATTRIBUTION_PERMITTED"


def test_sources_that_are_not_contacted_are_not_called_operational():
    sources = TestClient(app).get("/api/command-center").json()["data_sources"]
    for name in ("satellite", "ais", "drift"):
        assert sources[name]["status"] == "NOT_CHECKED"
    assert sources["satellite"]["latency"] is None
    assert sources["ais"]["refresh_rate"] is None
    assert "HYCOM" not in sources["drift"]["provider"]


def test_breakdown_does_not_depend_on_rehydration():
    _seed_mixed()
    _STORE.clear()
    client = TestClient(app)
    before = _incidents(client)[0]
    # Fetching one investigation rehydrates it into _STORE; previously this
    # changed the breakdown cards while the total stayed the same.
    assert client.get("/api/spill/lookalike01").status_code == 200
    assert "lookalike01" in _STORE
    assert _incidents(client)[0] == before


def test_save_writes_status_column():
    base = run_investigation(mode="demo")
    _clone_saved(base, "lookalike01", "ABSTAINED_LOOKALIKE")
    with persistence_db._connect() as conn:
        rows = dict(conn.execute("SELECT id, attribution_status FROM investigations").fetchall())
    assert rows[base.id] == "ATTRIBUTION_PERMITTED"
    assert rows["lookalike01"] == "ABSTAINED_LOOKALIKE"


def test_legacy_database_without_status_column_is_migrated_and_counted(tmp_path, monkeypatch):
    legacy_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy_path)
    conn.executescript(
        """CREATE TABLE investigations (
               id TEXT PRIMARY KEY, created_at TEXT NOT NULL, mode TEXT NOT NULL, owner TEXT,
               detector_provenance TEXT, processing_time_ms REAL, candidate_count INTEGER,
               data_json TEXT NOT NULL);"""
    )
    rows = [
        ("old_perm", {"satellite": {"attribution_gating": {"status": "ATTRIBUTION_PERMITTED"}, "geometry": {"area_km2": 3.5, "slick_quartile": "Q4 (>11%)"}}}),
        ("old_look", {"satellite": {"attribution_status": "ABSTAINED_LOOKALIKE"}}),
        ("old_none", {"satellite": {}}),
    ]
    for i, (rid, data) in enumerate(rows):
        conn.execute(
            "INSERT INTO investigations VALUES (?, ?, 'demo', 'anonymous', NULL, NULL, 0, ?)",
            (rid, f"2026-10-0{i + 1}T00:00:00", json.dumps({"id": rid, **data})),
        )
    conn.commit()
    conn.close()

    monkeypatch.setenv("DATABASE_PATH", str(legacy_path))
    get_settings.cache_clear()
    persistence_db.reset_schema_cache()
    persistence_db.init_db()

    with persistence_db._connect() as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(investigations);").fetchall()}
    assert "attribution_status" in cols

    summary = persistence_db.summarize_investigations()
    assert summary["total"] == 3
    assert summary["by_status"] == {"ATTRIBUTION_PERMITTED": 1, "ABSTAINED_LOOKALIKE": 1, "NOT_RUN": 1}
    newest = summary["recent"][0]
    assert newest["id"] == "old_none"
    perm = next(r for r in summary["recent"] if r["id"] == "old_perm")
    assert perm["area_km2"] == 3.5 and perm["slick_quartile"] == "Q4 (>11%)"


def test_stored_status_column_takes_precedence_and_blank_falls_back():
    base = run_investigation(mode="demo")
    _clone_saved(base, "colwins001", "ABSTAINED_LOOKALIKE")
    _clone_saved(base, "blankcol01", "ABSTAINED_NO_OIL")
    with persistence_db._connect() as conn:
        # Column says lookalike while the JSON says permitted -> column wins.
        conn.execute("UPDATE investigations SET attribution_status = 'ABSTAINED_LOOKALIKE' WHERE id = ?", (base.id,))
        # Blank column -> treated as missing, JSON (ABSTAINED_NO_OIL) used.
        conn.execute("UPDATE investigations SET attribution_status = '' WHERE id = 'blankcol01'")
    summary = persistence_db.summarize_investigations()
    assert summary["by_status"] == {"ABSTAINED_LOOKALIKE": 2, "ABSTAINED_NO_OIL": 1}
    assert summary["total"] == 3


def test_summary_is_owner_scoped():
    base = run_investigation(mode="demo", owner="alice")
    _clone_saved(base, "bob_look01", "ABSTAINED_LOOKALIKE", owner="bob")
    alice = persistence_db.summarize_investigations(owner="alice")
    bob = persistence_db.summarize_investigations(owner="bob")
    assert alice["by_status"] == {"ATTRIBUTION_PERMITTED": 1}
    assert bob["by_status"] == {"ABSTAINED_LOOKALIKE": 1}
    assert [r["id"] for r in bob["recent"]] == ["bob_look01"]


def test_database_disabled_falls_back_to_memory_consistently(monkeypatch):
    monkeypatch.setenv("DATABASE_ENABLED", "false")
    get_settings.cache_clear()
    assert persistence_db.summarize_investigations() is None
    base = run_investigation(mode="demo")
    base.mode = "real_satellite"
    base.satellite["detector_provenance"] = "ML_REAL_ZENODO_TRAINED"
    look = copy.copy(base)
    look.id = "memlook001"
    look.satellite = copy.deepcopy(base.satellite)
    look.satellite["attribution_gating"]["status"] = "ABSTAINED_LOOKALIKE"
    _STORE[look.id] = look
    inc, recent = _incidents(TestClient(app))
    assert inc["total_investigations"] == 2
    assert inc["confirmed_oil"] == 1 and inc["lookalike_count"] == 1
    assert recent[0]["id"] == "memlook001"  # newest first


@pytest.mark.parametrize("source", ["database", "older rows", "memory"])
def test_only_real_model_confirmed_oil_is_counted_as_confirmed(monkeypatch, source):
    if source == "memory":
        monkeypatch.setenv("DATABASE_ENABLED", "false")
        get_settings.cache_clear()
    base = run_investigation(mode="demo")
    for new_id, mode, provenance in (
        ("real_ml", "real_satellite", "ML_REAL_ZENODO_TRAINED"),
        ("real_classical", "real_satellite", "CLASSICAL_DARK_SPOT"),
        ("real_fallback", "real_satellite", "CLASSICAL_DARK_SPOT_ML_FALLBACK"),
        ("own_ais", "custom_ais", "CLASSICAL_DARK_SPOT"),
    ):
        inv = copy.copy(base)
        inv.id, inv.mode, inv.satellite = new_id, mode, copy.deepcopy(base.satellite)
        inv.satellite["detector_provenance"] = provenance
        inv.satellite["attribution_gating"]["status"] = inv.satellite["attribution_status"] = "ABSTAINED_NO_AIS_DATA"
        _STORE[inv.id] = inv
        if source != "memory":
            assert persistence_db.save_investigation(inv)
    if source == "older rows":
        with persistence_db._connect() as conn:
            conn.execute("UPDATE investigations SET attribution_status = NULL")
    if source != "memory":
        _STORE.clear()
    inc, _ = _incidents(TestClient(app))
    assert (inc["total_investigations"], inc["confirmed_oil"], inc["review_required"]) == (5, 1, 2)
