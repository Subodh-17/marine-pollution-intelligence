"""
CP-00.5 regressions for findings in reports/audit/INDEPENDENT_REVIEW_CP00_4.md:
- Phase 1 (R-2, X8): real SQLite connection write-capability checks across
  WAL/DELETE journals, Windows directory/file ACLs, read-only URIs, and
  lock-contention distinction.
- Phase 2 (R-1, R-7, R-8): schema constraint invariants (PK, NOT NULL, types,
  UNIQUE, CHECK, FK, index column correctness), legacy compatibility, and
  post-startup swapped-file classification.
- Phase 3 (R-3, X6, X7): exact target-path confirmation vs extensionless,
  .sqlite3, .bak, and subdirectory sibling DB detection, plus whitespace path
  rejection.

All databases are disposable files under pytest's tmp_path; Windows ACL changes
are restricted strictly to tmp_path subdirs/files and always cleaned up in finally.
"""
from __future__ import annotations

import contextlib
import getpass
import hashlib
import json
import logging
import os
import pathlib
import sqlite3
import stat
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.investigation.orchestrator import _STORE
from app.main import app
from app.persistence import db as pdb


def _configure(
    monkeypatch,
    path,
    *,
    mandatory=True,
    create="false",
    create_target=None,
    enabled=True,
    read_timeout=1.0,
):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("DATABASE_ENABLED", "true" if enabled else "false")
    monkeypatch.setenv("DATABASE_PATH", str(path))
    monkeypatch.setenv("DATABASE_MANDATORY", "true" if mandatory else "false")
    monkeypatch.setenv("DATABASE_CREATE_IF_MISSING", str(create))
    if create_target is not None:
        monkeypatch.setenv("DATABASE_CREATE_TARGET_PATH", str(create_target))
    else:
        monkeypatch.delenv("DATABASE_CREATE_TARGET_PATH", raising=False)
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


def _sha(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _seed_valid_db(path: pathlib.Path, *, journal_mode: str = "WAL") -> None:
    c = sqlite3.connect(path)
    c.execute(f"PRAGMA journal_mode={journal_mode};")
    c.executescript(pdb._SCHEMA)
    c.execute(
        "CREATE INDEX IF NOT EXISTS idx_investigations_owner_status ON investigations(owner, attribution_status);"
    )
    c.execute(
        "INSERT INTO investigations VALUES ('seed1','2026-01-01T00:00:00Z','demo','anonymous',NULL,1.0,0,'{}','ATTRIBUTION_PERMITTED')"
    )
    c.commit()
    c.close()


# ---------------------------------------------------------------------------
# Phase 1: Actual SQLite write-capability & read-only vs lock distinction
# ---------------------------------------------------------------------------
@pytest.mark.skipif(sys.platform != "win32", reason="Windows icacls ACL behavior test")
@pytest.mark.parametrize("journal_mode", ["DELETE", "WAL"])
def test_windows_directory_acl_deny_add_file_never_reports_operational(monkeypatch, tmp_path, journal_mode):
    acl_dir = tmp_path / f"acl_dir_{journal_mode.lower()}"
    acl_dir.mkdir()
    db = acl_dir / "app.db"
    _seed_valid_db(db, journal_mode=journal_mode)
    user = getpass.getuser()

    res = subprocess.run(
        ["icacls", str(acl_dir), "/deny", f"{user}:(OI)(CI)(AD,WD)"],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        pytest.skip(f"icacls unavailable/blocked in environment: {res.stderr}")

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
        subprocess.run(["icacls", str(acl_dir), "/remove:d", user], capture_output=True)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows icacls ACL behavior test")
@pytest.mark.parametrize("journal_mode", ["DELETE", "WAL"])
def test_windows_file_acl_deny_write_classified_as_readonly_not_unavailable(monkeypatch, tmp_path, journal_mode):
    db = tmp_path / f"file_acl_{journal_mode.lower()}.db"
    _seed_valid_db(db, journal_mode=journal_mode)
    user = getpass.getuser()

    # Deny file write permissions while keeping read permissions (os.access(W_OK) stays True on Windows!)
    res = subprocess.run(
        ["icacls", str(db), "/deny", f"{user}:(WD,AD,WEA,WA)"],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        pytest.skip(f"icacls unavailable/blocked in environment: {res.stderr}")

    try:
        assert os.access(db, os.W_OK) is True  # proves os.access gives a false positive here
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
        assert p["failure_category"] == "database_readonly"
    finally:
        subprocess.run(["icacls", str(db), "/remove:d", user], capture_output=True)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows icacls ACL behavior test")
def test_windows_file_acl_unreadable_fails_closed_as_unavailable(monkeypatch, tmp_path):
    db = tmp_path / "file_acl_unreadable.db"
    _seed_valid_db(db, journal_mode="DELETE")
    user = getpass.getuser()

    res = subprocess.run(
        ["icacls", str(db), "/deny", f"{user}:W"],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        pytest.skip(f"icacls unavailable/blocked in environment: {res.stderr}")

    try:
        _configure(monkeypatch, db, mandatory=True)
        r_mand = _cc()
        assert r_mand.status_code == 503
        assert "unavailable" in r_mand.json()["detail"].lower()
        assert _startup_refused()

        _configure(monkeypatch, db, mandatory=False)
        r_opt = _cc()
        assert r_opt.status_code == 200
        p = r_opt.json()["data_sources"]["persistence"]
        assert p["status"] == "UNAVAILABLE_IN_MEMORY_FALLBACK"
        assert p["durable"] is False
    finally:
        subprocess.run(["icacls", str(db), "/remove:d", user], capture_output=True)


def test_runtime_sqlite_readonly_classified_as_readonly_even_when_os_access_true(monkeypatch, tmp_path):
    """Kills X8: exercise runtime SQLITE_READONLY driver exception directly (URI ?mode=ro)."""
    db = tmp_path / "uri_ro.db"
    _seed_valid_db(db, journal_mode="DELETE")
    # Confirm OS file itself still reports writable
    assert os.access(db, os.W_OK)

    def _ro_connect():
        uri = pathlib.Path(db).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
        conn.row_factory = sqlite3.Row

        class _Ctx:
            def __enter__(self):
                return conn

            def __exit__(self, *args):
                conn.close()
                return False

        return _Ctx()

    _configure(monkeypatch, db, mandatory=True)
    pdb._initialized_paths.add(str(db))
    monkeypatch.setattr(pdb, "_connect", _ro_connect)

    r_mand = _cc()
    assert r_mand.status_code == 503
    assert "read-only" in r_mand.json()["detail"].lower()

    _configure(monkeypatch, db, mandatory=False)
    pdb._initialized_paths.add(str(db))
    r_opt = _cc()
    assert r_opt.status_code == 200
    p = r_opt.json()["data_sources"]["persistence"]
    assert p["status"] == "DEGRADED_READ_ONLY"
    assert p["durable"] is False


def test_write_probe_leaves_zero_persistent_rows_on_healthy_db(monkeypatch, tmp_path):
    db = tmp_path / "clean_probe.db"
    _seed_valid_db(db, journal_mode="WAL")
    _configure(monkeypatch, db, mandatory=True)

    with TestClient(app) as client:
        r = client.get("/api/command-center")
        assert r.status_code == 200
        assert r.json()["incidents"]["total_investigations"] == 1

    with sqlite3.connect(db) as c:
        ids = [r[0] for r in c.execute("SELECT id FROM investigations ORDER BY id").fetchall()]
    assert ids == ["seed1"]


def test_lock_contention_distinguished_from_readonly(monkeypatch, tmp_path):
    db = tmp_path / "lock_vs_ro.db"
    _seed_valid_db(db, journal_mode="DELETE")
    holder = sqlite3.connect(db, timeout=0.5, check_same_thread=False)
    try:
        holder.execute("BEGIN EXCLUSIVE")
        _configure(monkeypatch, db, mandatory=True, read_timeout=0.1)
        pdb._initialized_paths.add(str(db))
        r = _cc()
        assert r.status_code == 503
        detail = r.json()["detail"].lower()
        assert "read-only" not in detail
        assert "unavailable" in detail
    finally:
        holder.rollback()
        holder.close()

    # In WAL mode a brief concurrent writer must not falsely classify DB as DEGRADED_READ_ONLY
    db_wal = tmp_path / "wal_writer_busy.db"
    _seed_valid_db(db_wal, journal_mode="WAL")
    wal_holder = sqlite3.connect(db_wal, timeout=0.5, check_same_thread=False)
    try:
        wal_holder.execute("BEGIN IMMEDIATE")
        wal_holder.execute("UPDATE investigations SET candidate_count = 2 WHERE id = 'seed1'")
        _configure(monkeypatch, db_wal, mandatory=True, read_timeout=0.5)
        pdb._initialized_paths.add(str(db_wal))
        r_wal = _cc()
        assert r_wal.status_code == 200
        assert r_wal.json()["data_sources"]["persistence"]["status"] == "OPERATIONAL"
    finally:
        wal_holder.rollback()
        wal_holder.close()


# ---------------------------------------------------------------------------
# Phase 2: Schema constraint integrity (R-1, R-7, R-8)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "label,ddl",
    [
        (
            "missing_primary_key",
            "CREATE TABLE investigations (id TEXT, created_at TEXT NOT NULL, mode TEXT NOT NULL, owner TEXT, detector_provenance TEXT, processing_time_ms REAL, candidate_count INTEGER, data_json TEXT NOT NULL);",
        ),
        (
            "unique_without_primary_key",
            "CREATE TABLE investigations (id TEXT UNIQUE, created_at TEXT NOT NULL, mode TEXT NOT NULL, owner TEXT, detector_provenance TEXT, processing_time_ms REAL, candidate_count INTEGER, data_json TEXT NOT NULL);",
        ),
        (
            "users_missing_primary_key",
            "CREATE TABLE investigations (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, mode TEXT NOT NULL, owner TEXT, detector_provenance TEXT, processing_time_ms REAL, candidate_count INTEGER, data_json TEXT NOT NULL);"
            "CREATE TABLE users (username TEXT, password_hash TEXT NOT NULL, salt TEXT NOT NULL, created_at TEXT NOT NULL);",
        ),
        (
            "extra_required_notnull_column",
            "CREATE TABLE investigations (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, mode TEXT NOT NULL, owner TEXT, detector_provenance TEXT, processing_time_ms REAL, candidate_count INTEGER, data_json TEXT NOT NULL, tenant_id TEXT NOT NULL);",
        ),
        (
            "incompatible_declared_type_strict",
            "CREATE TABLE investigations (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, mode TEXT NOT NULL, owner TEXT, detector_provenance TEXT, processing_time_ms REAL, candidate_count INTEGER, data_json INT NOT NULL) STRICT;",
        ),
        (
            "without_rowid_check0",
            "CREATE TABLE investigations (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, mode TEXT NOT NULL, owner TEXT, detector_provenance TEXT, processing_time_ms REAL, candidate_count INTEGER, data_json TEXT NOT NULL, CHECK(0)) WITHOUT ROWID;",
        ),
        (
            "unique_on_non_pk_mode",
            "CREATE TABLE investigations (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, mode TEXT NOT NULL UNIQUE, owner TEXT, detector_provenance TEXT, processing_time_ms REAL, candidate_count INTEGER, data_json TEXT NOT NULL);",
        ),
        (
            "missing_notnull_on_data_json",
            "CREATE TABLE investigations (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, mode TEXT NOT NULL, owner TEXT, detector_provenance TEXT, processing_time_ms REAL, candidate_count INTEGER, data_json TEXT);",
        ),
        (
            "wrong_column_reserved_index",
            "CREATE TABLE investigations (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, mode TEXT NOT NULL, owner TEXT, detector_provenance TEXT, processing_time_ms REAL, candidate_count INTEGER, data_json TEXT NOT NULL, attribution_status TEXT);"
            "CREATE INDEX idx_investigations_owner_status ON investigations(mode);",
        ),
        (
            "unexpected_foreign_key",
            "CREATE TABLE ext_tenants (tid TEXT PRIMARY KEY);"
            "CREATE TABLE investigations (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, mode TEXT NOT NULL, owner TEXT REFERENCES ext_tenants(tid), detector_provenance TEXT, processing_time_ms REAL, candidate_count INTEGER, data_json TEXT NOT NULL);",
        ),
    ],
)
def test_adversarial_schema_constraints_rejected_without_mutation(monkeypatch, tmp_path, label, ddl):
    db = tmp_path / f"adv_{label}.db"
    c = sqlite3.connect(db)
    c.executescript(ddl)
    c.commit()
    initial_tables = {row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    c.close()
    before = _sha(db)

    _configure(monkeypatch, db, mandatory=True, create="false")
    r = _cc()
    assert r.status_code == 503
    assert "schema" in r.json()["detail"].lower()
    assert _startup_refused()
    assert _sha(db) == before

    # Verify _ensure_schema_sqlite did NOT add tables inside the adversarial DB
    c2 = sqlite3.connect(db)
    tables = {row[0] for row in c2.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    c2.close()
    assert tables == initial_tables


def test_missing_required_index_detected_even_after_startup(monkeypatch, tmp_path):
    db = tmp_path / "drop_idx.db"
    _seed_valid_db(db, journal_mode="WAL")
    _configure(monkeypatch, db, mandatory=True)
    with TestClient(app) as client:
        assert client.get("/api/command-center").status_code == 200

    # Drop required index after initialization
    with sqlite3.connect(db) as c:
        c.execute("DROP INDEX idx_investigations_owner_status;")
    r2 = _cc()
    assert r2.status_code == 503
    assert "schema" in r2.json()["detail"].lower()


def test_legacy_219256f_three_table_schema_still_migrates_cleanly(monkeypatch, tmp_path):
    db = tmp_path / "legacy_219256f.db"
    c = sqlite3.connect(db)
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
    payload = json.dumps({"id": "leg_219", "satellite": {"attribution_status": "ATTRIBUTION_PERMITTED"}})
    c.execute("INSERT INTO investigations VALUES ('leg_219','2026-01-01','demo','anonymous',NULL,1.0,0,?)", (payload,))
    c.commit()
    c.close()

    _configure(monkeypatch, db, mandatory=True)
    with TestClient(app) as client:
        r = client.get("/api/command-center")
    assert r.status_code == 200
    assert r.json()["incidents"]["total_investigations"] == 1
    assert r.json()["data_sources"]["persistence"]["status"] == "OPERATIONAL"
    with sqlite3.connect(db) as c2:
        inv_cols = {r[1] for r in c2.execute("PRAGMA table_info(investigations)").fetchall()}
        job_cols = {r[1] for r in c2.execute("PRAGMA table_info(jobs)").fetchall()}
        idxs = {r[1] for r in c2.execute("PRAGMA index_list(investigations)").fetchall()}
    assert "attribution_status" in inv_cols
    assert {"updated_at", "retry_count", "max_retries", "payload_json"}.issubset(job_cols)
    assert "idx_investigations_owner_status" in idxs


def test_post_startup_swapped_unrelated_db_classified_accurately(monkeypatch, tmp_path):
    """R-7: file swapped *after* startup validation must classify as unrelated/incomplete, not query_failed."""
    db = tmp_path / "swap.db"
    _seed_valid_db(db, journal_mode="DELETE")
    _configure(monkeypatch, db, mandatory=True)
    with TestClient(app) as client:
        assert client.get("/api/command-center").status_code == 200

    # Swap with unrelated SQLite DB while path stays cached in _initialized_paths
    db.unlink()
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE other_app (k TEXT PRIMARY KEY);")
    c.commit()
    c.close()
    swapped_sha = _sha(db)

    r = _cc()
    assert r.status_code == 503
    assert "does not belong to this application" in r.json()["detail"].lower()
    assert _sha(db) == swapped_sha


# ---------------------------------------------------------------------------
# Phase 3: Whitespace path, header-based sibling checks, exact-target policy
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("mandatory", [True, False])
@pytest.mark.parametrize("pad", ["trailing ", " leading"])
def test_whitespace_padded_database_path_rejected(monkeypatch, tmp_path, mandatory, pad):
    """Kills X6: whitespace-padded DATABASE_PATH must never be accepted or stripped."""
    base = tmp_path / "app.db"
    padded = (str(base) + " ") if pad.endswith(" ") else (" " + str(base))
    _configure(monkeypatch, padded, mandatory=mandatory, create="false")

    r = _cc()
    if mandatory:
        assert r.status_code == 503
        assert "path is invalid" in r.json()["detail"].lower()
        assert _startup_refused()
    else:
        assert r.status_code == 200
        p = r.json()["data_sources"]["persistence"]
        assert p["status"] != "OPERATIONAL"
        assert p["failure_category"] == "invalid_database_path"
    assert not base.exists()


@pytest.mark.parametrize(
    "sibling_rel",
    [
        "existing.sqlite3",       # Kills X7 (.sqlite3)
        "extensionless_db",       # Extensionless SQLite DB
        "app.db.bak",             # Backup SQLite DB
        "sub/nested.db",          # SQLite DB in 1-level subdirectory
    ],
)
def test_boolean_create_refuses_next_to_any_sqlite_file_regardless_of_name_or_extension(monkeypatch, tmp_path, sibling_rel):
    sibling = tmp_path / sibling_rel
    sibling.parent.mkdir(parents=True, exist_ok=True)
    _seed_valid_db(sibling, journal_mode="DELETE")

    new_target = tmp_path / "app_tpyo.db"
    _configure(monkeypatch, new_target, mandatory=True, create="true")
    assert _startup_refused()
    assert not new_target.exists()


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


def test_explicit_target_path_confirmation_allows_authorized_creation_and_blocks_typos(monkeypatch, tmp_path, caplog):
    unrelated = tmp_path / "unrelated.db"
    _seed_valid_db(unrelated, journal_mode="DELETE")

    # Mistyped path blocked when DATABASE_CREATE_IF_MISSING names the intended exact path
    intended = tmp_path / "marine_prod.db"
    mistyped = tmp_path / "marine_tpyo.db"
    _configure(monkeypatch, mistyped, mandatory=True, create=str(intended))
    assert _startup_refused()
    assert not mistyped.exists()
    assert not intended.exists()

    # Exact target confirmation succeeds even alongside unrelated.db!
    _configure(monkeypatch, intended, mandatory=True, create=str(intended))
    with _capture_app_logs(caplog, logging.WARNING):
        with TestClient(app) as client:
            r = client.get("/api/command-center")
            assert r.status_code == 200
            assert r.json()["data_sources"]["persistence"]["status"] == "OPERATIONAL"
    assert intended.is_file()
    assert any(rec.getMessage() == "database_created" for rec in caplog.records)

    # Secondary DATABASE_CREATE_TARGET_PATH pairing also blocks whitespace/mismatches and allows exact matches
    second = tmp_path / "paired_target.db"
    _configure(monkeypatch, second, mandatory=True, create="true", create_target=f"{second} ")
    assert _startup_refused()
    assert not second.exists()

    _configure(monkeypatch, second, mandatory=True, create="true", create_target=str(second))
    pdb.init_db(allow_create=True)
    assert second.is_file()
