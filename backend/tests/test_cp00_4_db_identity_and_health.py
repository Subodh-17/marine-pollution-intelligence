"""
CP-00.4 regressions: mandatory SQLite application identity & schema validation,
read-only handling, mistyped sibling safeguard, path-safe init_db errors,
and sub-millisecond busy-timeout precision.

All databases are disposable files under pytest's tmp_path.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.investigation.orchestrator import _STORE
from app.main import app
from app.persistence import db as pdb


def _configure(monkeypatch, path, *, mandatory=True, create=False, enabled=True, read_timeout=5.0):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("DATABASE_ENABLED", "true" if enabled else "false")
    monkeypatch.setenv("DATABASE_PATH", str(path))
    monkeypatch.setenv("DATABASE_MANDATORY", "true" if mandatory else "false")
    monkeypatch.setenv("DATABASE_CREATE_IF_MISSING", "true" if create else "false")
    monkeypatch.setenv("DATABASE_READ_BUSY_TIMEOUT_SECONDS", str(read_timeout))
    get_settings.cache_clear()
    pdb.reset_schema_cache()


@pytest.fixture(autouse=True)
def _clean():
    _STORE.clear()
    yield
    _STORE.clear()
    get_settings.cache_clear()
    pdb.reset_schema_cache()


def _cc():
    return TestClient(app, raise_server_exceptions=False).get("/api/command-center")


def _startup_refused():
    try:
        with TestClient(app):
            pass
    except RuntimeError:
        return True
    return False


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _create_empty_sqlite_no_tables(path):
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE _tmp (x INT);")
    c.execute("DROP TABLE _tmp;")
    c.commit()
    c.close()


# ---------------------------------------------------------------------------
# Phase 1: Application database identity vs unrelated & incomplete schemas
# ---------------------------------------------------------------------------
def test_unrelated_sqlite_database_rejected_in_mandatory_mode_without_mutation(monkeypatch, tmp_path):
    db = tmp_path / "foreign_app.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE unrelated_items (id INTEGER PRIMARY KEY, label TEXT);")
    c.execute("INSERT INTO unrelated_items VALUES (1, 'hello');")
    c.commit()
    c.close()
    before = _sha(db)

    _configure(monkeypatch, db, mandatory=True, create=True)
    r = _cc()
    assert r.status_code == 503
    assert "does not belong to this application" in r.json()["detail"].lower()
    assert _startup_refused()
    assert _sha(db) == before

    # Verify unrelated tables untouched and app tables NOT injected
    c2 = sqlite3.connect(db)
    tables = [row[0] for row in c2.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
    c2.close()
    assert tables == ["unrelated_items"]


def test_empty_schema_sqlite_database_rejected_in_mandatory_mode(monkeypatch, tmp_path):
    db = tmp_path / "empty_schema.db"
    _create_empty_sqlite_no_tables(db)
    before = _sha(db)

    _configure(monkeypatch, db, mandatory=True, create=True)
    r = _cc()
    assert r.status_code == 503
    assert "schema" in r.json()["detail"].lower()
    assert _startup_refused()
    assert _sha(db) == before


@pytest.mark.parametrize(
    "ddl",
    [
        "CREATE TABLE users (username TEXT PRIMARY KEY, password_hash TEXT NOT NULL, salt TEXT NOT NULL, created_at TEXT NOT NULL);",
        "CREATE TABLE investigations (id TEXT PRIMARY KEY, created_at TEXT NOT NULL);",
        (
            "CREATE TABLE investigations (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, mode TEXT NOT NULL, "
            "owner TEXT, detector_provenance TEXT, processing_time_ms REAL, candidate_count INTEGER, data_json TEXT NOT NULL);"
            "CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT);"
        ),
    ],
)
def test_partial_or_incompatible_application_schema_rejected(monkeypatch, tmp_path, ddl):
    db = tmp_path / "partial.db"
    c = sqlite3.connect(db)
    c.executescript(ddl)
    c.commit()
    c.close()
    before = _sha(db)

    _configure(monkeypatch, db, mandatory=True, create=False)
    r = _cc()
    assert r.status_code == 503
    assert "schema" in r.json()["detail"].lower()
    assert _startup_refused()
    assert _sha(db) == before


def test_supported_legacy_schema_without_create_flag_still_migrates_in_mandatory_mode(monkeypatch, tmp_path):
    db = tmp_path / "legacy_supported.db"
    c = sqlite3.connect(db)
    c.executescript(
        """CREATE TABLE investigations (
               id TEXT PRIMARY KEY, created_at TEXT NOT NULL, mode TEXT NOT NULL, owner TEXT,
               detector_provenance TEXT, processing_time_ms REAL, candidate_count INTEGER,
               data_json TEXT NOT NULL);"""
    )
    payload = json.dumps({"id": "leg_ok", "satellite": {"attribution_status": "ATTRIBUTION_PERMITTED"}})
    c.execute("INSERT INTO investigations VALUES ('leg_ok','2026-01-01','demo','anonymous',NULL,1.0,0,?)", (payload,))
    c.commit()
    c.close()

    _configure(monkeypatch, db, mandatory=True, create=False)
    with TestClient(app) as client:
        r = client.get("/api/command-center")
    assert r.status_code == 200
    assert r.json()["incidents"]["total_investigations"] == 1
    assert r.json()["data_sources"]["persistence"]["status"] == "OPERATIONAL"


def test_optional_mode_marks_unrelated_database_degraded_without_mutation(monkeypatch, tmp_path):
    db = tmp_path / "foreign_opt.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE unrelated_items (id INTEGER PRIMARY KEY);")
    c.commit()
    c.close()
    before = _sha(db)

    _configure(monkeypatch, db, mandatory=False)
    r = _cc()
    assert r.status_code == 200
    p = r.json()["data_sources"]["persistence"]
    assert p["status"] != "OPERATIONAL"
    assert p["is_fallback"] is True
    assert p["durable"] is False
    assert p["failure_category"] == "database_unrelated"
    assert _sha(db) == before


# ---------------------------------------------------------------------------
# Phase 3: Read-only DB, mistyped sibling guard, path leak, sub-ms timeout
# ---------------------------------------------------------------------------
def test_readonly_database_never_reports_operational(monkeypatch, tmp_path):
    db = tmp_path / "readonly.db"
    _configure(monkeypatch, db, mandatory=False)
    pdb.init_db()
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations VALUES ('ro1','2026-01-01','demo','anonymous',NULL,1.0,0,'{}','ATTRIBUTION_PERMITTED')"
        )
    os.chmod(db, stat.S_IREAD)
    try:
        _configure(monkeypatch, db, mandatory=True)
        r_mand = _cc()
        assert r_mand.status_code == 503
        assert "read-only" in r_mand.json()["detail"].lower()
        assert _startup_refused()

        _configure(monkeypatch, db, mandatory=False)
        r_opt = _cc()
        assert r_opt.status_code == 200
        p = r_opt.json()["data_sources"]["persistence"]
        assert p["status"] == "DEGRADED_READ_ONLY"
        assert p["durable"] is False
        assert p["status"] != "OPERATIONAL"
    finally:
        os.chmod(db, stat.S_IREAD | stat.S_IWRITE)


def test_create_flag_refuses_new_file_when_sibling_sqlite_db_exists(monkeypatch, tmp_path):
    real_db = tmp_path / "app.db"
    _configure(monkeypatch, real_db, mandatory=True, create=True)
    pdb.init_db(allow_create=True)

    mistyped_db = tmp_path / "app_tpyo.db"
    _configure(monkeypatch, mistyped_db, mandatory=True, create=True)
    assert _startup_refused()
    assert not mistyped_db.exists()


def test_init_db_and_ready_never_leak_filesystem_path_on_corrupt_header_db(monkeypatch, tmp_path):
    db = tmp_path / "secret_dir_name" / "corrupt_hdr.db"
    db.parent.mkdir()
    db.write_bytes(b"SQLite format 3\x00" + b"\xff\x00BAD" * 200)

    _configure(monkeypatch, db, mandatory=True, create=False)
    with pytest.raises(pdb.PersistenceError) as exc_info:
        pdb.init_db()
    assert "secret_dir_name" not in str(exc_info.value)
    assert str(tmp_path) not in str(exc_info.value)

    ready_body = TestClient(app).get("/ready").json()
    assert "secret_dir_name" not in ready_body["checks"]["database"]


def test_sub_millisecond_read_busy_timeout_clamps_to_at_least_one_ms(monkeypatch, tmp_path):
    db = tmp_path / "subms.db"
    _configure(monkeypatch, db, mandatory=False, read_timeout=0.0005)
    with pdb._sqlite_connect_options(busy_timeout_s=get_settings().database_read_busy_timeout_seconds), pdb._connect() as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] >= 1
