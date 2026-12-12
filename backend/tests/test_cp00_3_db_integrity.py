"""
CP-00.3 regressions for defects found in the CP-00.2 review
(reports/audit/CLAUDE_INDEPENDENT_REVIEW_CP00_2.md):

R1  mandatory mode silently initialized a 0-byte file as an empty database,
    and a failed first-time init could leave such a file behind;
R2  DATABASE_CREATE_IF_MISSING created missing parent directories, unlogged;
R3  ':memory:' was accepted as a mandatory database;
R7  surviving mutants: mode=rw (B1), read-connection PRAGMA synchronous skip
    (B3) and context-variable reset (B4) had no guarding test.

All databases are disposable files under pytest's tmp_path.
"""
from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import sqlite3
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.investigation.orchestrator import _STORE, run_investigation
from app.main import app
from app.persistence import db as pdb

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _configure(monkeypatch, path, *, mandatory, create=False):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_PATH", str(path))
    monkeypatch.setenv("DATABASE_MANDATORY", "true" if mandatory else "false")
    monkeypatch.setenv("DATABASE_CREATE_IF_MISSING", "true" if create else "false")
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
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


# ---------------------------------------------------------------------------
# R1: 0-byte / non-SQLite files are never initialized in mandatory mode
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("create_flag", [False, True])
def test_zero_byte_file_is_never_initialized_in_mandatory_mode(monkeypatch, tmp_path, create_flag):
    db = tmp_path / "app.db"
    db.write_bytes(b"")
    _configure(monkeypatch, db, mandatory=True, create=create_flag)
    r = _cc()
    assert r.status_code == 503
    assert "missing or empty" in r.json()["detail"].lower()
    assert _startup_refused()
    assert db.stat().st_size == 0, "an empty file must never be turned into a fresh database"


def test_non_sqlite_header_is_rejected_without_modification(monkeypatch, tmp_path):
    db = tmp_path / "app.db"
    db.write_bytes(b"definitely not a sqlite database" * 200)
    before = _sha(db)
    _configure(monkeypatch, db, mandatory=True, create=True)
    r = _cc()
    assert r.status_code == 503
    assert "corrupt" in r.json()["detail"].lower()
    assert _startup_refused()
    assert _sha(db) == before


def test_zero_byte_file_in_optional_mode_keeps_previous_behaviour(monkeypatch, tmp_path):
    db = tmp_path / "app.db"
    db.write_bytes(b"")
    _configure(monkeypatch, db, mandatory=False)
    r = _cc()
    assert r.status_code == 200
    assert r.json()["data_sources"]["persistence"]["status"] == "OPERATIONAL"


# ---------------------------------------------------------------------------
# R1: failed first-time init leaves nothing behind (atomic creation)
# ---------------------------------------------------------------------------
def test_failed_first_time_initialization_leaves_no_file(monkeypatch, tmp_path):
    db = tmp_path / "app.db"
    _configure(monkeypatch, db, mandatory=True, create=True)

    def failing_schema(conn, path):
        raise sqlite3.OperationalError("simulated failure during schema creation")

    monkeypatch.setattr(pdb, "_ensure_schema_sqlite", failing_schema)
    assert _startup_refused()
    assert not db.exists(), "no partial or 0-byte database may be left at the configured path"
    assert list(tmp_path.iterdir()) == [], "temporary creation files must be cleaned up"

    # The next start without the flag must still refuse (nothing to accept)
    monkeypatch.undo()
    _configure(monkeypatch, db, mandatory=True, create=False)
    assert _startup_refused()
    assert not db.exists()


@contextlib.contextmanager
def _capture_app_logs(caplog, level=logging.WARNING, logger_name="marine_pollution_intel"):
    app_logger = logging.getLogger(logger_name)
    original_level = app_logger.level
    app_logger.setLevel(level)
    app_logger.addHandler(caplog.handler)
    try:
        yield
    finally:
        app_logger.removeHandler(caplog.handler)
        app_logger.setLevel(original_level)


def test_first_time_creation_is_logged_and_produces_a_valid_database(monkeypatch, tmp_path, caplog):
    db = tmp_path / "app.db"
    _configure(monkeypatch, db, mandatory=True, create=True)
    with _capture_app_logs(caplog, logging.WARNING):
        with TestClient(app) as client:
            assert client.get("/api/command-center").status_code == 200
    assert any(rec.getMessage() == "database_created" for rec in caplog.records)
    with open(db, "rb") as fh:
        assert fh.read(16) == b"SQLite format 3\x00"
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith(".app.db.creating")) == []


def test_first_time_creation_never_overwrites_a_concurrently_created_database(monkeypatch, tmp_path):
    db = tmp_path / "app.db"
    _configure(monkeypatch, db, mandatory=True, create=True)
    real_ensure = pdb._ensure_schema_sqlite

    def ensure_and_race(conn, path):
        real_ensure(conn, path)
        if ".creating-" in path and not db.exists():
            # Another worker finishes creating the real database first
            other = sqlite3.connect(db)
            other.executescript(pdb._SCHEMA)
            other.execute(
                "INSERT INTO investigations (id, created_at, mode, owner, data_json) VALUES "
                "('theirs','2026-01-01','demo','anonymous','{}')"
            )
            other.commit()
            other.close()

    monkeypatch.setattr(pdb, "_ensure_schema_sqlite", ensure_and_race)
    pdb.init_db(allow_create=True)
    with sqlite3.connect(db) as c:
        ids = [r[0] for r in c.execute("SELECT id FROM investigations")]
    assert ids == ["theirs"], "the other process's database must be kept, not replaced"
    assert [p.name for p in tmp_path.iterdir() if ".creating-" in p.name] == []


def test_concurrent_first_time_creation_across_processes(tmp_path):
    db = tmp_path / "shared.db"
    code = (
        "import os, sys; sys.path.insert(0, {backend!r}); "
        "os.environ.update(DATABASE_PATH={db!r}, DATABASE_MANDATORY='true', DATABASE_ENABLED='true'); "
        "from app.persistence import db; db.init_db(allow_create=True); print('ok')"
    ).format(backend=BACKEND_DIR, db=str(db))
    procs = [subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(4)]
    outs = [p.communicate(timeout=120) for p in procs]
    assert all(p.returncode == 0 for p in procs), [o[1].decode()[-300:] for o in outs]
    with sqlite3.connect(db) as c:
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert [p.name for p in tmp_path.iterdir() if ".creating-" in p.name] == []


# ---------------------------------------------------------------------------
# R2: the create flag never creates parent directories
# ---------------------------------------------------------------------------
def test_create_flag_does_not_create_missing_parent_directories(monkeypatch, tmp_path):
    db = tmp_path / "tpyo_dir" / "deep" / "app.db"
    _configure(monkeypatch, db, mandatory=True, create=True)
    assert _startup_refused()
    assert not (tmp_path / "tpyo_dir").exists()


# ---------------------------------------------------------------------------
# R3: ':memory:' is not a mandatory database
# ---------------------------------------------------------------------------
def test_memory_path_rejected_in_mandatory_mode(monkeypatch):
    _configure(monkeypatch, ":memory:", mandatory=True)
    r = _cc()
    assert r.status_code == 503
    assert "path is invalid" in r.json()["detail"].lower()
    assert _startup_refused()


def test_memory_path_still_allowed_in_optional_mode(monkeypatch):
    _configure(monkeypatch, ":memory:", mandatory=False)
    r = _cc()
    assert r.status_code == 200
    assert r.json()["data_sources"]["persistence"]["status"] == "OPERATIONAL"


# ---------------------------------------------------------------------------
# R7: guards for previously surviving mutants B1, B3, B4
# ---------------------------------------------------------------------------
def test_mode_rw_prevents_creation_even_if_the_file_vanishes_after_preflight(monkeypatch, tmp_path):
    """B1: the existence checks pass, then the file disappears before the
    open (TOCTOU). SQLite's mode=rw must refuse to create it."""
    db = tmp_path / "app.db"
    _configure(monkeypatch, db, mandatory=True)
    monkeypatch.setattr(pdb, "_sqlite_preflight", lambda path, allow_create: pdb._OPEN_EXISTING)
    with pytest.raises(sqlite3.OperationalError):
        with pdb._connect():
            pass
    assert not db.exists()


def test_read_connections_skip_pragma_synchronous_but_writes_set_it(monkeypatch, tmp_path):
    """B3: the read-only summary connection must not run PRAGMA synchronous
    (under a lock it doubles the wait); write connections still set NORMAL."""
    db = tmp_path / "app.db"
    _configure(monkeypatch, db, mandatory=False)
    with pdb._connect() as conn:
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
    with pdb._sqlite_connect_options(busy_timeout_s=2.0), pdb._connect() as conn:
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL (SQLite default; not set)


def test_connect_options_are_restored_after_the_block(monkeypatch, tmp_path):
    """B4: options must not leak into later connections, including nested
    blocks and after an exception."""
    db = tmp_path / "app.db"
    _configure(monkeypatch, db, mandatory=False)

    def busy():
        with pdb._connect() as conn:
            return conn.execute("PRAGMA busy_timeout").fetchone()[0]

    assert busy() == 30000
    with pdb._sqlite_connect_options(busy_timeout_s=2.0):
        assert busy() == 2000
        with pdb._sqlite_connect_options(busy_timeout_s=1.0):
            assert busy() == 1000
        assert busy() == 2000
    assert busy() == 30000
    with pytest.raises(RuntimeError):
        with pdb._sqlite_connect_options(busy_timeout_s=1.0):
            raise RuntimeError("boom")
    assert busy() == 30000


def test_healthy_database_still_opens_with_special_characters_in_path(monkeypatch, tmp_path):
    folder = tmp_path / "sp ace#hash%pct&amp;unicodé"
    folder.mkdir()
    db = folder / "db #1%.db"
    _configure(monkeypatch, db, mandatory=False)
    pdb.init_db()
    run_investigation(mode="demo")
    _STORE.clear()
    _configure(monkeypatch, db, mandatory=True)
    r = _cc()
    assert r.status_code == 200
    assert r.json()["incidents"]["total_investigations"] == 1
