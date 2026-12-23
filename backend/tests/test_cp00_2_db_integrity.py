"""
CP-00.2 regressions: mandatory SQLite integrity (F3) and the bounded read
busy timeout for the command-center summary (F4 investigation).

Every test uses a disposable database under pytest's tmp_path.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.investigation.orchestrator import _STORE, run_investigation
from app.main import app
from app.persistence import db as pdb


def _configure(monkeypatch, path, *, mandatory, create=False, enabled=True, read_timeout=None):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("DATABASE_ENABLED", "true" if enabled else "false")
    monkeypatch.setenv("DATABASE_PATH", str(path))
    monkeypatch.setenv("DATABASE_MANDATORY", "true" if mandatory else "false")
    monkeypatch.setenv("DATABASE_CREATE_IF_MISSING", "true" if create else "false")
    if read_timeout is not None:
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


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _seed_existing(monkeypatch, path, n=2):
    """Creates a real database with `n` investigations (optional mode)."""
    _configure(monkeypatch, path, mandatory=False)
    pdb.init_db()
    for _ in range(n):
        run_investigation(mode="demo")
    _STORE.clear()


def _cc(client=None):
    return (client or TestClient(app, raise_server_exceptions=False)).get("/api/command-center")


# ---------------------------------------------------------------------------
# Missing database
# ---------------------------------------------------------------------------
def test_mandatory_missing_database_is_never_created_on_request(monkeypatch, tmp_path):
    db = tmp_path / "expected.db"
    _configure(monkeypatch, db, mandatory=True)
    r = _cc()
    assert r.status_code == 503
    assert "missing" in r.json()["detail"].lower()
    assert str(tmp_path) not in r.json()["detail"]
    # A write attempt must not create it either
    class _Inv:
        id = "w1"
        owner = "anonymous"

        def to_dict(self):
            return {"id": "w1", "created_at": "2026-01-01T00:00:00", "mode": "demo", "satellite": {}}

    assert pdb.save_investigation(_Inv()) is False
    assert not db.exists(), "a mandatory database must never be silently created"


def test_mandatory_missing_database_refuses_startup(monkeypatch, tmp_path):
    db = tmp_path / "expected.db"
    _configure(monkeypatch, db, mandatory=True)
    with pytest.raises(RuntimeError, match="DATABASE_MANDATORY is true but database initialization failed"):
        with TestClient(app):
            pass
    assert not db.exists()


def test_optional_missing_database_is_still_created(monkeypatch, tmp_path):
    db = tmp_path / "sub" / "fresh.db"
    _configure(monkeypatch, db, mandatory=False)
    r = _cc()
    assert r.status_code == 200
    assert r.json()["data_sources"]["persistence"]["status"] == "OPERATIONAL"
    assert db.is_file()


def test_explicit_first_time_initialization_then_vanished_file_is_not_recreated(monkeypatch, tmp_path):
    db = tmp_path / "fresh_install.db"
    _configure(monkeypatch, db, mandatory=True, create=True)
    with TestClient(app) as client:  # lifespan: the only place creation is allowed
        assert db.is_file()
        r = client.get("/api/command-center")
        assert r.status_code == 200
        assert r.json()["data_sources"]["persistence"]["status"] == "OPERATIONAL"
    # The file disappears after startup (volume unmounted / ephemeral disk reset)
    for suffix in ("", "-wal", "-shm"):
        p = tmp_path / f"fresh_install.db{suffix}"
        if p.exists():
            p.unlink()
    r2 = _cc()
    assert r2.status_code == 503
    assert "missing" in r2.json()["detail"].lower()
    assert not db.exists(), "request path must not recreate a vanished mandatory database, even with the flag on"


def test_ready_endpoint_never_creates_a_mandatory_database(monkeypatch, tmp_path):
    db = tmp_path / "expected.db"
    _configure(monkeypatch, db, mandatory=True, create=True)
    body = TestClient(app).get("/ready").json()
    assert body["checks"]["database"].startswith("error")
    assert not db.exists()


# ---------------------------------------------------------------------------
# Invalid path / directory
# ---------------------------------------------------------------------------
def test_mandatory_path_in_missing_directory_fails_clearly(monkeypatch, tmp_path):
    db = tmp_path / "no_such_dir" / "app.db"
    _configure(monkeypatch, db, mandatory=True)
    r = _cc()
    assert r.status_code == 503
    assert "path is invalid" in r.json()["detail"].lower()
    assert not (tmp_path / "no_such_dir").exists(), "parent directory must not be created"
    with pytest.raises(RuntimeError):
        with TestClient(app):
            pass
    assert not (tmp_path / "no_such_dir").exists()


@pytest.mark.parametrize("mandatory", [True, False])
def test_directory_supplied_as_database_file_fails_safely(monkeypatch, tmp_path, mandatory):
    d = tmp_path / "i_am_a_directory.db"
    d.mkdir()
    (d / "keep.txt").write_text("untouched")
    _configure(monkeypatch, d, mandatory=mandatory)
    r = _cc()
    if mandatory:
        assert r.status_code == 503
        assert "path is invalid" in r.json()["detail"].lower()
    else:
        assert r.status_code == 200
        p = r.json()["data_sources"]["persistence"]
        assert p["is_fallback"] is True and p["durable"] is False
        assert p["failure_category"] == "invalid_database_path"
    assert d.is_dir() and (d / "keep.txt").read_text() == "untouched"


# ---------------------------------------------------------------------------
# Corrupt database
# ---------------------------------------------------------------------------
def test_corrupt_database_is_never_replaced_or_overwritten(monkeypatch, tmp_path):
    db = tmp_path / "corrupt.db"
    db.write_bytes(b"\x00garbage-not-sqlite" * 600)
    before = _sha(db)

    _configure(monkeypatch, db, mandatory=True)
    r = _cc()
    assert r.status_code == 503
    assert "corrupt" in r.json()["detail"].lower()
    with pytest.raises(RuntimeError):
        with TestClient(app):
            pass
    # Even with first-time creation enabled, an existing (corrupt) file is not replaced
    _configure(monkeypatch, db, mandatory=True, create=True)
    with pytest.raises(RuntimeError):
        with TestClient(app):
            pass

    _configure(monkeypatch, db, mandatory=False)
    r2 = _cc()
    assert r2.status_code == 200
    assert r2.json()["data_sources"]["persistence"]["failure_category"] == "database_corrupt"

    assert _sha(db) == before, "corrupt database bytes must be untouched"


# ---------------------------------------------------------------------------
# Healthy existing database
# ---------------------------------------------------------------------------
def test_healthy_existing_database_works_in_mandatory_mode(monkeypatch, tmp_path):
    db = tmp_path / "existing.db"
    _seed_existing(monkeypatch, db, n=2)
    _configure(monkeypatch, db, mandatory=True)
    with TestClient(app) as client:
        r = client.get("/api/command-center")
    assert r.status_code == 200
    assert r.json()["incidents"]["total_investigations"] == 2
    assert r.json()["data_sources"]["persistence"]["status"] == "OPERATIONAL"


def test_explicit_initialization_never_overwrites_existing_data(monkeypatch, tmp_path):
    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """CREATE TABLE investigations (
               id TEXT PRIMARY KEY, created_at TEXT NOT NULL, mode TEXT NOT NULL, owner TEXT,
               detector_provenance TEXT, processing_time_ms REAL, candidate_count INTEGER,
               data_json TEXT NOT NULL);"""
    )
    payload = json.dumps({"id": "keep1", "satellite": {"attribution_status": "ATTRIBUTION_PERMITTED"}})
    conn.execute("INSERT INTO investigations VALUES ('keep1','2026-01-01T00:00:00','demo','anonymous',NULL,NULL,0,?)", (payload,))
    conn.commit()
    conn.close()

    _configure(monkeypatch, db, mandatory=True, create=True)
    with TestClient(app) as client:
        r = client.get("/api/command-center")
    assert r.status_code == 200
    assert r.json()["incidents"]["total_investigations"] == 1
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT data_json FROM investigations WHERE id='keep1'").fetchone()[0] == payload


# ---------------------------------------------------------------------------
# Bounded read busy timeout (command-center summary only)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("raw, expected", [
    (None, 5.0), ("2.5", 2.5), ("0", 5.0), ("-1", 5.0), ("nan", 5.0), ("inf", 5.0), ("abc", 5.0), ("100", 30.0),
])
def test_read_busy_timeout_setting_is_validated(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("DATABASE_READ_BUSY_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("DATABASE_READ_BUSY_TIMEOUT_SECONDS", raw)
    get_settings.cache_clear()
    assert get_settings().database_read_busy_timeout_seconds == expected


def test_writes_keep_30s_busy_timeout_and_summary_uses_read_timeout(monkeypatch, tmp_path):
    db = tmp_path / "timeouts.db"
    _configure(monkeypatch, db, mandatory=False, read_timeout=2)
    with pdb._connect() as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    with pdb._sqlite_connect_options(busy_timeout_s=get_settings().database_read_busy_timeout_seconds), pdb._connect() as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 2000


def test_locked_database_returns_bounded_503_for_mandatory_summary(monkeypatch, tmp_path):
    db = tmp_path / "locked.db"
    _seed_existing(monkeypatch, db, n=1)
    holder = sqlite3.connect(db, timeout=1, check_same_thread=False)
    try:
        # Rollback-journal mode: the only mode in which a writer blocks readers
        holder.execute("PRAGMA journal_mode=DELETE")
        holder.execute("BEGIN EXCLUSIVE")
        _configure(monkeypatch, db, mandatory=True, read_timeout=1)
        pdb._initialized_paths.add(str(db))  # schema already ensured before the lock
        t0 = time.perf_counter()
        r = _cc()
        elapsed = time.perf_counter() - t0
    finally:
        holder.rollback()
        holder.close()
    assert r.status_code == 503
    assert elapsed < 10, f"summary waited {elapsed:.1f}s; expected ~1-2 s with a 1 s read timeout"
