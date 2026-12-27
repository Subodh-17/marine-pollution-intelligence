"""
BUG-02 hardening regressions (independent review findings F-02.1, F-02.2):

F-02.1  Missing ownership must fail closed. Rows with a NULL owner and rows
        created while AUTH_ENABLED=false (owner "anonymous") must be
        unreachable by every authenticated user - including one who tries to
        register or log in as "anonymous".
F-02.2  Lookalike / No-Oil / unknown scenes must never become route hazards,
        on the global discovery paths (in-memory and persisted) AND on the
        explicit investigation_id path the Route Planner always sends.
"""
from __future__ import annotations

from datetime import datetime, timezone
import copy

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import auth as auth_module
from app.config import get_settings
from app.investigation.orchestrator import _STORE, run_investigation
from app.main import app
from app.persistence import db as persistence_db
from app.routing.spill_provider import (
    HAZARD_CONFIRMED_OIL,
    HAZARD_PRECAUTIONARY,
    classify_navigation_hazard,
    resolve_active_spill_zones,
)

ORIGIN = {"lat": 18.94, "lon": 72.84}
DEST = {"lat": 15.415, "lon": 73.79}


@pytest.fixture(autouse=True)
def _clean_store():
    # conftest.py already points DATABASE_PATH at a per-test tmp file.
    persistence_db.init_db()
    _STORE.clear()
    yield
    _STORE.clear()
    get_settings.cache_clear()


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", "bug02-test-secret")
    monkeypatch.setenv("AUTH_ALLOW_REGISTRATION", "true")
    get_settings.cache_clear()


def _register(client, username):
    r = client.post("/api/auth/register", json={"username": username, "password": "pw_123456"})
    return r


def _bearer(client, username):
    r = _register(client, username)
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _clone(base, new_id, owner, status=None, oil_status=None):
    inv = copy.copy(base)
    inv.id = new_id
    inv.owner = owner
    sat = copy.deepcopy(base.satellite)
    if status is not None:
        sat.setdefault("attribution_gating", {})["status"] = status
        sat["attribution_status"] = status
    if oil_status is not None:
        sat.setdefault("scene_classification", {})["oil_status"] = oil_status
    inv.satellite = sat
    return inv


# ---------------------------------------------------------------------------
# F-02.1  Reserved identity and fail-closed ownership
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["anonymous", "Anonymous", " ANONYMOUS "])
def test_reserved_username_cannot_be_registered(auth_on, name):
    client = TestClient(app)
    r = _register(client, name)
    assert r.status_code == 400
    assert "reserved" in r.json()["detail"].lower()


def test_preexisting_anonymous_account_cannot_log_in_or_use_a_token(auth_on):
    # Simulate an account created before the name was reserved.
    password_hash, salt = auth_module.hash_new_password("pw_123456")
    with persistence_db._connect() as conn:
        conn.execute(
            "INSERT INTO users (username, password_hash, salt, created_at) VALUES (?, ?, ?, ?)",
            ("anonymous", password_hash, salt, "2026-01-01T00:00:00+00:00"),
        )
    client = TestClient(app)
    assert client.post("/api/auth/login", json={"username": "anonymous", "password": "pw_123456"}).status_code == 401
    # Even a correctly signed token for the reserved identity is rejected.
    token = auth_module.create_access_token("anonymous")["access_token"]
    assert client.get("/api/command-center", headers={"Authorization": f"Bearer {token}"}).status_code == 401


@pytest.mark.parametrize("owner", [None, "", "anonymous", "ANONYMOUS"])
def test_check_ownership_fails_closed_for_missing_or_reserved_owner(auth_on, owner):
    with pytest.raises(HTTPException) as exc:
        auth_module.check_ownership(owner, "alice")
    assert exc.value.status_code == 404


def test_check_ownership_is_noop_when_auth_disabled(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    get_settings.cache_clear()
    auth_module.check_ownership(None, "anonymous")
    auth_module.check_ownership("anonymous", "anonymous")


def test_ownerless_and_auth_disabled_rows_are_unreachable_once_auth_is_on(monkeypatch):
    # Rows created while auth was disabled (owner "anonymous") and a legacy row
    # with a NULL owner column.
    monkeypatch.setenv("AUTH_ENABLED", "false")
    get_settings.cache_clear()
    base = run_investigation(mode="demo", owner="anonymous")
    legacy = _clone(base, "legacynull01", owner=None)
    persistence_db.save_investigation(legacy)
    _STORE.clear()

    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", "bug02-test-secret")
    get_settings.cache_clear()
    client = TestClient(app)
    alice = _bearer(client, "alice")

    for inv_id in (base.id, legacy.id):
        assert client.get(f"/api/spill/{inv_id}", headers=alice).status_code == 404
        assert client.get("/api/routes/spills", params={"investigation_id": inv_id}, headers=alice).status_code == 404
        r = client.post("/api/routes/plan", json={"origin": ORIGIN, "destination": DEST, "investigation_id": inv_id}, headers=alice)
        assert r.status_code == 404

    zone_ids = {z["id"] for z in client.get("/api/routes/spills", headers=alice).json()}
    assert f"inv_{base.id}" not in zone_ids and f"inv_{legacy.id}" not in zone_ids
    cc = client.get("/api/command-center", headers=alice).json()
    assert cc["incidents"]["total_investigations"] == 0
    assert cc["recent_acquisitions"] == []


# ---------------------------------------------------------------------------
# F-02.2  Navigation-hazard allow-list
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "status, oil_status, expected",
    [
        ("ATTRIBUTION_PERMITTED", None, HAZARD_CONFIRMED_OIL),
        ("CONFIRMED_OIL_ATTRIBUTION", None, HAZARD_CONFIRMED_OIL),
        ("ABSTAINED_INVALID_TIMESTAMP", "OIL", HAZARD_CONFIRMED_OIL),
        ("ABSTAINED_STALE_AIS", "OIL", HAZARD_CONFIRMED_OIL),
        ("ABSTAINED_NO_AIS_DATA", "LIKELY_OIL", HAZARD_CONFIRMED_OIL),
        ("REVIEW_REQUIRED_UNCERTAIN", "OIL", HAZARD_PRECAUTIONARY),
        ("ABSTAINED_BELOW_MIN_AREA", "OIL", HAZARD_PRECAUTIONARY),
        ("ABSTAINED_LOOKALIKE", "LOOKALIKE", None),
        ("ABSTAINED_LOOKALIKE", None, None),
        ("ABSTAINED_NO_OIL", "NO_OIL", None),
        ("ABSTAINED_EMPTY_MASK", None, None),
        ("NOT_RUN", None, None),
        ("SOME_FUTURE_STATUS", None, None),
        (None, None, None),
        ("ATTRIBUTION_PERMITTED", "LOOKALIKE", None),
        ("ATTRIBUTION_PERMITTED", "NO_OIL", None),
    ],
)
def test_classify_navigation_hazard_allow_list(status, oil_status, expected):
    sat = {"detector_provenance": "ML_REAL_ZENODO_TRAINED"}
    if status is not None:
        sat["attribution_gating"] = {"status": status}
    if oil_status is not None:
        sat["scene_classification"] = {"oil_status": oil_status}
    basis, _ = classify_navigation_hazard({"mode": "real_satellite", "satellite": sat})
    assert basis == expected


@pytest.mark.parametrize("status, oil_status", [
    ("ABSTAINED_LOOKALIKE", "LOOKALIKE"),
    ("ABSTAINED_NO_OIL", "NO_OIL"),
    ("ABSTAINED_EMPTY_MASK", None),
    ("NOT_RUN", None),
])
def test_non_oil_scene_is_never_a_hazard_on_any_path(auth_on, status, oil_status):
    client = TestClient(app)
    alice = _bearer(client, "alice")
    base = run_investigation(mode="demo", owner="alice")
    bad = _clone(base, "nonoil0001", owner="alice", status=status, oil_status=oil_status)
    assert (bad.satellite.get("geometry") or {}).get("polygon_latlon"), "test needs a polygon to be meaningful"

    # Explicit investigation_id path (what RoutePlannerTab always sends)
    _STORE.clear()
    _STORE[bad.id] = bad
    assert client.get("/api/routes/spills", params={"investigation_id": bad.id}, headers=alice).json() == []
    plan = client.post("/api/routes/plan", json={"origin": ORIGIN, "destination": DEST, "investigation_id": bad.id}, headers=alice)
    assert plan.status_code == 200
    assert plan.json()["spill_zones"] == []

    # Global in-memory path
    ids = {z["id"] for z in client.get("/api/routes/spills", headers=alice).json()}
    assert f"inv_{bad.id}" not in ids

    # Global persisted path (simulated restart)
    with persistence_db._connect() as conn:
        conn.execute("DELETE FROM investigations")
    persistence_db.save_investigation(bad)
    _STORE.clear()
    assert f"inv_{bad.id}" not in {z.id for z in resolve_active_spill_zones(owner="alice")}


def test_confirmed_and_precautionary_zones_are_labelled(auth_on):
    client = TestClient(app)
    alice = _bearer(client, "alice")
    base = run_investigation(mode="demo", owner="alice")
    confirmed = _clone(base, "confirmed01", owner="alice", status="ATTRIBUTION_PERMITTED")
    uncertain = _clone(base, "uncertain01", owner="alice", status="REVIEW_REQUIRED_UNCERTAIN", oil_status="OIL")
    _STORE.clear()
    for inv in (confirmed, uncertain):
        inv.mode = "real_satellite"
        inv.satellite["detector_provenance"] = "ML_REAL_ZENODO_TRAINED"
        inv.drift["observed"]["timestamp"] = datetime.now(timezone.utc).isoformat()  # old slicks are not listed
        _STORE[inv.id] = inv

    zones = {z["id"]: z for z in client.get("/api/routes/spills", headers=alice).json()}
    assert zones[f"inv_{confirmed.id}"]["hazard_basis"] == HAZARD_CONFIRMED_OIL
    assert zones[f"inv_{confirmed.id}"]["attribution_status"] == "ATTRIBUTION_PERMITTED"
    assert zones[f"inv_{uncertain.id}"]["hazard_basis"] == HAZARD_PRECAUTIONARY
    assert "precautionary" in zones[f"inv_{uncertain.id}"]["name"]


def test_command_center_sanitizes_artifact_health_when_auth_enabled(auth_on, monkeypatch):
    from app.persistence import artifacts as _artifacts
    monkeypatch.setattr(
        _artifacts,
        "get_artifact_health_summary",
        lambda force_refresh=False: {
            "status": "DEGRADED_INTEGRITY",
            "durable": True,
            "decoupling_active": True,
            "retention_blocked": True,
            "integrity_mode": "metadata_cached",
            "over_capacity": False,
            "long_lived_owner_pins": 0,
            "owner_lock_probe_errors": 0,
            "offending_investigation_id": "victim-inv-secret-999",
            "offending_lease_file": "lease_pid_12345.json",
            "warnings": ["raw internal path /var/data/artifacts/lease"],
        },
    )
    client = TestClient(app)
    alice = _bearer(client, "alice")
    cc = client.get("/api/command-center", headers=alice)
    assert cc.status_code == 200
    art = cc.json()["data_sources"]["artifacts"]
    assert art["status"] == "DEGRADED_INTEGRITY"
    assert "offending_investigation_id" not in art
    assert "offending_lease_file" not in art
    assert "warnings" not in art
