"""
CP-00.1 regressions: Dashboard (/api/command-center) persistence failure semantics,
optional vs mandatory database modes, and consistent attribution status handling.
"""
from __future__ import annotations

import copy

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.investigation.orchestrator import _STORE, run_investigation
from app.main import app
from app.persistence import db as pdb


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_MANDATORY", "false")
    get_settings.cache_clear()
    pdb.init_db()
    _STORE.clear()
    yield
    _STORE.clear()
    get_settings.cache_clear()


def _seed_status(base, new_id: str, status: str, owner: str = "anonymous"):
    inv = copy.copy(base)
    inv.id = new_id
    inv.owner = owner
    sat = copy.deepcopy(base.satellite)
    sat.setdefault("attribution_gating", {})["status"] = status
    sat["attribution_status"] = status
    inv.satellite = sat
    assert pdb.save_investigation(inv)
    return inv


def test_healthy_empty_mandatory_database_returns_200_operational(monkeypatch):
    monkeypatch.setenv("DATABASE_MANDATORY", "true")
    get_settings.cache_clear()

    r = TestClient(app).get("/api/command-center")
    assert r.status_code == 200
    body = r.json()
    assert body["incidents"] == {
        "total_investigations": 0,
        "confirmed_oil": 0,
        "lookalike_count": 0,
        "no_oil_count": 0,
        "review_required": 0,
    }
    p = body["data_sources"]["persistence"]
    assert p["status"] == "OPERATIONAL"
    assert p["summary_source"] == "database"
    assert p["durable"] is True
    assert p["complete"] is True
    assert p["is_fallback"] is False
    assert body["jobs"]["durable"] is False
    assert body["jobs"]["source"] == "in_memory_process"


def test_mandatory_database_unavailable_returns_503_and_never_leaks_details(monkeypatch, tmp_path):
    def _broken_connect():
        raise pdb.PersistenceError(
            "PostgreSQL connection to 'postgresql://admin:***@db.internal:5432/prod' failed: ECONNREFUSED /var/lib/secret.db"
        )

    monkeypatch.setenv("DATABASE_MANDATORY", "true")
    get_settings.cache_clear()
    monkeypatch.setattr(pdb, "_connect", _broken_connect)

    r = TestClient(app).get("/api/command-center")
    assert r.status_code == 503
    detail = r.json()["detail"]
    assert "unavailable" in detail.lower()
    assert "/var/lib/secret.db" not in detail
    assert "ECONNREFUSED" not in detail
    assert "db.internal" not in detail

    # Also verify an actual unreadable/corrupt SQLite file on disk triggers 503
    monkeypatch.undo()
    corrupt_file = tmp_path / "corrupt.db"
    corrupt_file.write_bytes(b"not a valid sqlite header at all")
    monkeypatch.setenv("DATABASE_PATH", str(corrupt_file))
    monkeypatch.setenv("DATABASE_MANDATORY", "true")
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    r2 = TestClient(app).get("/api/command-center")
    assert r2.status_code == 503
    assert str(corrupt_file) not in r2.json()["detail"]


def test_mandatory_database_query_failure_returns_503_without_sql_leak(monkeypatch):
    class BrokenQueryConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, *args, **kwargs):
            raise pdb.sqlite3.OperationalError("no such column: data_json; SELECT * FROM secret_tbl")

    monkeypatch.setenv("DATABASE_MANDATORY", "true")
    get_settings.cache_clear()
    monkeypatch.setattr(pdb, "_connect", lambda: BrokenQueryConn())

    r = TestClient(app).get("/api/command-center")
    assert r.status_code == 503
    assert "query failed" in r.json()["detail"].lower()
    detail = r.json()["detail"]
    assert "secret_tbl" not in detail
    assert "data_json" not in detail
    assert "SELECT" not in detail


def test_mandatory_malformed_legacy_json_returns_500_without_leaking_sql():
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations VALUES (?, ?, 'demo', 'anonymous', NULL, 1.0, 0, ?, NULL)",
            ("corrupt_leg_1", "2026-10-01T00:00:00+00:00", "{not valid json"),
        )

    assert pdb.summarize_investigations() is None  # default non-raising mode preserved

    client = TestClient(app)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("DATABASE_MANDATORY", "true")
        get_settings.cache_clear()
        r = client.get("/api/command-center")

    assert r.status_code == 500
    detail = r.json()["detail"].lower()
    assert "malformed" in detail
    assert "sqlite" not in detail
    assert "data_json" not in detail


def test_optional_database_unavailable_fallback_is_explicit_and_never_operational(monkeypatch):
    # Pre-seed an in-memory record that was not persisted because DB fails below
    base = run_investigation(mode="demo")
    assert len(_STORE) == 1

    monkeypatch.setattr(pdb, "_connect", lambda: (_ for _ in ()).throw(RuntimeError("C:\\secret\\db\\disk offline")))

    r = TestClient(app).get("/api/command-center")
    assert r.status_code == 200
    body = r.json()
    assert body["incidents"]["total_investigations"] == 1
    p = body["data_sources"]["persistence"]
    assert p["status"] == "UNAVAILABLE_IN_MEMORY_FALLBACK"
    assert p["status"] != "OPERATIONAL"
    assert p["summary_source"] == "in_memory_fallback"
    assert p["durable"] is False
    assert p["complete"] is False
    assert p["is_fallback"] is True
    assert p["failure_category"] == "database_unavailable"
    assert "C:\\secret" not in str(p)


def test_optional_database_query_failure_and_malformed_json_are_distinguished(monkeypatch):
    class BrokenQueryConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, *args, **kwargs):
            raise pdb.sqlite3.OperationalError("database schema corrupt during SELECT")

    monkeypatch.setattr(pdb, "_connect", lambda: BrokenQueryConn())
    r_query = TestClient(app).get("/api/command-center")
    assert r_query.status_code == 200
    p_query = r_query.json()["data_sources"]["persistence"]
    assert p_query["status"] == "DEGRADED_QUERY_FAILED"
    assert p_query["failure_category"] == "database_query_failed"
    assert p_query["is_fallback"] is True
    assert p_query["durable"] is False

    # Restore _connect and test malformed legacy JSON in optional mode
    monkeypatch.undo()
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations VALUES (?, ?, 'demo', 'anonymous', NULL, 1.0, 0, ?, NULL)",
            ("corrupt_opt_1", "2026-10-01T00:00:00+00:00", "{broken json"),
        )
    r_bad = TestClient(app).get("/api/command-center")
    assert r_bad.status_code == 200
    p_bad = r_bad.json()["data_sources"]["persistence"]
    assert p_bad["status"] == "DEGRADED_MALFORMED_RECORD"
    assert p_bad["failure_category"] == "malformed_legacy_json"
    assert p_bad["is_fallback"] is True
    assert p_bad["durable"] is False


def test_database_intentionally_disabled_remains_coherent(monkeypatch):
    monkeypatch.setenv("DATABASE_ENABLED", "false")
    get_settings.cache_clear()
    run_investigation(mode="demo")

    r = TestClient(app).get("/api/command-center")
    assert r.status_code == 200
    body = r.json()
    assert body["incidents"]["total_investigations"] == 1
    p = body["data_sources"]["persistence"]
    assert p["backend"] == "In-Memory"
    assert p["status"] == "DISABLED"
    assert p["summary_source"] == "in_memory"
    assert p["durable"] is False
    assert p["complete"] is False
    assert p["is_fallback"] is False


def test_mandatory_true_with_database_disabled_returns_503(monkeypatch):
    monkeypatch.setenv("DATABASE_ENABLED", "false")
    monkeypatch.setenv("DATABASE_MANDATORY", "true")
    get_settings.cache_clear()

    r = TestClient(app).get("/api/command-center")
    assert r.status_code == 503


def test_confirmed_oil_and_other_statuses_consistent_under_mandatory_and_restart(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", "cp001-test-secret")
    monkeypatch.setenv("DATABASE_MANDATORY", "true")
    get_settings.cache_clear()

    client = TestClient(app)
    alice_tok = client.post("/api/auth/register", json={"username": "alice", "password": "pw_123456"}).json()["access_token"]
    bob_tok = client.post("/api/auth/register", json={"username": "bob", "password": "pw_123456"}).json()["access_token"]
    alice_hdr = {"Authorization": f"Bearer {alice_tok}"}
    bob_hdr = {"Authorization": f"Bearer {bob_tok}"}

    base = run_investigation(mode="demo", owner="alice")
    base.mode = "real_satellite"
    base.satellite["detector_provenance"] = "ML_REAL_ZENODO_TRAINED"
    assert pdb.save_investigation(base)
    with pdb._connect() as conn:  # saving never changes the mode
        conn.execute("UPDATE investigations SET mode = 'real_satellite' WHERE id = ?", (base.id,))
    _seed_status(base, "a_legacy_conf", "CONFIRMED_OIL_ATTRIBUTION", owner="alice")
    _seed_status(base, "a_inv_ts", "ABSTAINED_INVALID_TIMESTAMP", owner="alice")
    _seed_status(base, "a_stale", "ABSTAINED_STALE_AIS", owner="alice")
    _seed_status(base, "a_look", "ABSTAINED_LOOKALIKE", owner="alice")
    _seed_status(base, "a_nooil", "ABSTAINED_NO_OIL", owner="alice")
    _seed_status(base, "a_empty", "ABSTAINED_EMPTY_MASK", owner="alice")
    _seed_status(base, "a_uncert", "REVIEW_REQUIRED_UNCERTAIN", owner="alice")
    _seed_status(base, "a_minarea", "ABSTAINED_BELOW_MIN_AREA", owner="alice")
    _seed_status(base, "a_notrun", "NOT_RUN", owner="alice")
    _seed_status(base, "b_only", "ATTRIBUTION_PERMITTED", owner="bob")

    # Simulate backend restart
    _STORE.clear()

    r_alice = client.get("/api/command-center", headers=alice_hdr)
    assert r_alice.status_code == 200
    body_a = r_alice.json()
    assert body_a["incidents"] == {
        "total_investigations": 10,
        "confirmed_oil": 4,
        "lookalike_count": 1,
        "no_oil_count": 2,
        "review_required": 2,
    }
    assert body_a["status_breakdown"]["NOT_RUN"] == 1
    assert body_a["status_breakdown"]["ABSTAINED_INVALID_TIMESTAMP"] == 1
    assert body_a["status_breakdown"]["ABSTAINED_STALE_AIS"] == 1
    assert body_a["data_sources"]["persistence"]["status"] == "OPERATIONAL"

    r_bob = client.get("/api/command-center", headers=bob_hdr)
    assert r_bob.status_code == 200
    assert r_bob.json()["incidents"]["total_investigations"] == 1
    assert r_bob.json()["incidents"]["confirmed_oil"] == 1
