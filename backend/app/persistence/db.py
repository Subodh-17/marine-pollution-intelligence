"""
Persistence (Section 6): SQLite by default, PostgreSQL when configured.

Design choices, and why:

  - SQLite remains the default and the only thing required to run this app
    locally - a single file, stdlib `sqlite3`, no server process.
    `DATABASE_ENABLED=false` runs fully in-memory (nothing survives a
    restart) for anyone who wants the pre-persistence behavior back.
  - Setting `DATABASE_URL` to a `postgres://`/`postgresql://` URL switches
    to a real PostgreSQL server instead, for deployments where the
    filesystem is ephemeral between restarts/deploys (e.g. most PaaS
    "free tier" containers) and SQLite's single local file would not
    survive one. This was actually installed and exercised against a real
    local PostgreSQL 16 server during development (see
    tests/test_persistence_postgres.py) - it is not untested,
    theoretical code, though it has not been run against a managed cloud
    Postgres instance specifically (see docs/DEPLOYMENT.md).
  - The application/business logic in orchestrator.py and app/main.py
    never sees this distinction at all: both backends are reached through
    the exact same six functions below (`init_db`, `save_investigation`,
    `load_investigation`, `list_investigations`, `count_investigations`,
    plus the schema/connection helpers jobs.py uses), taking and returning
    the same plain dicts/booleans either way. This is a thin dialect
    shim - translating `?` placeholders to `%s` and giving both engines'
    rows the same `row["col"]` dict-style access - not a full ORM, since
    this project's entire persisted surface is five simple queries against
    two tables' worth of columns; an ORM would be more moving parts for a
    smaller job than this shim already does.
  - Investigations are stored as a single JSON blob per row (the same dict
    `Investigation.to_dict()` already produces for the API) plus a handful
    of indexed columns for filtering/listing, rather than maintaining a
    second, parallel relational schema for a payload whose shape already
    lives in - and is entirely owned by - the orchestrator.
  - Every function opens a short-lived connection per call rather than
    holding one open for the life of the process. For this prototype's
    request volume this is simpler and safer (no shared-connection
    threading bugs across FastAPI's threadpool) than pooling; it would not
    be the right choice for a high-throughput deployment (see
    docs/DEPLOYMENT.md for the pooling note if that ever changes).
  - `save_investigation` never raises into the caller's investigation flow -
    a persistence failure is logged and swallowed, since a save-to-disk
    failure should not fail an otherwise-successful investigation the user
    is looking at right now (the in-memory store in orchestrator.py is
    still the fast path and is unaffected).
"""
from __future__ import annotations

import contextvars
import json
import os
import pathlib
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from app.config import get_settings
from app.logging_config import get_logger

_log = get_logger("persistence.db")

_initialized_paths: set[str] = set()
_SCHEMA_INIT_LOCK = threading.RLock()
SCHEMA_CREATION_WAIT_SECONDS = 1.0
_WRITE_SEQ_LOCK = threading.Lock()
_DB_WRITE_SEQ: int = 0
_FALLBACK_WRITE_SEQ: int = 0
_WRITE_SEQ_DEGRADED: bool = False

_CLEANUP_METRICS_LOCK = threading.Lock()
_PERSISTENCE_CLEANUP_METRICS: dict[str, int] = {
    "write_seq_bump_failures": 0,
    "cache_invalidation_failures": 0,
    "post_commit_lease_release_failures": 0,
    "post_commit_prune_failures": 0,
    "post_commit_log_failures": 0,
    "connection_close_failures": 0,
    "rollback_failures": 0,
}

_LAST_SAVE_RESULT: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "_LAST_SAVE_RESULT", default=None
)
_ACTIVE_CLEANUP_WARNINGS: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "_ACTIVE_CLEANUP_WARNINGS", default=None
)
_EXPECTED_SAVE_VERSION: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "_EXPECTED_SAVE_VERSION", default=None
)
_ACTIVE_OP_SAVE_CTX: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "_ACTIVE_OP_SAVE_CTX", default=None
)
_BEFORE_OP_FINALIZE_HOOK = None
_AFTER_COMMIT_BEFORE_RETURN_HOOK = None


@contextmanager
def operation_save_context(
    *,
    operation_id: str | None,
    is_deadline_exceeded_fn=None,
    is_cancel_requested_fn=None,
):
    """Binds the active operation ID into `save_investigation` for single-transaction commits."""
    token = _ACTIVE_OP_SAVE_CTX.set(
        {
            "operation_id": operation_id,
            "is_deadline_exceeded": is_deadline_exceeded_fn,
            "is_cancel_requested": is_cancel_requested_fn,
        }
    )
    try:
        yield
    finally:
        _ACTIVE_OP_SAVE_CTX.reset(token)
_INSERT_ONLY_SAVE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_INSERT_ONLY_SAVE", default=False
)


@contextmanager
def expected_save_version(version: int | None, *, insert_only: bool = False):
    """Binds an expected DB row version (and optional insert-only flag) to the current context."""
    tok_v = _EXPECTED_SAVE_VERSION.set(version)
    tok_i = _INSERT_ONLY_SAVE.set(bool(insert_only))
    try:
        yield
    finally:
        _INSERT_ONLY_SAVE.reset(tok_i)
        _EXPECTED_SAVE_VERSION.reset(tok_v)


class _CASConflictError(Exception):
    def __init__(self, expected: int, actual: int | None, *, reason: str = "concurrent_modification"):
        super().__init__(f"Optimistic concurrency conflict: expected version {expected}, found {actual}.")
        self.expected = expected
        self.actual = actual
        self.reason = reason


class _CASNotFoundError(Exception):
    def __init__(self, inv_id: str | None):
        super().__init__(f"Investigation {inv_id!r} no longer exists.")


def _safe_append_warning(warnings_list: list[str] | None, msg: str) -> None:
    try:
        if warnings_list is not None:
            warnings_list.append(msg)
        else:
            active = _ACTIVE_CLEANUP_WARNINGS.get()
            if active is not None:
                active.append(msg)
    except Exception as exc:
        _log.warning("a cleanup warning was not recorded (%s)", type(exc).__name__)


def _record_cleanup_metric(name: str, warnings_list: list[str] | None = None, msg: str | None = None) -> None:
    """Non-throwing cleanup metric recorder; safe inside post-COMMIT blocks."""
    try:
        with _CLEANUP_METRICS_LOCK:
            _PERSISTENCE_CLEANUP_METRICS[name] = _PERSISTENCE_CLEANUP_METRICS.get(name, 0) + 1
    except Exception as exc:
        _log.warning("a cleanup count was not recorded (%s)", type(exc).__name__)
    if msg is not None:
        _safe_append_warning(warnings_list, msg)


def _safe_log_post_commit(
    level: str,
    event: str,
    extra: dict[str, Any],
    warnings_list: list[str] | None = None,
) -> None:
    """Non-throwing logger wrapper for post-COMMIT diagnostics and cleanup warnings."""
    try:
        fn = getattr(_log, level, _log.warning)
        fn(event, extra=extra)
    except Exception as log_exc:
        _record_cleanup_metric(
            "post_commit_log_failures",
            warnings_list,
            f"Post-commit logging failed ({event}): {log_exc}",
        )


def _record_write_seq_degradation(exc: BaseException | None = None) -> int:
    """Non-throwing post-COMMIT write-sequence degradation recorder.

    Note on `_WRITE_SEQ_DEGRADED` recovery: `_WRITE_SEQ_DEGRADED` reflects whether
    the most recent in-process `_bump_db_write_seq()` call failed and clears once a
    subsequent `_bump_db_write_seq()` succeeds, while `write_seq_bump_failures`
    remains a cumulative audit counter. Authoritative cross-process change detection
    lives in the transactional `persistence_meta` table."""
    global _FALLBACK_WRITE_SEQ, _WRITE_SEQ_DEGRADED
    fb = -1
    try:
        with _WRITE_SEQ_LOCK:
            _FALLBACK_WRITE_SEQ += 1
            _WRITE_SEQ_DEGRADED = True
            fb = _FALLBACK_WRITE_SEQ
    except Exception:
        fb = -1
    _record_cleanup_metric("write_seq_bump_failures")
    return fb


def get_db_write_seq_state() -> tuple[int, int, bool]:
    """Returns `(primary_write_seq, fallback_write_seq, write_seq_degraded)` atomically."""
    with _WRITE_SEQ_LOCK:
        return (_DB_WRITE_SEQ, _FALLBACK_WRITE_SEQ, _WRITE_SEQ_DEGRADED)


def reset_persistence_cleanup_metrics() -> None:
    """Test helper resetting cleanup metrics and the transient `_WRITE_SEQ_DEGRADED` flag."""
    global _WRITE_SEQ_DEGRADED
    with _CLEANUP_METRICS_LOCK:
        for k in list(_PERSISTENCE_CLEANUP_METRICS.keys()):
            _PERSISTENCE_CLEANUP_METRICS[k] = 0
    with _WRITE_SEQ_LOCK:
        _WRITE_SEQ_DEGRADED = False


def reset_last_save_result() -> None:
    _LAST_SAVE_RESULT.set(None)


def get_last_save_result() -> dict[str, Any] | None:
    val = _LAST_SAVE_RESULT.get()
    if val is None:
        return None
    out = dict(val)
    if "cleanup_warnings" in out and isinstance(out["cleanup_warnings"], list):
        out["cleanup_warnings"] = list(out["cleanup_warnings"])
    return out


def get_persistence_cleanup_metrics() -> dict[str, Any]:
    with _CLEANUP_METRICS_LOCK:
        metrics = dict(_PERSISTENCE_CLEANUP_METRICS)
    with _WRITE_SEQ_LOCK:
        metrics["db_write_seq"] = _DB_WRITE_SEQ
        metrics["fallback_write_seq"] = _FALLBACK_WRITE_SEQ
        metrics["write_seq_degraded"] = _WRITE_SEQ_DEGRADED
    return metrics


def _release_or_force_cleanup_lease(lease_id: str | None) -> Exception | None:
    """Releases an artifact lease; if release raises, clears owner handle, heartbeat, and
    in-memory state while leaving on-disk files for normal expiry/recovery."""
    if not lease_id:
        return None
    try:
        from app.persistence.artifacts import release_artifact_lease
        release_artifact_lease(lease_id)
        return None
    except Exception as rel_exc:
        try:
            from app.persistence.artifacts import force_cleanup_abandoned_lease_state
            force_cleanup_abandoned_lease_state(lease_id)
        except Exception:
            try:
                from app.persistence.artifacts import _release_owner_liveness_lock_handle_only
                _release_owner_liveness_lock_handle_only(lease_id)
            except Exception as clean_exc:
                _log.warning("lease_lock_release_failed", extra={"lease_id": lease_id, "error": str(clean_exc)})
        return rel_exc


def _bump_db_write_seq() -> int:
    global _DB_WRITE_SEQ, _WRITE_SEQ_DEGRADED
    with _WRITE_SEQ_LOCK:
        _DB_WRITE_SEQ += 1
        _WRITE_SEQ_DEGRADED = False
        return _DB_WRITE_SEQ


def get_db_write_seq() -> int:
    with _WRITE_SEQ_LOCK:
        return _DB_WRITE_SEQ

# Deliberately plain, portable SQL: every type used here (TEXT, INTEGER,
# REAL) and the ON CONFLICT ... DO UPDATE SET ... EXCLUDED.col upsert
# syntax are valid, identical, in both SQLite (3.24+) and PostgreSQL
# (9.5+) - PostgreSQL is in fact where that upsert syntax originated and
# SQLite later adopted a compatible dialect of it. This lets both backends
# share one schema/query definition instead of two parallel copies.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS investigations (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    mode TEXT NOT NULL,
    owner TEXT,
    detector_provenance TEXT,
    processing_time_ms REAL,
    candidate_count INTEGER,
    data_json TEXT NOT NULL,
    attribution_status TEXT
);
CREATE INDEX IF NOT EXISTS idx_investigations_owner ON investigations(owner);
CREATE INDEX IF NOT EXISTS idx_investigations_created_at ON investigations(created_at);

CREATE TABLE IF NOT EXISTS users (
    username TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    salt TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    job_type TEXT NOT NULL,
    status TEXT NOT NULL,
    owner TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT,
    started_at TEXT,
    finished_at TEXT,
    progress_stage TEXT,
    result_investigation_id TEXT,
    error TEXT,
    retry_count INTEGER DEFAULT 0,
    max_retries INTEGER DEFAULT 0,
    payload_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs(created_at);

CREATE TABLE IF NOT EXISTS investigation_versions (
    investigation_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS persistence_meta (
    key TEXT PRIMARY KEY,
    int_value INTEGER NOT NULL DEFAULT 0,
    text_value TEXT
);

CREATE TABLE IF NOT EXISTS operations (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    operation_type TEXT NOT NULL,
    idempotency_scope TEXT,
    idempotency_key TEXT,
    request_fingerprint TEXT,
    status TEXT NOT NULL,
    progress_stage TEXT,
    result_investigation_id TEXT,
    error TEXT,
    worker_active INTEGER NOT NULL DEFAULT 0,
    deadline_exceeded INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    committing_started_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    expires_at TEXT,
    worker_instance_id TEXT,
    worker_pid INTEGER,
    heartbeat_at TEXT,
    lease_expires_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_operations_status ON operations(status);
CREATE INDEX IF NOT EXISTS idx_operations_expires_at ON operations(expires_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_operations_idempotency
    ON operations(owner, idempotency_scope, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS investigation_operations (
    operation_id TEXT PRIMARY KEY,
    investigation_id TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_inv_ops_investigation_id
    ON investigation_operations(investigation_id);
"""


class PersistenceError(Exception):
    def __init__(
        self,
        message: str = "",
        *,
        category: str = "persistence_error",
        offending_id: str | None = None,
    ):
        super().__init__(message)
        self.category = category
        self.offending_id = offending_id


class PersistenceBusyError(PersistenceError):
    """Raised when a short-timeout SQLite/DB lock wait expires during contention."""

    def __init__(
        self,
        message: str = "Database is temporarily busy; please retry shortly.",
        **kwargs,
    ):
        kwargs.setdefault("category", "database_busy")
        super().__init__(message, **kwargs)


_JSON_ERROR_MARKERS = (
    "malformed json",
    "invalid input syntax for type json",
    "invalid json",
    "expecting value",
    "unterminated string",
)
_READONLY_ERROR_MARKERS = ("readonly", "read-only")
_BUSY_ERROR_MARKERS = ("database is locked", "busy")
_CANTOPEN_ERROR_MARKERS = ("unable to open", "cannot open", "permission denied")
_UNAVAILABLE_ERROR_MARKERS = (
    "unable to open",
    "database is locked",
    "busy",
    "disk i/o",
    "no such file",
    "cannot open",
    "permission denied",
    "file is not a database",
    "connection",
    "server closed",
    "timeout",
)


_INTEGRITY_SAFE_MESSAGES = {
    "database_missing": "Expected database file is missing or empty.",
    "invalid_database_path": "Configured database path is invalid.",
    "database_corrupt": "Database file is corrupt or not a SQLite database.",
    "database_unrelated": "Configured database file does not belong to this application.",
    "database_schema_incomplete": "Configured database has an empty or incomplete application schema.",
    "database_readonly": "Configured SQLite database file is read-only and cannot accept writes.",
    "malformed_legacy_json": "Stored investigation JSON or artifact reference metadata is malformed.",
}
_SQLITE_CORRUPT_ERRORNAMES = ("SQLITE_NOTADB", "SQLITE_CORRUPT")
_SQLITE_BUSY_ERRORNAMES = ("SQLITE_BUSY", "SQLITE_BUSY_SNAPSHOT", "SQLITE_BUSY_RECOVERY")
_SQLITE_READONLY_ERRORNAMES = (
    "SQLITE_READONLY",
    "SQLITE_READONLY_CANTLOCK",
    "SQLITE_READONLY_DIRECTORY",
    "SQLITE_READONLY_RECOVERY",
    "SQLITE_READONLY_ROLLBACK",
)
_SQLITE_CANTOPEN_ERRORNAMES = (
    "SQLITE_CANTOPEN",
    "SQLITE_CANTOPEN_FULLPATH",
    "SQLITE_PERM",
)


def _sqlite_file_is_readable_valid_db(path: str | None) -> bool:
    """True when `path` exists as a regular file, begins with the SQLite header,
    and can open cleanly via `?mode=ro` to read `sqlite_master`. Distinguishes
    OS write/sidecar ACL denial (`database_readonly`) from missing or corrupt DBs."""
    if not path or path == ":memory:" or not os.path.isfile(path):
        return False
    try:
        if os.path.getsize(path) < len(_SQLITE_HEADER):
            return False
        with open(path, "rb") as fh:
            if fh.read(len(_SQLITE_HEADER)) != _SQLITE_HEADER:
                return False
        uri = pathlib.Path(path).resolve().as_uri() + "?mode=ro&immutable=1"
        ro_conn = sqlite3.connect(uri, uri=True, timeout=0.2)
        try:
            ro_conn.execute("SELECT 1 FROM sqlite_master LIMIT 1;").fetchone()
            return True
        finally:
            ro_conn.close()
    except Exception:
        return False


def _is_sqlite_readonly_exception(exc: Exception, path: str | None = None) -> bool:
    errname = getattr(exc, "sqlite_errorname", None) or ""
    msg = str(exc).lower()
    if errname in _SQLITE_READONLY_ERRORNAMES or errname.startswith("SQLITE_READONLY"):
        return True
    if any(marker in msg for marker in _READONLY_ERROR_MARKERS):
        return True
    if (
        errname in _SQLITE_CANTOPEN_ERRORNAMES
        or errname.startswith("SQLITE_CANTOPEN")
        or any(marker in msg for marker in _CANTOPEN_ERROR_MARKERS)
    ):
        return _sqlite_file_is_readable_valid_db(path)
    return False


def _is_sqlite_busy_exception(exc: Exception) -> bool:
    errname = getattr(exc, "sqlite_errorname", None) or ""
    msg = str(exc).lower()
    return bool(
        errname in _SQLITE_BUSY_ERRORNAMES
        or errname.startswith("SQLITE_BUSY")
        or any(marker in msg for marker in _BUSY_ERROR_MARKERS)
    )


def _classify_summary_error(exc: Exception, phase: str, path: str | None = None) -> tuple[str, str]:
    msg = str(exc).lower()
    errname = getattr(exc, "sqlite_errorname", None) or ""
    # Typed checks first: categories raised deliberately by the SQLite
    # preflight/schema validator, then SQLite driver corruption/busy/readonly codes.
    category = getattr(exc, "category", None)
    if isinstance(exc, PersistenceError) and category in _INTEGRITY_SAFE_MESSAGES:
        return category, _INTEGRITY_SAFE_MESSAGES[category]
    if (errname in _SQLITE_CORRUPT_ERRORNAMES
            or "file is not a database" in msg or "database disk image is malformed" in msg):
        return "database_corrupt", _INTEGRITY_SAFE_MESSAGES["database_corrupt"]
    if _is_sqlite_busy_exception(exc):
        return "database_unavailable", "Database is temporarily unavailable."
    if _is_sqlite_readonly_exception(exc, path):
        return "database_readonly", _INTEGRITY_SAFE_MESSAGES["database_readonly"]
    if phase == "connect":
        return "database_unavailable", "Database is temporarily unavailable."
    if "no such index" in msg:
        return "database_schema_incomplete", _INTEGRITY_SAFE_MESSAGES["database_schema_incomplete"]
    if isinstance(exc, json.JSONDecodeError) or any(marker in msg for marker in _JSON_ERROR_MARKERS):
        return "malformed_legacy_json", "Stored legacy investigation JSON is malformed."
    if any(marker in msg for marker in _UNAVAILABLE_ERROR_MARKERS):
        return "database_unavailable", "Database is temporarily unavailable."
    return "database_query_failed", "Database investigation summary query failed."


def _using_postgres() -> bool:
    url = get_settings().database_url
    return bool(url) and (url.startswith("postgres://") or url.startswith("postgresql://"))


def _db_path() -> str:
    return get_settings().database_path


_QMARK_RE = re.compile(r"\?")


def _to_pyformat(sql: str) -> str:
    """Translates this module's `?`-style placeholders (SQLite's dialect)
    to `%s`-style (psycopg2's dialect). Every query in this file uses
    plain `?` markers with no literal question marks in string content,
    so a straight regex substitution is exact here - there is no free-text
    user data embedded in any SQL string, only bound parameters."""
    return _QMARK_RE.sub("%s", sql)


class _DictRowCursor:
    """Wraps a psycopg2 cursor so `row["col"]` works the same way
    sqlite3.Row already does, and translates `?` placeholders to `%s` on
    the way in - the only two differences the functions below would
    otherwise need two code paths for."""

    def __init__(self, cur):
        self._cur = cur

    @property
    def rowcount(self) -> int:
        return int(getattr(self._cur, "rowcount", -1))

    def execute(self, sql: str, params: tuple = ()):
        self._cur.execute(_to_pyformat(sql), params)
        return self

    def executescript(self, sql: str):
        self._cur.execute(sql)

    def fetchone(self):
        row = self._cur.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self):
        return [dict(r) for r in self._cur.fetchall()]

    def fetchmany(self, size: int = 100):
        return [dict(r) for r in self._cur.fetchmany(size)]


def _sqlite_schema_ready_readonly(conn: sqlite3.Connection) -> bool:
    """Pure SELECT/PRAGMA check (zero writes) returning True when all expected
    tables, migrated columns, and indexes already exist on `conn`."""
    try:
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%';"
            ).fetchall()
        }
        if not {"investigations", "users", "jobs", "investigation_versions", "persistence_meta"}.issubset(tables):
            return False
        inv_cols = {r["name"] for r in conn.execute("PRAGMA table_info(investigations);").fetchall()}
        if "attribution_status" not in inv_cols:
            return False
        job_cols = {r["name"] for r in conn.execute("PRAGMA table_info(jobs);").fetchall()}
        if not {"updated_at", "retry_count", "max_retries", "payload_json"}.issubset(job_cols):
            return False
        if "operations" in tables:
            op_idx = {r["name"] for r in conn.execute("PRAGMA index_list(operations);").fetchall()}
            if not {"idx_operations_status", "idx_operations_expires_at", "idx_operations_idempotency"}.issubset(op_idx):
                return False
        _verify_sqlite_indexes(conn)
        return True
    except Exception as exc:
        _log.warning("schema_check_failed", extra={"error": type(exc).__name__})
        return False


def _ensure_schema_sqlite(conn: sqlite3.Connection, path: str) -> None:
    if path in _initialized_paths:
        return
    read_only = bool(_SQLITE_CONNECT_OPTIONS.get().get("read_only", False))
    if read_only and path != ":memory:" and _sqlite_schema_ready_readonly(conn):
        _initialized_paths.add(path)
        return
    if path != ":memory:" and not read_only:
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
        except Exception as clean_exc:
            _log.warning("sqlite_wal_mode_not_enabled", extra={"path": path, "error": str(clean_exc)})
    fully_initialized = True
    try:
        conn.executescript(_SCHEMA)
    except Exception as schema_exc:
        try:
            if conn.in_transaction:
                conn.rollback()
        except Exception as undo_exc:
            _log.warning("rollback_failed", extra={"error": type(undo_exc).__name__})
        if _is_sqlite_readonly_exception(schema_exc, path):
            return
        raise
    try:
        cur = conn.execute("PRAGMA table_info(jobs);")
        existing_cols = {row["name"] for row in cur.fetchall()}
        if existing_cols:
            if "updated_at" not in existing_cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN updated_at TEXT;")
            if "retry_count" not in existing_cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN retry_count INTEGER DEFAULT 0;")
            if "max_retries" not in existing_cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN max_retries INTEGER DEFAULT 0;")
            if "payload_json" not in existing_cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN payload_json TEXT;")
        if conn.in_transaction:
            conn.commit()
    except Exception as jobs_exc:
        if _is_sqlite_readonly_exception(jobs_exc, path):
            fully_initialized = False
        else:
            _log.warning("schema_upgrade_failed", extra={"path": path, "error": type(jobs_exc).__name__})
        try:
            if conn.in_transaction:
                conn.rollback()
        except Exception as undo_exc:
            _log.warning("rollback_failed", extra={"error": type(undo_exc).__name__})
    try:
        cur = conn.execute("PRAGMA table_info(investigations);")
        inv_cols = {row["name"] for row in cur.fetchall()}
        if inv_cols and "attribution_status" not in inv_cols:
            # Schema-only change (O(1) in SQLite); existing rows stay NULL and
            # are read through the data_json fallback in summarize_investigations.
            conn.execute("ALTER TABLE investigations ADD COLUMN attribution_status TEXT;")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS investigation_operations ("
            "operation_id TEXT PRIMARY KEY, "
            "investigation_id TEXT NOT NULL UNIQUE, "
            "created_at TEXT NOT NULL);"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_inv_ops_investigation_id "
            "ON investigation_operations(investigation_id);"
        )
        meta_cols = {r["name"] for r in conn.execute("PRAGMA table_info(persistence_meta);").fetchall()}
        if "text_value" not in meta_cols:
            conn.execute("ALTER TABLE persistence_meta ADD COLUMN text_value TEXT;")
        op_cols = {r["name"] for r in conn.execute("PRAGMA table_info(operations);").fetchall()}
        if op_cols:
            if "worker_instance_id" not in op_cols:
                conn.execute("ALTER TABLE operations ADD COLUMN worker_instance_id TEXT;")
            if "worker_pid" not in op_cols:
                conn.execute("ALTER TABLE operations ADD COLUMN worker_pid INTEGER;")
            if "heartbeat_at" not in op_cols:
                conn.execute("ALTER TABLE operations ADD COLUMN heartbeat_at TEXT;")
            if "lease_expires_at" not in op_cols:
                conn.execute("ALTER TABLE operations ADD COLUMN lease_expires_at TEXT;")
        # Covering index so status counts never read the (large) row bodies.
        # Created here, not in _SCHEMA, because legacy tables only gain the
        # column via the ALTER above.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_investigations_owner_status "
            "ON investigations(owner, attribution_status);"
        )
        if not read_only:
            missing_row = conn.execute(
                "SELECT 1 FROM investigations i "
                "LEFT JOIN investigation_versions v ON v.investigation_id = i.id "
                "WHERE v.investigation_id IS NULL LIMIT 1;"
            ).fetchone()
            if missing_row is not None:
                conn.execute(
                    "INSERT OR IGNORE INTO investigation_versions (investigation_id, version) "
                    "SELECT id, 0 FROM investigations;"
                )
        else:
            fully_initialized = False
        if conn.in_transaction:
            conn.commit()
    except Exception as inv_exc:
        if _is_sqlite_readonly_exception(inv_exc, path):
            fully_initialized = False
        else:
            _log.warning("schema_upgrade_failed", extra={"path": path, "error": type(inv_exc).__name__})
        try:
            if conn.in_transaction:
                conn.rollback()
        except Exception as undo_exc:
            _log.warning("rollback_failed", extra={"error": type(undo_exc).__name__})
    if fully_initialized:
        _initialized_paths.add(path)


def _ensure_schema_postgres(cur: _DictRowCursor, url: str) -> None:
    if url in _initialized_paths:
        return
    cur.executescript(_SCHEMA)
    mig_ok = True
    try:
        cur.execute("SAVEPOINT _sp_pg_jobs_mig;")
        cur.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS updated_at TEXT;")
        cur.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS retry_count INTEGER DEFAULT 0;")
        cur.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS max_retries INTEGER DEFAULT 0;")
        cur.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS payload_json TEXT;")
        cur.execute("RELEASE SAVEPOINT _sp_pg_jobs_mig;")
    except Exception as jobs_exc:
        mig_ok = False
        try:
            cur.execute("ROLLBACK TO SAVEPOINT _sp_pg_jobs_mig;")
            cur.execute("RELEASE SAVEPOINT _sp_pg_jobs_mig;")
        except Exception as undo_exc:
            _log.warning("rollback_failed", extra={"error": type(undo_exc).__name__})
        _safe_log_post_commit(
            "warning",
            "postgres_jobs_migration_failed",
            {"error": _redact_credentials(str(jobs_exc))},
        )
    try:
        cur.execute("SAVEPOINT _sp_pg_inv_mig;")
        cur.execute("ALTER TABLE investigations ADD COLUMN IF NOT EXISTS attribution_status TEXT;")
        cur.execute(
            "CREATE TABLE IF NOT EXISTS investigation_operations ("
            "operation_id TEXT PRIMARY KEY, "
            "investigation_id TEXT NOT NULL UNIQUE, "
            "created_at TEXT NOT NULL);"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_inv_ops_investigation_id "
            "ON investigation_operations(investigation_id);"
        )
        cur.execute("ALTER TABLE persistence_meta ADD COLUMN IF NOT EXISTS text_value TEXT;")
        cur.execute("ALTER TABLE operations ADD COLUMN IF NOT EXISTS worker_instance_id TEXT;")
        cur.execute("ALTER TABLE operations ADD COLUMN IF NOT EXISTS worker_pid INTEGER;")
        cur.execute("ALTER TABLE operations ADD COLUMN IF NOT EXISTS heartbeat_at TEXT;")
        cur.execute("ALTER TABLE operations ADD COLUMN IF NOT EXISTS lease_expires_at TEXT;")
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_investigations_owner_status "
            "ON investigations(owner, attribution_status);"
        )
        cur.execute(
            "INSERT INTO investigation_versions (investigation_id, version) "
            "SELECT id, 0 FROM investigations ON CONFLICT(investigation_id) DO NOTHING;"
        )
        cur.execute("RELEASE SAVEPOINT _sp_pg_inv_mig;")
    except Exception as inv_exc:
        mig_ok = False
        try:
            cur.execute("ROLLBACK TO SAVEPOINT _sp_pg_inv_mig;")
            cur.execute("RELEASE SAVEPOINT _sp_pg_inv_mig;")
        except Exception as undo_exc:
            _log.warning("rollback_failed", extra={"error": type(undo_exc).__name__})
        _safe_log_post_commit(
            "warning",
            "postgres_investigations_migration_failed",
            {"error": _redact_credentials(str(inv_exc))},
        )
    if mig_ok:
        _initialized_paths.add(url)


SQLITE_WRITE_BUSY_TIMEOUT_SECONDS = 30.0  # unchanged pre-existing behaviour for writes


_SQLITE_HEADER = b"SQLite format 3\x00"

# _sqlite_preflight results
_OPEN_MEMORY = "memory"                  # optional-mode ":memory:" (unchanged behaviour)
_OPEN_CREATE_OPTIONAL = "create"         # optional mode: auto-create as before
_OPEN_CREATE_ATOMIC = "create_atomic"    # mandatory + explicit first-time init, file absent
_OPEN_EXISTING = "open_existing"         # must already exist; opened with mode=rw

_REQUIRED_INVESTIGATIONS_LEGACY_COLS = frozenset({
    "id", "created_at", "mode", "owner",
    "detector_provenance", "processing_time_ms",
    "candidate_count", "data_json",
})
_KNOWN_INVESTIGATIONS_COLS = _REQUIRED_INVESTIGATIONS_LEGACY_COLS | {"attribution_status"}
_REQUIRED_INVESTIGATIONS_NOTNULL = frozenset({"created_at", "mode", "data_json"})
_INVESTIGATIONS_COL_KINDS = {
    "id": "text", "created_at": "text", "mode": "text", "owner": "text",
    "detector_provenance": "text", "processing_time_ms": "real",
    "candidate_count": "int", "data_json": "text", "attribution_status": "text",
}

_REQUIRED_USERS_COLS = frozenset({"username", "password_hash", "salt", "created_at"})
_KNOWN_USERS_COLS = _REQUIRED_USERS_COLS
_REQUIRED_USERS_NOTNULL = frozenset({"password_hash", "salt", "created_at"})
_USERS_COL_KINDS = {
    "username": "text", "password_hash": "text", "salt": "text", "created_at": "text",
}

_REQUIRED_JOBS_LEGACY_COLS = frozenset({
    "id", "job_type", "status", "owner", "created_at",
    "started_at", "finished_at", "progress_stage",
    "result_investigation_id", "error",
})
_KNOWN_JOBS_COLS = _REQUIRED_JOBS_LEGACY_COLS | {"updated_at", "retry_count", "max_retries", "payload_json"}
_REQUIRED_JOBS_NOTNULL = frozenset({"job_type", "status", "created_at"})
_JOBS_COL_KINDS = {
    "id": "text", "job_type": "text", "status": "text", "owner": "text",
    "created_at": "text", "updated_at": "text", "started_at": "text",
    "finished_at": "text", "progress_stage": "text", "result_investigation_id": "text",
    "error": "text", "retry_count": "int", "max_retries": "int", "payload_json": "text",
}

_EXPECTED_INDEXES = {
    "investigations": {
        "idx_investigations_owner": ("owner",),
        "idx_investigations_created_at": ("created_at",),
        "idx_investigations_owner_status": ("owner", "attribution_status"),
    },
    "jobs": {
        "idx_jobs_status": ("status",),
        "idx_jobs_created_at": ("created_at",),
    },
}


def _declared_type_compatible(declared_type: str | None, kind: str) -> bool:
    t = (declared_type or "").strip().upper()
    if t == "":
        return True
    if kind == "text":
        if any(bad in t for bad in ("INT", "REAL", "FLOA", "DOUB", "BLOB", "NUM", "DEC")):
            return False
        return any(good in t for good in ("TEXT", "CHAR", "CLOB"))
    if kind == "real":
        return any(good in t for good in ("REAL", "FLOA", "DOUB", "NUM", "DEC", "INT"))
    if kind == "int":
        return any(good in t for good in ("INT", "NUM"))
    return True


def _validate_sqlite_table_invariants(
    conn: sqlite3.Connection,
    table: str,
    *,
    required_cols: frozenset[str],
    known_cols: frozenset[str],
    required_notnull: frozenset[str],
    pk_col: str,
    col_kinds: dict[str, str],
) -> None:
    cols = conn.execute(f"PRAGMA table_info({table});").fetchall()
    col_map = {r["name"]: r for r in cols}
    col_names = set(col_map.keys())
    if not required_cols.issubset(col_names):
        raise PersistenceError(
            f"The '{table}' table schema is incomplete or incompatible.",
            category="database_schema_incomplete",
        )
    pk_cols = [r["name"] for r in sorted(cols, key=lambda r: r["pk"]) if r["pk"] > 0]
    if pk_cols != [pk_col]:
        raise PersistenceError(
            f"The '{table}' table is missing required primary key on '{pk_col}'.",
            category="database_schema_incomplete",
        )
    nullable_known = known_cols - {pk_col} - required_notnull
    for name, info in col_map.items():
        if name in col_kinds and not _declared_type_compatible(info["type"], col_kinds[name]):
            raise PersistenceError(
                f"The '{table}.{name}' column has an incompatible declared type.",
                category="database_schema_incomplete",
            )
        if name in required_notnull and not info["notnull"]:
            raise PersistenceError(
                f"The '{table}.{name}' column is missing NOT NULL constraint.",
                category="database_schema_incomplete",
            )
        if name in nullable_known and info["notnull"] and info["dflt_value"] is None:
            raise PersistenceError(
                f"The '{table}.{name}' column has an incompatible NOT NULL constraint.",
                category="database_schema_incomplete",
            )
        if name not in known_cols and info["notnull"] and info["dflt_value"] is None:
            raise PersistenceError(
                f"The '{table}' table has an extra required column '{name}' without default.",
                category="database_schema_incomplete",
            )
    expected_idx_map = _EXPECTED_INDEXES.get(table, {})
    for idx in conn.execute(f"PRAGMA index_list({table});").fetchall():
        idx_name = idx["name"]
        idx_cols = tuple(
            r["name"]
            for r in sorted(conn.execute(f"PRAGMA index_info('{idx_name}');").fetchall(), key=lambda r: r["seqno"])
        )
        if idx_name in expected_idx_map:
            if idx_cols != expected_idx_map[idx_name] or idx["unique"]:
                raise PersistenceError(
                    f"Existing index '{idx_name}' on '{table}' does not match expected columns.",
                    category="database_schema_incomplete",
                )
        elif idx["unique"] and idx_cols != (pk_col,):
            raise PersistenceError(
                f"Table '{table}' defines an incompatible UNIQUE constraint.",
                category="database_schema_incomplete",
            )
    if conn.execute(f"PRAGMA foreign_key_list({table});").fetchall():
        raise PersistenceError(
            f"Table '{table}' defines unexpected foreign key constraints.",
            category="database_schema_incomplete",
        )


def _verify_sqlite_indexes(conn: sqlite3.Connection, *, allow_missing: bool = False) -> None:
    """Verifies required application indexes exist and cover their exact expected columns."""
    tables = {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%';"
        ).fetchall()
    }
    for table, expected_idx_map in _EXPECTED_INDEXES.items():
        if table not in tables:
            continue
        actual_indexes: dict[str, tuple[tuple[str | None, ...], int]] = {}
        for idx in conn.execute(f"PRAGMA index_list({table});").fetchall():
            idx_name = idx["name"]
            idx_cols = tuple(
                r["name"]
                for r in sorted(
                    conn.execute(f"PRAGMA index_info('{idx_name}');").fetchall(),
                    key=lambda r: r["seqno"],
                )
            )
            actual_indexes[idx_name] = (idx_cols, int(idx["unique"]))
        for req_name, req_cols in expected_idx_map.items():
            if req_name not in actual_indexes:
                if allow_missing:
                    continue
                raise PersistenceError(
                    f"Required index '{req_name}' on '{table}' is missing.",
                    category="database_schema_incomplete",
                )
            cols, is_unique = actual_indexes[req_name]
            if cols != req_cols or is_unique:
                raise PersistenceError(
                    f"Index '{req_name}' on '{table}' has incompatible definition.",
                    category="database_schema_incomplete",
                )


def _check_sqlite_write_capability(
    conn: sqlite3.Connection,
    *,
    legacy_probe: bool = False,
    non_blocking: bool = False,
    path: str | None = None,
) -> str:
    """Verifies real SQLite write capability and INSERT constraint compatibility
    inside a rolled-back transaction (zero persistent side effects).

    Returns 'writable', 'readonly', or (only with non_blocking=True) 'locked_busy'.
    Raises PersistenceError for constraint incompatibility, corruption, or other errors."""
    probe_id = f"__cp005_probe_{uuid.uuid4().hex}"
    old_busy_ms: int | None = None
    try:
        if non_blocking:
            row = conn.execute("PRAGMA busy_timeout").fetchone()
            old_busy_ms = int(row[0]) if row is not None else 0
            conn.execute("PRAGMA busy_timeout = 0;")
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute("SAVEPOINT _cp005_write_probe;")
        if legacy_probe:
            conn.execute(
                """INSERT INTO investigations
                   (id, created_at, mode, owner, detector_provenance, processing_time_ms,
                    candidate_count, data_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET data_json=excluded.data_json""",
                (probe_id, "2026-01-01T00:00:00+00:00", "demo", None, None, 1.0, 0, "{}"),
            )
        else:
            conn.execute(
                """INSERT INTO investigations
                   (id, created_at, mode, owner, detector_provenance, processing_time_ms,
                    candidate_count, data_json, attribution_status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET data_json=excluded.data_json""",
                (probe_id, "2026-01-01T00:00:00+00:00", "demo", None, None, 1.0, 0, "{}", None),
            )
        return "writable"
    except Exception as exc:
        errname = getattr(exc, "sqlite_errorname", None) or ""
        msg = str(exc).lower()
        if non_blocking and (
            errname in _SQLITE_BUSY_ERRORNAMES
            or errname.startswith("SQLITE_BUSY")
            or any(m in msg for m in _BUSY_ERROR_MARKERS)
        ):
            return "locked_busy"
        if _is_sqlite_readonly_exception(exc, path):
            return "readonly"
        if errname in _SQLITE_CORRUPT_ERRORNAMES or "malformed" in msg or "file is not a database" in msg:
            raise PersistenceError(_INTEGRITY_SAFE_MESSAGES["database_corrupt"], category="database_corrupt") from exc
        if isinstance(exc, sqlite3.IntegrityError) or any(
            m in msg for m in (
                "on conflict clause",
                "constraint failed",
                "has no column named",
                "no such table",
                "datatype mismatch",
                "cannot store",
            )
        ):
            raise PersistenceError(
                _INTEGRITY_SAFE_MESSAGES["database_schema_incomplete"],
                category="database_schema_incomplete",
            ) from exc
        category, safe_msg = _classify_summary_error(exc, "query", path)
        raise PersistenceError(safe_msg, category=category) from exc
    finally:
        try:
            conn.rollback()
        except Exception as undo_exc:
            _log.warning("rollback_failed", extra={"error": type(undo_exc).__name__})
        if old_busy_ms is not None:
            try:
                conn.execute(f"PRAGMA busy_timeout = {old_busy_ms};")
            except Exception as undo_exc:
                _log.warning("busy_timeout_not_restored", extra={"error": type(undo_exc).__name__})


def _await_schema_from_other_process(conn: sqlite3.Connection, path: str) -> None:
    """Wait briefly while another process that has just created this file adds its tables.

    `_SCHEMA_INIT_LOCK` covers threads of one process only. A file older than a few seconds is not
    being created, so an old empty or foreign database is still refused at once.
    """
    if get_settings().database_mandatory:
        return  # created under a temporary name and linked in whole, so never seen half-built
    deadline = time.monotonic() + SCHEMA_CREATION_WAIT_SECONDS
    while time.monotonic() < deadline and not _sqlite_schema_ready_readonly(conn):
        try:
            if time.time() - os.path.getmtime(path) > SCHEMA_CREATION_WAIT_SECONDS:
                return
        except OSError:
            return
        time.sleep(0.05)


def _validate_sqlite_application_schema(
    conn: sqlite3.Connection,
    *,
    mandatory: bool | None = None,
    path: str | None = None,
    probe_write: bool = True,
) -> None:
    """Verifies BEFORE any DDL/migration runs that an existing SQLite database
    belongs to this application (current or supported legacy schema + constraint
    invariants) rather than being empty, partial, unrelated, or incompatible."""
    if mandatory is None:
        mandatory = get_settings().database_mandatory
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%';"
    ).fetchall()
    tables = {r["name"] for r in rows}
    if not tables:
        raise PersistenceError(
            "SQLite database contains an empty schema (no tables).",
            category="database_schema_incomplete",
        )
    if "investigations" not in tables:
        if "users" in tables or "jobs" in tables:
            raise PersistenceError(
                "SQLite database has an incomplete application schema (missing investigations table).",
                category="database_schema_incomplete",
            )
        raise PersistenceError(
            "SQLite database does not belong to this application.",
            category="database_unrelated",
        )
    _validate_sqlite_table_invariants(
        conn,
        "investigations",
        required_cols=_REQUIRED_INVESTIGATIONS_LEGACY_COLS,
        known_cols=_KNOWN_INVESTIGATIONS_COLS,
        required_notnull=_REQUIRED_INVESTIGATIONS_NOTNULL,
        pk_col="id",
        col_kinds=_INVESTIGATIONS_COL_KINDS,
    )
    if "users" in tables:
        _validate_sqlite_table_invariants(
            conn,
            "users",
            required_cols=_REQUIRED_USERS_COLS,
            known_cols=_KNOWN_USERS_COLS,
            required_notnull=_REQUIRED_USERS_NOTNULL,
            pk_col="username",
            col_kinds=_USERS_COL_KINDS,
        )
    if "jobs" in tables:
        _validate_sqlite_table_invariants(
            conn,
            "jobs",
            required_cols=_REQUIRED_JOBS_LEGACY_COLS,
            known_cols=_KNOWN_JOBS_COLS,
            required_notnull=_REQUIRED_JOBS_NOTNULL,
            pk_col="id",
            col_kinds=_JOBS_COL_KINDS,
        )
    _validate_sqlite_bootstrap_binding(conn, tables=tables, mandatory=mandatory, path=path)
    if probe_write:
        cap = _check_sqlite_write_capability(conn, legacy_probe=True, non_blocking=not mandatory, path=path)
        if cap == "readonly" and mandatory:
            raise PersistenceError(
                _INTEGRITY_SAFE_MESSAGES["database_readonly"],
                category="database_readonly",
            )


def _validate_sqlite_bootstrap_binding(
    conn: sqlite3.Connection,
    *,
    tables: set[str],
    mandatory: bool,
    path: str | None,
) -> None:
    if path is None or path == ":memory:" or not os.path.exists(path):
        return
    abs_path = os.path.abspath(path)
    expected_norm = os.path.normcase(abs_path)
    expected_base = os.path.basename(abs_path)
    marker_path = _bootstrap_marker_path(abs_path)
    settings = get_settings()
    if mandatory and settings.app_env == "production" and not os.path.exists(marker_path):
        raise PersistenceError(
            "Persistent SQLite bootstrap completion marker is missing; refusing unverified production database.",
            category="invalid_database_path",
        )
    if "persistence_meta" not in tables:
        return
    meta_cols = {r["name"] for r in conn.execute("PRAGMA table_info(persistence_meta);").fetchall()}
    if "text_value" not in meta_cols:
        return
    row = conn.execute(
        "SELECT text_value FROM persistence_meta WHERE key = 'bootstrap_state'"
    ).fetchone()
    if row is None or not row["text_value"]:
        return
    try:
        payload = json.loads(row["text_value"])
        if not isinstance(payload, dict):
            raise ValueError("bootstrap_state payload must be JSON object")
    except Exception as exc:
        raise PersistenceError(
            "Database bootstrap metadata is corrupted; verify persistent disk before startup.",
            category="invalid_database_path",
        ) from exc
    if (
        str(payload.get("database_path_norm") or "") != expected_norm
        or str(payload.get("database_basename") or "") != expected_base
    ):
        raise PersistenceError(
            "Database bootstrap metadata mismatches configured DATABASE_PATH; verify mount and path.",
            category="invalid_database_path",
        )


def _sqlite_header_matches(file_path: str) -> bool:
    try:
        if os.path.isfile(file_path) and os.path.getsize(file_path) >= len(_SQLITE_HEADER):
            with open(file_path, "rb") as fh:
                return fh.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER
    except OSError:
        return False
    return False


def _sqlite_preflight(path: str, allow_create: bool) -> str:
    """Integrity checks before opening a SQLite database; returns how to open it.

    With DATABASE_MANDATORY=true a database is never silently created or
    initialized: the file must already exist, be non-empty and start with
    the SQLite header. The only exception is explicit first-time initialization
    (`allow_create`, startup only), and then only the file itself is created -
    never its parent directory. Raises a categorized PersistenceError otherwise.
    Messages omit the path (they can reach /ready); operators know DATABASE_PATH.
    """
    if not path or path != path.strip():
        raise PersistenceError(
            "Configured SQLite DATABASE_PATH is invalid.",
            category="invalid_database_path",
        )
    settings = get_settings()
    mandatory = settings.database_mandatory
    if path == ":memory:":
        if mandatory:
            raise PersistenceError(
                "DATABASE_MANDATORY is true but DATABASE_PATH is ':memory:', which is never durable.",
                category="invalid_database_path",
            )
        return _OPEN_MEMORY
    if os.path.isdir(path):
        raise PersistenceError(
            "Configured SQLite DATABASE_PATH points to a directory, not a database file.",
            category="invalid_database_path",
        )
    if not mandatory:
        return _OPEN_CREATE_OPTIONAL
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    target_name = os.path.basename(abs_path)
    if not target_name or not os.path.isdir(parent):
        raise PersistenceError(
            "DATABASE_MANDATORY is true and the directory configured for the SQLite "
            "database does not exist; refusing to create it.",
            category="invalid_database_path",
        )
    marker_path = _bootstrap_marker_path(abs_path)
    if not os.path.exists(path):
        if os.path.exists(marker_path):
            _validate_bootstrap_marker(marker_path, abs_path)
            raise PersistenceError(
                "DATABASE_MANDATORY is true and initial SQLite bootstrap was already completed on this disk, "
                "but the expected database file is missing; refusing to create an empty replacement even if "
                "DATABASE_CREATE_IF_MISSING is still set.",
                category="database_missing",
            )
        if allow_create:
            # Check for orphaned bootstrap markers on this disk whose DB is now missing
            # (e.g., DATABASE_PATH shifted or wrong mount/filename after previous bootstrap).
            try:
                for entry in os.listdir(parent):
                    if entry.startswith(".") and entry.endswith(".bootstrap.json"):
                        sibling_marker = os.path.join(parent, entry)
                        payload = _validate_bootstrap_marker(sibling_marker, abs_path, allow_other_db=True)
                        other_base = str(payload.get("database_basename") or "")
                        other_db = os.path.join(parent, other_base) if other_base else ""
                        if not other_base or not os.path.exists(other_db):
                            raise PersistenceError(
                                "Persistent disk already holds a bootstrap marker for a missing SQLite database; "
                                "refusing to create an empty replacement at a different DATABASE_PATH.",
                                category="invalid_database_path",
                            )
            except PersistenceError:
                raise
            except OSError as exc:
                _log.warning("the database folder could not be searched (%s)", type(exc).__name__)
            target_auth = settings.database_create_target_path
            if target_auth is not None:
                if not target_auth or target_auth != target_auth.strip():
                    raise PersistenceError(
                        "Authorized first-time database creation path is invalid.",
                        category="invalid_database_path",
                    )
                auth_abs = os.path.normcase(os.path.abspath(os.path.expanduser(target_auth)))
                if auth_abs != os.path.normcase(abs_path):
                    raise PersistenceError(
                        "DATABASE_MANDATORY is true, but DATABASE_PATH does not match the authorized first-time creation target path.",
                        category="invalid_database_path",
                    )
                return _OPEN_CREATE_ATOMIC
            # Unconfirmed boolean DATABASE_CREATE_IF_MISSING=true: scan contents of files
            # (header magic bytes regardless of extension) in `parent` and 1-level subdirs
            # so mistyped paths cannot overwrite/shadow .sqlite3, .bak, extensionless, or subdir DBs.
            try:
                for entry in os.listdir(parent):
                    if entry == target_name or entry.startswith(f".{target_name}.creating-"):
                        continue
                    if entry.startswith(".") and entry.endswith(".bootstrap.json"):
                        raise PersistenceError(
                            "DATABASE_MANDATORY is true with boolean DATABASE_CREATE_IF_MISSING=true, but a persistent bootstrap marker already exists in the target directory; set DATABASE_CREATE_IF_MISSING to the exact DATABASE_PATH.",
                            category="invalid_database_path",
                        )
                    candidate = os.path.join(parent, entry)
                    if os.path.isfile(candidate):
                        if _sqlite_header_matches(candidate):
                            raise PersistenceError(
                                "DATABASE_MANDATORY is true with boolean DATABASE_CREATE_IF_MISSING=true, but another SQLite database exists in the target directory; set DATABASE_CREATE_IF_MISSING to the exact DATABASE_PATH to confirm creation.",
                                category="invalid_database_path",
                            )
                    elif os.path.isdir(candidate):
                        try:
                            for sub in os.listdir(candidate):
                                sub_path = os.path.join(candidate, sub)
                                if _sqlite_header_matches(sub_path):
                                    raise PersistenceError(
                                        "DATABASE_MANDATORY is true with boolean DATABASE_CREATE_IF_MISSING=true, but a SQLite database exists in a subdirectory; set DATABASE_CREATE_IF_MISSING to the exact DATABASE_PATH to confirm creation.",
                                        category="invalid_database_path",
                                    )
                        except OSError as exc:
                            _log.warning("a database subfolder could not be searched (%s)", type(exc).__name__)
            except PersistenceError:
                raise
            except OSError as exc:
                _log.warning("the database folder could not be listed (%s)", type(exc).__name__)
            return _OPEN_CREATE_ATOMIC
        raise PersistenceError(
            "DATABASE_MANDATORY is true and the expected SQLite database file does not "
            "exist; refusing to create an empty replacement. For a deliberate first-time "
            "installation start once with DATABASE_CREATE_IF_MISSING=<exact DATABASE_PATH>.",
            category="database_missing",
        )
    if os.path.exists(marker_path):
        _validate_bootstrap_marker(marker_path, abs_path)
    if not os.path.isfile(path):
        raise PersistenceError(
            "Configured SQLite DATABASE_PATH is not a regular file.",
            category="invalid_database_path",
        )
    # SQLite treats a 0-byte file as a valid empty database and would
    # silently write a fresh schema into it - the same silent replacement as
    # a missing file. Refused even when creation is allowed: an existing
    # file is never overwritten or initialized; remove it deliberately.
    if os.path.getsize(path) == 0:
        raise PersistenceError(
            "DATABASE_MANDATORY is true and the expected SQLite database file is empty "
            "(0 bytes); refusing to initialize it as a new database. Remove the empty file "
            "and start once with DATABASE_CREATE_IF_MISSING=<exact DATABASE_PATH> for a first-time installation.",
            category="database_missing",
        )
    with open(path, "rb") as fh:
        header = fh.read(len(_SQLITE_HEADER))
    if header != _SQLITE_HEADER:
        raise PersistenceError(
            "Configured SQLite database file does not start with a SQLite header.",
            category="database_corrupt",
        )
    return _OPEN_EXISTING


def _bootstrap_marker_path(path: str) -> str:
    abs_path = os.path.abspath(path)
    return os.path.join(os.path.dirname(abs_path), f".{os.path.basename(abs_path)}.bootstrap.json")


def _validate_bootstrap_marker(
    marker_path: str,
    abs_path: str,
    *,
    allow_other_db: bool = False,
) -> dict[str, Any]:
    try:
        with open(marker_path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        if not isinstance(payload, dict):
            raise ValueError("marker payload must be a JSON object")
    except Exception as exc:
        raise PersistenceError(
            "Persistent SQLite bootstrap marker is unreadable or corrupted; refusing automatic recreation.",
            category="invalid_database_path",
        ) from exc
    if not allow_other_db:
        expected_norm = os.path.normcase(os.path.abspath(abs_path))
        recorded_norm = str(payload.get("database_path_norm") or "")
        recorded_base = str(payload.get("database_basename") or "")
        if recorded_norm != expected_norm or recorded_base != os.path.basename(os.path.abspath(abs_path)):
            raise PersistenceError(
                "Persistent SQLite bootstrap marker mismatches configured DATABASE_PATH; verify disk mount and path.",
                category="invalid_database_path",
            )
    return payload


def record_bootstrap_state_metadata(path: str, payload: dict[str, Any]) -> None:
    """Persist durable bootstrap provenance inside SQLite `persistence_meta`."""
    encoded = json.dumps(payload, sort_keys=True)
    with _connect() as conn:
        conn.execute(
            """INSERT INTO persistence_meta (key, int_value, text_value)
               VALUES ('bootstrap_state', 1, ?)
               ON CONFLICT(key) DO UPDATE SET int_value = 1, text_value = excluded.text_value""",
            (encoded,),
        )


def _write_bootstrap_marker(path: str) -> None:
    abs_path = os.path.abspath(path)
    marker_path = _bootstrap_marker_path(abs_path)
    tmp_marker = os.path.join(
        os.path.dirname(abs_path),
        f".{os.path.basename(abs_path)}.bootstrap.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}",
    )
    payload = {
        "version": 1,
        "database_path_norm": os.path.normcase(abs_path),
        "database_basename": os.path.basename(abs_path),
        "bootstrapped_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        with open(tmp_marker, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_marker, marker_path)
    except OSError as exc:
        try:
            os.remove(tmp_marker)
        except OSError as exc:
            _log.warning("a temporary file could not be removed (%s)", type(exc).__name__)
        raise PersistenceError(
            "Could not write persistent SQLite bootstrap completion marker.",
            category="database_write_failed",
        ) from exc


def _create_sqlite_database_atomically(path: str) -> None:
    """Explicit first-time creation of a mandatory SQLite database.

    The schema is built in a temporary file in the same directory, which is
    then hard-linked into place. `os.link` fails if the target already
    exists, so an existing database (e.g. created concurrently by another
    worker) is never overwritten; a failure at any point leaves no file at
    `path` - never a 0-byte or half-initialized one."""
    directory = os.path.dirname(os.path.abspath(path))
    tmp = os.path.join(
        directory, f".{os.path.basename(path)}.creating-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    )
    try:
        conn = sqlite3.connect(tmp, timeout=SQLITE_WRITE_BUSY_TIMEOUT_SECONDS)
        try:
            conn.row_factory = sqlite3.Row
            _ensure_schema_sqlite(conn, tmp)
            # Leave no -wal/-shm sidecars behind the temporary name; the real
            # path is switched to WAL by its own first _ensure_schema_sqlite.
            conn.execute("PRAGMA journal_mode = DELETE;")
            conn.commit()
        finally:
            conn.close()
            _initialized_paths.discard(tmp)
        with open(tmp, "rb") as fh:
            if fh.read(len(_SQLITE_HEADER)) != _SQLITE_HEADER:
                raise PersistenceError(
                    "First-time SQLite database initialization produced an invalid file.",
                    category="database_corrupt",
                )
        try:
            os.link(tmp, path)
            created = True
        except FileExistsError:
            created = False
        except OSError:
            # Filesystems without hard links: Windows os.rename refuses an
            # existing target, so it is non-overwriting there; elsewhere
            # there is no portable non-overwriting fallback.
            if os.name != "nt":
                raise
            try:
                os.rename(tmp, path)
                created = True
            except FileExistsError:
                created = False
        if created:
            _write_bootstrap_marker(path)
            _log.warning("database_created", extra={"path": path, "reason": "DATABASE_CREATE_IF_MISSING"})
        else:
            _log.info("database_created_concurrently_by_another_process", extra={"path": path})
    finally:
        for suffix in ("", "-journal", "-wal", "-shm"):
            try:
                os.remove(tmp + suffix)
            except FileNotFoundError:
                pass
            except OSError as e:  # pragma: no cover - best-effort cleanup
                _log.warning("database_temp_cleanup_failed", extra={"error": str(e)})


@contextmanager
def _connect_sqlite(
    allow_create: bool = False,
    busy_timeout_s: float | None = None,
    read_only: bool = False,
    probe_write: bool | None = None,
) -> Iterator[sqlite3.Connection]:
    """`allow_create` is only ever True for an explicit first-time
    initialization (init_db at startup with DATABASE_CREATE_IF_MISSING);
    request paths never create a mandatory database. `busy_timeout_s`
    bounds lock waits for read-only callers; None keeps the write default."""
    path = _db_path()
    timeout = SQLITE_WRITE_BUSY_TIMEOUT_SECONDS if busy_timeout_s is None else busy_timeout_s
    conn = None
    # Serialize first-time schema validation/bootstrap per process when a DB path
    # has not yet been initialized so concurrent optional-mode threads cannot
    # race against a half-initialized newly created file (TOCTOU empty schema).
    init_lock = _SCHEMA_INIT_LOCK if path not in _initialized_paths else None
    if init_lock is not None:
        init_lock.acquire()
    try:
        open_mode = _sqlite_preflight(path, allow_create)
        was_nonempty_existing = (
            path != ":memory:"
            and os.path.isfile(path)
            and os.path.getsize(path) > 0
        )
        if open_mode == _OPEN_MEMORY:
            conn = sqlite3.connect(path, timeout=timeout)
        elif open_mode == _OPEN_CREATE_OPTIONAL:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            conn = sqlite3.connect(path, timeout=timeout)
        else:
            if open_mode == _OPEN_CREATE_ATOMIC:
                _create_sqlite_database_atomically(path)
            # mode=rw: SQLite itself refuses to create the file, closing the
            # gap between the checks above and the open.
            conn = sqlite3.connect(
                pathlib.Path(path).resolve().as_uri() + "?mode=rw", timeout=timeout, uri=True
            )
        conn.row_factory = sqlite3.Row
        if path != ":memory:":
            try:
                timeout_ms = max(1, int(round(timeout * 1000))) if timeout > 0 else 0
                conn.execute(f"PRAGMA busy_timeout = {timeout_ms};")
                # Read-only callers skip PRAGMA synchronous (it only affects
                # writes): under a lock every statement waits the full busy
                # timeout, so an extra swallowed statement doubles the wait.
                if not read_only and busy_timeout_s is None:
                    conn.execute("PRAGMA synchronous = NORMAL;")
            except Exception as exc:
                _log.debug("the SQLite speed setting was not accepted (%s)", type(exc).__name__)
        eff_probe_write = (not read_only) if probe_write is None else bool(probe_write)
        validate_existing = (
            (open_mode == _OPEN_EXISTING or was_nonempty_existing)
            and path not in _initialized_paths
        )
        if validate_existing:
            _await_schema_from_other_process(conn, path)
            _validate_sqlite_application_schema(
                conn,
                mandatory=get_settings().database_mandatory,
                path=path,
                probe_write=eff_probe_write,
            )
        if read_only and was_nonempty_existing and path != ":memory:":
            # Read paths on existing DBs (modern or legacy pre-6G/pre-attribution/pre-index)
            # never run schema DDL, WAL changes, or version backfill DML.
            if path not in _initialized_paths and _sqlite_schema_ready_readonly(conn):
                _initialized_paths.add(path)
            if validate_existing:
                _verify_sqlite_indexes(conn, allow_missing=True)
        else:
            _ensure_schema_sqlite(conn, path)
            if validate_existing:
                _verify_sqlite_indexes(conn)
    except Exception:
        if conn is not None:
            try:
                conn.rollback()
            except Exception as undo_exc:
                _log.warning("rollback_failed", extra={"error": type(undo_exc).__name__})
            try:
                conn.close()
            except Exception as exc:
                _log.debug("the failed connection was not closed cleanly (%s)", type(exc).__name__)
        if init_lock is not None:
            init_lock.release()
        raise
    if init_lock is not None:
        init_lock.release()
    tx_committed = False
    try:
        yield conn
        conn.commit()
        tx_committed = True
    except Exception:
        try:
            conn.rollback()
        except Exception as rb_exc:
            _record_cleanup_metric("rollback_failures")
            _safe_log_post_commit("warning", "sqlite_rollback_failed", {"error": str(rb_exc)})
        raise
    finally:
        try:
            conn.close()
        except Exception as close_exc:
            _record_cleanup_metric(
                "connection_close_failures",
                msg=f"SQLite connection close failed (committed={tx_committed}): {close_exc}",
            )
            _safe_log_post_commit(
                "warning",
                "sqlite_conn_close_failed",
                {"committed": tx_committed, "error": str(close_exc)},
            )


@contextmanager
def _connect_postgres() -> Iterator[_DictRowCursor]:
    try:
        import psycopg2
        import psycopg2.extras
    except ImportError as e:  # pragma: no cover - exercised via skip, see tests
        raise PersistenceError(
            "DATABASE_URL is set to a PostgreSQL URL but the psycopg2-binary "
            "package is not installed. Run: pip install psycopg2-binary "
            "(see requirements-postgres.txt / docs/DEPLOYMENT.md)."
        ) from e
    url = get_settings().database_url
    try:
        # Keepalives notice a dead network within about a minute; the system default is two hours.
        conn = psycopg2.connect(url, connect_timeout=10, keepalives_idle=30, keepalives_interval=10, keepalives_count=3)
    except Exception as e:
        safe_err = _redact_credentials(str(e))
        safe_url = _redact_credentials(url or "")
        raise PersistenceError(f"PostgreSQL connection to {safe_url!r} failed: {safe_err}") from e
    try:
        # RealDictCursor is what makes `row["col"]` (and the plain
        # `dict(row)` calls below) work identically to sqlite3.Row's
        # dict-style access - the default psycopg2 cursor returns plain
        # tuples, which `dict()` would silently misinterpret rather than
        # raise a clear error for (a single (long_string, short_string)
        # row looks enough like a malformed 2-item mapping input to trip
        # dict()'s "sequence element has wrong length" path instead of an
        # obviously-wrong-type error), so this is not optional.
        tx_committed = False
        cur = _DictRowCursor(conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor))
        _ensure_schema_postgres(cur, url)
        yield cur
        conn.commit()
        tx_committed = True
    except Exception:
        try:
            conn.rollback()
        except Exception as rb_exc:
            _record_cleanup_metric("rollback_failures")
            _safe_log_post_commit("warning", "postgres_rollback_failed", {"error": str(rb_exc)})
        raise
    finally:
        try:
            conn.close()
        except Exception as close_exc:
            _record_cleanup_metric(
                "connection_close_failures",
                msg=f"PostgreSQL connection close failed (committed={tx_committed}): {close_exc}",
            )
            _safe_log_post_commit(
                "warning",
                "postgres_conn_close_failed",
                {"committed": tx_committed, "error": str(close_exc)},
            )


# SQLite-only connection options (allow_create / busy_timeout_s, see
# _connect_sqlite), scoped to the current call via a context variable so
# `_connect()` keeps its zero-argument signature for every caller (and for
# tests that substitute it). Context variables are per-thread/per-task, so
# concurrent requests cannot see each other's options.
_SQLITE_CONNECT_OPTIONS: contextvars.ContextVar[dict] = contextvars.ContextVar(
    "_SQLITE_CONNECT_OPTIONS", default={}
)


@contextmanager
def _sqlite_connect_options(**options):
    token = _SQLITE_CONNECT_OPTIONS.set(options)
    try:
        yield
    finally:
        _SQLITE_CONNECT_OPTIONS.reset(token)


@contextmanager
def _connect():
    """Yields a connection-like object supporting `.execute(sql, params)`
    returning something with `.fetchone()`/`.fetchall()` giving
    dict-style row access, backed by SQLite or PostgreSQL depending on
    configuration. This is the ONLY function below that knows which
    backend is active - everything else is written once against this
    common interface. SQLite options come from `_sqlite_connect_options`;
    PostgreSQL ignores them."""
    if _using_postgres():
        with _connect_postgres() as cur:
            yield cur
    else:
        with _connect_sqlite(**_SQLITE_CONNECT_OPTIONS.get()) as conn:
            yield conn


def reset_schema_cache() -> None:
    """Test helper: forces the next `_connect()` to re-run
    `CREATE TABLE IF NOT EXISTS` (needed after pointing DATABASE_PATH/
    DATABASE_URL at a fresh target in a test - a *new* target is handled
    automatically; this is only needed if a test reuses an already-seen
    target and expects tables to not yet exist)."""
    _initialized_paths.clear()


_CREDENTIALS_IN_URL_RE = re.compile(r"://([^:/@\s]+):([^@/\s]*)@")


def _redact_credentials(text: str) -> str:
    """Masks the password portion of any `scheme://user:password@host`
    substring in `text` (keeping the username visible, since it's useful
    for diagnosing "wrong user" vs "wrong password" without ever
    reproducing the password itself). Applied to EVERY message this
    module raises or logs that might contain `database_url` or a
    driver-generated string derived from it - `init_db()`'s own
    diagnostic-target string, and defensively, the driver exception's
    `str(e)` too, in case a future psycopg2 version or connection error
    variant ever echoes the DSN back (this project's error DID leak the
    password here during development - a misconfigured DATABASE_URL's
    connection failure surfaced through both the startup log and the
    publicly-reachable, unauthenticated GET /ready endpoint - until this
    redaction was added; see docs/DEPLOYMENT.md and the security-audit
    section of the upgrade request this fixes)."""
    return _CREDENTIALS_IN_URL_RE.sub(r"://\1:***@", text)


def init_db(allow_create: bool = False, *, explicit_bootstrap: bool = False) -> None:
    """Explicitly creates the schema if it doesn't already exist. Not
    required before calling the functions below (they self-initialize on
    first use), but useful to call once at app startup so a broken
    DATABASE_PATH/DATABASE_URL (e.g. an unwritable directory, or an
    unreachable Postgres host) fails fast and loudly instead of on the
    first investigation.

    `allow_create` matters only for SQLite with DATABASE_MANDATORY=true: it
    permits creating a missing database file. The app lifespan passes
    DATABASE_CREATE_IF_MISSING here; every other caller (/ready, tests)
    leaves it False, so a mandatory database that disappears after
    startup is reported, never silently recreated."""
    eff_allow_create = bool(allow_create)
    if eff_allow_create and get_settings().app_env == "production" and not explicit_bootstrap:
        _log.warning(
            "database_auto_create_blocked_in_production",
            extra={"path": None if _using_postgres() else _db_path()},
        )
        eff_allow_create = False
    try:
        with _sqlite_connect_options(allow_create=eff_allow_create), _connect() as conn:
            if not _using_postgres() and isinstance(conn, sqlite3.Connection) and _db_path() != ":memory:":
                _verify_sqlite_indexes(conn)
                cap = _check_sqlite_write_capability(conn, legacy_probe=False, non_blocking=False, path=_db_path())
                if cap == "readonly":
                    raise PersistenceError(
                        _INTEGRITY_SAFE_MESSAGES["database_readonly"],
                        category="database_readonly",
                    )
    except PersistenceError:
        raise
    except Exception as e:
        db_target_path = None if _using_postgres() else _db_path()
        category, safe_msg = _classify_summary_error(e, "connect", db_target_path)
        target = _redact_credentials(get_settings().database_url or _db_path())
        detail = _redact_credentials(str(e))
        _log.error(
            "database_init_failed",
            extra={"target": target, "category": category, "error": detail},
        )
        raise PersistenceError(safe_msg, category=category) from e


def _increment_persisted_write_seq_tx(conn) -> int | None:
    """Atomically advances the database-backed write sequence inside the active write transaction."""
    conn.execute(
        """INSERT INTO persistence_meta (key, int_value)
           VALUES ('write_seq', 1)
           ON CONFLICT(key) DO UPDATE SET int_value = persistence_meta.int_value + 1"""
    )
    row = conn.execute(
        "SELECT int_value FROM persistence_meta WHERE key = 'write_seq'"
    ).fetchone()
    if row is None:
        return None
    try:
        return int(row["int_value"])
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def _read_persisted_db_write_seq_detail() -> dict[str, Any]:
    """Reads `persistence_meta['write_seq']` without DDL/writes.

    Missing `persistence_meta` tables (e.g. legacy DBs during a rolling upgrade before
    schema initialization) NEVER claim a healthy zero sequence `(0, True)`; they return
    an explicit unavailable/degraded state so pruning defers safely."""
    settings = get_settings()
    if not settings.database_enabled:
        return {"available": True, "seq": None, "degraded": False, "reason": "disabled"}
    if not _using_postgres() and settings.database_path == ":memory:":
        return {"available": True, "seq": None, "degraded": False, "reason": "in_memory"}
    try:
        with _sqlite_connect_options(
            busy_timeout_s=min(0.25, settings.database_read_busy_timeout_seconds),
            read_only=True,
        ), _connect() as conn:
            if not _using_postgres():
                tbl = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'persistence_meta'"
                ).fetchone()
                if tbl is None:
                    return {
                        "available": False,
                        "seq": None,
                        "degraded": True,
                        "reason": "missing_persistence_meta_table",
                    }
            row = conn.execute(
                "SELECT int_value FROM persistence_meta WHERE key = 'write_seq'"
            ).fetchone()
            if row is None:
                return {"available": True, "seq": 0, "degraded": False, "reason": None}
            return {"available": True, "seq": int(row["int_value"]), "degraded": False, "reason": None}
    except Exception as exc:
        _safe_log_post_commit(
            "warning",
            "persisted_write_seq_read_failed",
            {"error": str(exc)},
        )
        return {"available": False, "seq": None, "degraded": True, "reason": "read_failed"}


def get_persisted_db_write_seq_state() -> dict[str, Any]:
    """Returns explicit persisted write-sequence availability/degradation metadata."""
    return _read_persisted_db_write_seq_detail()


def get_persisted_db_write_seq() -> tuple[int | None, bool]:
    """Reads the cross-process database-backed write sequence (`persistence_meta`).
    Returns `(seq, read_ok)`. Missing `persistence_meta` or read errors return `(None, False)`
    so mixed-version workers/pruners fail safe and defer deletion."""
    detail = _read_persisted_db_write_seq_detail()
    return (detail["seq"], bool(detail["available"]))


def get_investigation_db_version(investigation_id: str) -> int | None:
    """Returns authoritative persisted version for `investigation_id`, or `None` if absent."""
    settings = get_settings()
    if not settings.database_enabled:
        return None
    if not _using_postgres() and settings.database_path == ":memory:":
        return None
    with _sqlite_connect_options(
        busy_timeout_s=min(1.0, settings.database_read_busy_timeout_seconds),
        read_only=True,
    ), _connect() as conn:
        using_pg = _using_postgres()
        try:
            if using_pg:
                conn.execute("SAVEPOINT _sp_pg_read_ver;")
            row = conn.execute(
                """SELECT i.id, COALESCE(v.version, 0) AS version
                   FROM investigations i
                   LEFT JOIN investigation_versions v ON v.investigation_id = i.id
                   WHERE i.id = ?""",
                (investigation_id,),
            ).fetchone()
            if using_pg:
                conn.execute("RELEASE SAVEPOINT _sp_pg_read_ver;")
        except Exception:
            if using_pg:
                conn.execute("ROLLBACK TO SAVEPOINT _sp_pg_read_ver;")
                conn.execute("RELEASE SAVEPOINT _sp_pg_read_ver;")
            row = conn.execute(
                "SELECT id, 0 AS version FROM investigations WHERE id = ?",
                (investigation_id,),
            ).fetchone()
        if row is None:
            return None
        return int(row["version"] if row["version"] is not None else 0)


def _fetch_investigation_version_in_tx(conn, inv_id: str) -> int | None:
    row = conn.execute(
        "SELECT version FROM investigation_versions WHERE investigation_id = ?",
        (inv_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        return int(row["version"])
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def _finalize_operation_and_job_in_tx(
    conn,
    *,
    inv_id: str,
    op_id: str,
    now_iso: str,
    deadline_or_cancel: bool = False,
) -> None:
    conn.execute(
        """INSERT INTO investigation_operations (operation_id, investigation_id, created_at)
           VALUES (?, ?, ?)
           ON CONFLICT(operation_id) DO UPDATE SET investigation_id = excluded.investigation_id""",
        (op_id, inv_id, now_iso),
    )
    op_row = conn.execute(
        "SELECT status, deadline_exceeded, cancel_requested FROM operations WHERE id = ?",
        (op_id,),
    ).fetchone()
    row_flag = bool(
        op_row is not None
        and (bool(op_row["deadline_exceeded"]) or bool(op_row["cancel_requested"]))
    )
    final_status = "completed_after_deadline" if (deadline_or_cancel or row_flag) else "completed"
    conn.execute(
        """UPDATE operations
           SET result_investigation_id = ?,
               error = NULL,
               worker_active = 0,
               lease_expires_at = NULL,
               updated_at = ?,
               finished_at = COALESCE(finished_at, ?),
               status = CASE
                   WHEN status IN ('queued', 'running', 'cancellation_requested', 'committing', 'interrupted')
                   THEN ?
                   ELSE status
               END,
               progress_stage = CASE
                   WHEN status IN ('queued', 'running', 'cancellation_requested', 'committing', 'interrupted')
                   THEN ?
                   ELSE progress_stage
               END
           WHERE id = ?""",
        (inv_id, now_iso, now_iso, final_status, final_status, op_id),
    )
    conn.execute(
        """UPDATE jobs
           SET result_investigation_id = ?,
               error = NULL,
               updated_at = ?,
               finished_at = COALESCE(finished_at, ?),
               status = CASE
                   WHEN status IN ('queued', 'running', 'cancellation_requested', 'committing', 'interrupted')
                   THEN ?
                   ELSE status
               END,
               progress_stage = CASE
                   WHEN status IN ('queued', 'running', 'cancellation_requested', 'committing', 'interrupted')
                   THEN ?
                   ELSE progress_stage
               END
           WHERE id = ?""",
        (inv_id, now_iso, now_iso, final_status, final_status, op_id),
    )


def save_investigation(
    inv,
    *,
    expected_version: int | None = None,
    insert_only: bool = False,
    operation_id: str | None = None,
) -> bool:
    """Persists an Investigation (the orchestrator's dataclass, or anything
    with a compatible `.to_dict()`) so it survives a backend restart.

    When `expected_version` (or `_EXPECTED_SAVE_VERSION` contextvar) is supplied,
    performs an atomic compare-and-swap against `investigation_versions`: if the
    stored version disagrees, affects zero rows and returns `False` with a
    `CONFLICT` status in `get_last_save_result()`.

    Returns True once database COMMIT succeeds, False on pre-commit failure
    (logged, never raised). Post-COMMIT cleanup errors are non-throwing and
    never make a committed save return False."""
    settings = get_settings()
    inv_id = getattr(inv, "id", None)
    if not settings.database_enabled:
        _LAST_SAVE_RESULT.set(
            {
                "investigation_id": inv_id,
                "committed": False,
                "persisted": False,
                "status": "DISABLED",
                "reason": "database_disabled",
                "cleanup_incomplete": False,
                "cleanup_warnings": [],
                "write_seq_degraded": False,
            }
        )
        return False
    eff_insert_only = bool(insert_only or _INSERT_ONLY_SAVE.get())
    eff_expected_ver = expected_version if expected_version is not None else _EXPECTED_SAVE_VERSION.get()
    op_ctx = _ACTIVE_OP_SAVE_CTX.get()
    effective_op_id = operation_id or getattr(inv, "_operation_id", None) or (
        op_ctx.get("operation_id") if op_ctx else None
    )
    if eff_insert_only and eff_expected_ver is None:
        eff_expected_ver = 0
    decoupled_pinned: set[str] = set()
    decoupled_changed = False
    lease_id: str | None = None
    committed = False
    new_version: int | None = None
    persisted_write_seq: int | None = None
    cleanup_warnings: list[str] = []
    write_seq_degraded = False
    warnings_tok = _ACTIVE_CLEANUP_WARNINGS.set(cleanup_warnings)
    data: dict[str, Any] | None = None
    try:
        data = inv.to_dict()
        if isinstance(data, dict):
            if data.get("id") is not None:
                inv_id = data.get("id")
            data["persisted"] = True
        sat_obj = data.get("satellite") if isinstance(data, dict) else None
        had_existing_refs = isinstance(sat_obj, dict) and sat_obj.get("imagery_artifacts") is not None
        if settings.should_decouple_artifacts:
            try:
                from app.persistence.artifacts import decouple_investigation_imagery
                lease_shas: set[str] = set()
                data, decoupled_changed = decouple_investigation_imagery(
                    data,
                    inv_id,
                    prune=False,
                    out_pinned_shas=lease_shas,
                    hold_lease=True,
                    verify_existing=True,
                )
                decoupled_pinned.update(lease_shas)
                if isinstance(data, dict):
                    lease_id = data.pop("_cp013_lease_id", None)
            except Exception as exc:
                if had_existing_refs:
                    _safe_log_post_commit(
                        "error",
                        "investigation_existing_artifact_verification_failed",
                        {"investigation_id": inv_id, "error": str(exc)},
                    )
                    _LAST_SAVE_RESULT.set(
                        {
                            "investigation_id": inv_id,
                            "committed": False,
                            "persisted": False,
                            "status": "INTEGRITY_ERROR",
                            "reason": "artifact_verification_failed",
                            "error": str(exc),
                            "cleanup_incomplete": False,
                            "cleanup_warnings": [],
                            "write_seq_degraded": False,
                        }
                    )
                    return False
                _safe_log_post_commit(
                    "warning",
                    "investigation_artifact_decouple_failed",
                    {"investigation_id": inv_id, "error": str(exc)},
                )
        payload = json.dumps(data, default=str)
        candidate_count = len(data.get("candidates") or [])
        detector_provenance = (data.get("satellite") or {}).get("detector_provenance")
        attribution_status = resolve_attribution_status(data)
        owner = getattr(inv, "owner", None)
        with _connect() as conn:
            if eff_expected_ver is not None:
                if (
                    not _using_postgres()
                    and isinstance(conn, sqlite3.Connection)
                    and _db_path() != ":memory:"
                    and not conn.in_transaction
                ):
                    conn.execute("BEGIN IMMEDIATE;")
                if eff_expected_ver < 0:
                    actual_v = _fetch_investigation_version_in_tx(conn, inv_id)
                    raise _CASConflictError(eff_expected_ver, actual_v)
                inv_exists = conn.execute(
                    "SELECT 1 FROM investigations WHERE id = ?",
                    (inv_id,),
                ).fetchone() is not None
                if eff_expected_ver == 0:
                    if eff_insert_only or not inv_exists:
                        inv_cur = conn.execute(
                            """INSERT INTO investigations
                               (id, created_at, mode, owner, detector_provenance, processing_time_ms,
                                candidate_count, data_json, attribution_status)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                               ON CONFLICT(id) DO NOTHING""",
                            (
                                data["id"], data["created_at"], data["mode"], owner,
                                detector_provenance, data.get("processing_time_ms"),
                                candidate_count, payload, attribution_status,
                            ),
                        )
                        if inv_cur.rowcount == 0:
                            actual_v = _fetch_investigation_version_in_tx(conn, inv_id)
                            raise _CASConflictError(
                                0,
                                actual_v if actual_v is not None else 0,
                                reason="id_collision" if eff_insert_only else "concurrent_modification",
                            )
                        ver_cur = conn.execute(
                            """INSERT INTO investigation_versions (investigation_id, version)
                               VALUES (?, 1)
                               ON CONFLICT(investigation_id) DO NOTHING""",
                            (inv_id,),
                        )
                        if ver_cur.rowcount == 0:
                            actual_v = _fetch_investigation_version_in_tx(conn, inv_id)
                            raise _CASConflictError(
                                0,
                                actual_v,
                                reason="id_collision" if eff_insert_only else "concurrent_modification",
                            )
                        new_version = 1
                    else:
                        conn.execute(
                            """INSERT INTO investigation_versions (investigation_id, version)
                               VALUES (?, 0)
                               ON CONFLICT(investigation_id) DO NOTHING""",
                            (inv_id,),
                        )
                        ver_cur = conn.execute(
                            """UPDATE investigation_versions
                               SET version = 1
                               WHERE investigation_id = ? AND version = 0""",
                            (inv_id,),
                        )
                        if ver_cur.rowcount == 0:
                            actual_v = _fetch_investigation_version_in_tx(conn, inv_id)
                            raise _CASConflictError(0, actual_v)
                        conn.execute(
                            """UPDATE investigations
                               SET data_json = ?, owner = ?, detector_provenance = ?,
                                   processing_time_ms = ?, candidate_count = ?, attribution_status = ?
                               WHERE id = ?""",
                            (
                                payload, owner, detector_provenance,
                                data.get("processing_time_ms"), candidate_count, attribution_status,
                                inv_id,
                            ),
                        )
                        new_version = 1
                else:
                    if not inv_exists:
                        raise _CASNotFoundError(inv_id)
                    ver_cur = conn.execute(
                        """UPDATE investigation_versions
                           SET version = version + 1
                           WHERE investigation_id = ? AND version = ?""",
                        (inv_id, eff_expected_ver),
                    )
                    if ver_cur.rowcount == 0:
                        actual_v = _fetch_investigation_version_in_tx(conn, inv_id)
                        raise _CASConflictError(eff_expected_ver, actual_v)
                    conn.execute(
                        """UPDATE investigations
                           SET data_json = ?, owner = ?, detector_provenance = ?,
                               processing_time_ms = ?, candidate_count = ?, attribution_status = ?
                           WHERE id = ?""",
                        (
                            payload, owner, detector_provenance,
                            data.get("processing_time_ms"), candidate_count, attribution_status,
                            inv_id,
                        ),
                    )
                    new_version = eff_expected_ver + 1
            else:
                conn.execute(
                    """INSERT INTO investigations
                       (id, created_at, mode, owner, detector_provenance, processing_time_ms,
                        candidate_count, data_json, attribution_status)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET
                         data_json=excluded.data_json, owner=excluded.owner,
                         detector_provenance=excluded.detector_provenance,
                         processing_time_ms=excluded.processing_time_ms,
                         candidate_count=excluded.candidate_count,
                         attribution_status=excluded.attribution_status""",
                    (
                        data["id"], data["created_at"], data["mode"], owner,
                        detector_provenance, data.get("processing_time_ms"),
                        candidate_count, payload, attribution_status,
                    ),
                )
                conn.execute(
                    """INSERT INTO investigation_versions (investigation_id, version)
                       VALUES (?, 1)
                       ON CONFLICT(investigation_id) DO UPDATE SET version = investigation_versions.version + 1""",
                    (inv_id,),
                )
                v_after = _fetch_investigation_version_in_tx(conn, inv_id)
                new_version = v_after if v_after is not None else 1
            persisted_write_seq = _increment_persisted_write_seq_tx(conn)
            if callable(_BEFORE_OP_FINALIZE_HOOK):
                _BEFORE_OP_FINALIZE_HOOK(conn, inv_id, effective_op_id)
            if effective_op_id:
                deadline_or_cancel = bool(
                    (op_ctx and op_ctx.get("is_deadline_exceeded") and op_ctx["is_deadline_exceeded"]())
                    or (op_ctx and op_ctx.get("is_cancel_requested") and op_ctx["is_cancel_requested"]())
                )
                _finalize_operation_and_job_in_tx(
                    conn,
                    inv_id=inv_id,
                    op_id=effective_op_id,
                    now_iso=datetime.now(timezone.utc).isoformat(),
                    deadline_or_cancel=deadline_or_cancel,
                )
        committed = True
        if callable(_AFTER_COMMIT_BEFORE_RETURN_HOOK):
            _AFTER_COMMIT_BEFORE_RETURN_HOOK(inv_id, effective_op_id)
        try:
            if new_version is not None and hasattr(inv, "_version"):
                inv._version = new_version
        except Exception as exc:
            _log.warning("the saved version was not copied to the open investigation (%s)", type(exc).__name__)
    except _CASConflictError as cas_exc:
        if lease_id is not None:
            held_id = lease_id
            lease_id = None
            try:
                from app.persistence.artifacts import release_artifact_lease
                release_artifact_lease(held_id)
            except Exception:
                try:
                    from app.persistence.artifacts import _release_owner_liveness_lock_handle_only
                    _release_owner_liveness_lock_handle_only(held_id)
                except Exception as clean_exc:
                    _log.warning("lease_lock_release_failed", extra={"lease_id": held_id, "error": str(clean_exc)})
        _LAST_SAVE_RESULT.set(
            {
                "investigation_id": inv_id,
                "committed": False,
                "persisted": False,
                "status": "CONFLICT",
                "reason": cas_exc.reason,
                "expected_version": cas_exc.expected,
                "actual_version": cas_exc.actual,
                "error": str(cas_exc),
                "cleanup_incomplete": False,
                "cleanup_warnings": list(cleanup_warnings),
                "write_seq_degraded": False,
            }
        )
        _safe_log_post_commit(
            "info",
            "investigation_cas_conflict",
            {
                "investigation_id": inv_id,
                "expected_version": cas_exc.expected,
                "actual_version": cas_exc.actual,
            },
        )
        try:
            _ACTIVE_CLEANUP_WARNINGS.reset(warnings_tok)
        except Exception as exc:
            _log.debug("the cleanup warning list was not reset (%s)", type(exc).__name__)
        return False
    except _CASNotFoundError as nf_exc:
        if lease_id is not None:
            held_id = lease_id
            lease_id = None
            try:
                from app.persistence.artifacts import release_artifact_lease
                release_artifact_lease(held_id)
            except Exception:
                try:
                    from app.persistence.artifacts import _release_owner_liveness_lock_handle_only
                    _release_owner_liveness_lock_handle_only(held_id)
                except Exception as clean_exc:
                    _log.warning("lease_lock_release_failed", extra={"lease_id": held_id, "error": str(clean_exc)})
        _LAST_SAVE_RESULT.set(
            {
                "investigation_id": inv_id,
                "committed": False,
                "persisted": False,
                "status": "NOT_FOUND",
                "reason": "investigation_not_found",
                "error": str(nf_exc),
                "cleanup_incomplete": False,
                "cleanup_warnings": list(cleanup_warnings),
                "write_seq_degraded": False,
            }
        )
        try:
            _ACTIVE_CLEANUP_WARNINGS.reset(warnings_tok)
        except Exception as exc:
            _log.debug("the cleanup warning list was not reset (%s)", type(exc).__name__)
        return False
    except Exception as e:  # pragma: no cover - defensive, see docstring
        if lease_id is not None:
            held_id = lease_id
            lease_id = None
            try:
                from app.persistence.artifacts import release_artifact_lease
                release_artifact_lease(held_id)
            except Exception:
                try:
                    from app.persistence.artifacts import _release_owner_liveness_lock_handle_only
                    _release_owner_liveness_lock_handle_only(held_id)
                except Exception as clean_exc:
                    _log.warning("lease_lock_release_failed", extra={"lease_id": held_id, "error": str(clean_exc)})
        db_target_path = None if _using_postgres() else _db_path()
        category, _safe_msg = _classify_summary_error(e, "write", db_target_path)
        if category in ("database_unavailable", "database_missing", "database_readonly"):
            fail_status = "UNAVAILABLE"
        elif category in ("database_corrupt", "database_unrelated", "database_schema_incomplete", "malformed_legacy_json"):
            fail_status = "INTEGRITY_ERROR"
        else:
            fail_status = "WRITE_FAILED"
        _LAST_SAVE_RESULT.set(
            {
                "investigation_id": inv_id,
                "committed": False,
                "persisted": False,
                "status": fail_status,
                "reason": category,
                "error": str(e),
                "cleanup_incomplete": False,
                "cleanup_warnings": list(cleanup_warnings),
                "write_seq_degraded": False,
            }
        )
        _safe_log_post_commit(
            "error",
            "investigation_persist_failed",
            {"investigation_id": inv_id, "error": str(e)},
        )
        try:
            _ACTIVE_CLEANUP_WARNINGS.reset(warnings_tok)
        except Exception as exc:
            _log.debug("the cleanup warning list was not reset (%s)", type(exc).__name__)
        return False
    finally:
        if not committed and lease_id is not None:
            _release_or_force_cleanup_lease(lease_id)
            lease_id = None
        if not committed:
            try:
                _ACTIVE_CLEANUP_WARNINGS.reset(warnings_tok)
            except Exception as exc:
                _log.debug("the cleanup warning list was not reset (%s)", type(exc).__name__)

    # Post-COMMIT cleanup phase: database row HAS committed. Never raise or return False from here on.
    try:
        try:
            if new_version is not None and hasattr(inv, "_version"):
                inv._version = new_version
        except Exception as exc:
            _log.warning("the saved version was not copied to the open investigation (%s)", type(exc).__name__)

        try:
            _bump_db_write_seq()
        except Exception as seq_exc:
            write_seq_degraded = True
            try:
                _record_write_seq_degradation(seq_exc)
            except Exception as exc:
                _log.warning("a write-order problem was not recorded (%s)", type(exc).__name__)
            _safe_append_warning(
                cleanup_warnings,
                f"Post-commit write-sequence update failed (commit succeeded): {seq_exc}",
            )
            _safe_log_post_commit(
                "warning",
                "post_save_write_seq_bump_failed",
                {"investigation_id": inv_id, "committed": True, "error": str(seq_exc)},
                cleanup_warnings,
            )

        try:
            from app.persistence.artifacts import invalidate_artifact_health_cache
            invalidate_artifact_health_cache()
        except Exception as cache_exc:
            try:
                _record_cleanup_metric("cache_invalidation_failures")
            except Exception as exc:
                _log.warning("a cache problem was not counted (%s)", type(exc).__name__)
            _safe_append_warning(
                cleanup_warnings,
                f"Post-commit health cache invalidation failed (commit succeeded): {cache_exc}",
            )
            _safe_log_post_commit(
                "warning",
                "post_save_cache_invalidation_failed",
                {"investigation_id": inv_id, "committed": True, "error": str(cache_exc)},
                cleanup_warnings,
            )

        if lease_id is not None:
            held_id = lease_id
            lease_id = None
            rel_exc = _release_or_force_cleanup_lease(held_id)
            if rel_exc is not None:
                try:
                    _record_cleanup_metric("post_commit_lease_release_failures")
                except Exception as exc:
                    _log.warning("a lease problem was not counted (%s)", type(exc).__name__)
                _safe_append_warning(
                    cleanup_warnings,
                    f"Post-commit lease release failed (commit succeeded): {rel_exc}",
                )
                _safe_log_post_commit(
                    "warning",
                    "post_save_lease_release_failed",
                    {"investigation_id": inv_id, "lease_id": held_id, "committed": True, "error": str(rel_exc)},
                    cleanup_warnings,
                )

        if decoupled_changed:
            try:
                from app.persistence.artifacts import prune_artifacts
                prune_artifacts(pinned_sha256s=decoupled_pinned, deep_verify=False, coalesce=True)
            except Exception as prune_exc:  # pragma: no cover - defensive cleanup
                try:
                    _record_cleanup_metric("post_commit_prune_failures")
                except Exception as exc:
                    _log.warning("a pruning problem was not counted (%s)", type(exc).__name__)
                _safe_append_warning(
                    cleanup_warnings,
                    f"Post-commit artifact prune failed (commit succeeded): {prune_exc}",
                )
                _safe_log_post_commit(
                    "warning",
                    "post_save_artifact_prune_failed",
                    {"investigation_id": inv_id, "committed": True, "error": str(prune_exc)},
                    cleanup_warnings,
                )
    finally:
        if lease_id is not None:
            _release_or_force_cleanup_lease(lease_id)
            lease_id = None
        try:
            _ACTIVE_CLEANUP_WARNINGS.reset(warnings_tok)
        except Exception as exc:
            _log.debug("the cleanup warning list was not reset (%s)", type(exc).__name__)
        try:
            _LAST_SAVE_RESULT.set(
                {
                    "investigation_id": inv_id,
                    "committed": committed,
                    "persisted": committed,
                    "status": "PERSISTED",
                    "reason": None,
                    "new_version": new_version,
                    "persisted_write_seq": persisted_write_seq,
                    "cleanup_incomplete": bool(cleanup_warnings),
                    "cleanup_warnings": list(cleanup_warnings),
                    "write_seq_degraded": write_seq_degraded,
                }
            )
        except Exception as exc:
            _log.warning("the save details were not returned (%s)", type(exc).__name__)
    return True


def load_investigation(investigation_id: str) -> dict | None:
    """Returns the raw stored dict (the same shape `Investigation.to_dict()`
    produces, plus `_owner` and `_version`) for `investigation_id`, or None if
    not found / DB disabled / DB unavailable."""
    if not get_settings().database_enabled:
        return None
    try:
        with _sqlite_connect_options(read_only=True), _connect() as conn:
            using_pg = _using_postgres()
            try:
                if using_pg:
                    conn.execute("SAVEPOINT _sp_pg_load_ver;")
                row = conn.execute(
                    """SELECT i.data_json, i.owner, COALESCE(v.version, 0) AS version
                       FROM investigations i
                       LEFT JOIN investigation_versions v ON v.investigation_id = i.id
                       WHERE i.id = ?""",
                    (investigation_id,),
                ).fetchone()
                if using_pg:
                    conn.execute("RELEASE SAVEPOINT _sp_pg_load_ver;")
            except Exception:
                if using_pg:
                    conn.execute("ROLLBACK TO SAVEPOINT _sp_pg_load_ver;")
                    conn.execute("RELEASE SAVEPOINT _sp_pg_load_ver;")
                row = conn.execute(
                    "SELECT data_json, owner, 0 AS version FROM investigations WHERE id = ?",
                    (investigation_id,),
                ).fetchone()
            if row is None:
                return None
            data = json.loads(row["data_json"])
            data["_owner"] = row["owner"]
            data["_version"] = int(row["version"] if row["version"] is not None else 0)
            return data
    except Exception as e:  # pragma: no cover - defensive
        _log.error("investigation_load_failed", extra={"investigation_id": investigation_id, "error": str(e)})
        return None


def list_investigations(owner: str | None = None, limit: int = 100, strict: bool = False) -> list[dict]:
    """Lightweight listing (no full JSON payload) - id/created_at/mode/owner/
    detector/candidate count only."""
    if not get_settings().database_enabled:
        return []
    try:
        with _sqlite_connect_options(read_only=True), _connect() as conn:
            if owner is not None:
                rows = conn.execute(
                    """SELECT id, created_at, mode, owner, detector_provenance, candidate_count
                       FROM investigations WHERE owner = ? ORDER BY created_at DESC LIMIT ?""",
                    (owner, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT id, created_at, mode, owner, detector_provenance, candidate_count
                       FROM investigations ORDER BY created_at DESC LIMIT ?""",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:  # pragma: no cover - defensive
        _log.warning("investigation_list_failed", extra={"error": str(e)})
        if strict:
            raise
        return []


def collect_persisted_artifact_refs() -> tuple[set[str], int]:
    """Streams `investigations.data_json` from the active database (SQLite or
    PostgreSQL) and collects all referenced SAR artifact SHA-256 digests.

    Raises PersistenceError if the database cannot be queried authoritatively so
    caller garbage collection fails closed and deletes nothing."""
    import re as _re
    sha_re = _re.compile(r"^[0-9a-f]{64}$")
    refs: set[str] = set()
    row_count = 0
    try:
        with _sqlite_connect_options(
            busy_timeout_s=get_settings().database_read_busy_timeout_seconds,
            read_only=True,
        ), _connect() as conn:
            cur = conn.execute("SELECT id, data_json FROM investigations")
            while True:
                batch = cur.fetchmany(100) if hasattr(cur, "fetchmany") else cur.fetchall()
                if not batch:
                    break
                for row in batch:
                    row_count += 1
                    row_id = row["id"] if isinstance(row, dict) or hasattr(row, "__getitem__") else None
                    raw_json = row["data_json"]
                    if not isinstance(raw_json, str):
                        _log.error(
                            "malformed_investigation_reference_row",
                            extra={"investigation_id": row_id, "reason": "non_string_data_json"},
                        )
                        raise PersistenceError(
                            _INTEGRITY_SAFE_MESSAGES["malformed_legacy_json"],
                            category="malformed_legacy_json",
                            offending_id=row_id,
                        )
                    try:
                        doc = json.loads(raw_json)
                    except Exception as json_exc:
                        _log.error(
                            "malformed_investigation_reference_row",
                            extra={"investigation_id": row_id, "reason": "invalid_json"},
                        )
                        raise PersistenceError(
                            _INTEGRITY_SAFE_MESSAGES["malformed_legacy_json"],
                            category="malformed_legacy_json",
                            offending_id=row_id,
                        ) from json_exc
                    if not isinstance(doc, dict):
                        _log.error(
                            "malformed_investigation_reference_row",
                            extra={"investigation_id": row_id, "reason": "non_object_json"},
                        )
                        raise PersistenceError(
                            _INTEGRITY_SAFE_MESSAGES["malformed_legacy_json"],
                            category="malformed_legacy_json",
                            offending_id=row_id,
                        )
                    sat = doc.get("satellite")
                    if sat is None:
                        continue
                    if not isinstance(sat, dict):
                        _log.error(
                            "malformed_investigation_reference_row",
                            extra={"investigation_id": row_id, "reason": "invalid_satellite_object"},
                        )
                        raise PersistenceError(
                            _INTEGRITY_SAFE_MESSAGES["malformed_legacy_json"],
                            category="malformed_legacy_json",
                            offending_id=row_id,
                        )
                    artifacts_map = sat.get("imagery_artifacts")
                    if artifacts_map is None:
                        continue
                    if not isinstance(artifacts_map, dict):
                        _log.error(
                            "malformed_investigation_reference_row",
                            extra={"investigation_id": row_id, "reason": "invalid_imagery_artifacts_map"},
                        )
                        raise PersistenceError(
                            _INTEGRITY_SAFE_MESSAGES["malformed_legacy_json"],
                            category="malformed_legacy_json",
                            offending_id=row_id,
                        )
                    for kind, entry in artifacts_map.items():
                        if not isinstance(entry, dict):
                            _log.error(
                                "malformed_investigation_reference_row",
                                extra={"investigation_id": row_id, "kind": kind, "reason": "invalid_artifact_entry"},
                            )
                            raise PersistenceError(
                                _INTEGRITY_SAFE_MESSAGES["malformed_legacy_json"],
                                category="malformed_legacy_json",
                                offending_id=row_id,
                            )
                        sha = entry.get("sha256")
                        if not isinstance(sha, str) or not sha_re.fullmatch(sha):
                            _log.error(
                                "malformed_investigation_reference_row",
                                extra={"investigation_id": row_id, "kind": kind, "reason": "invalid_artifact_sha256"},
                            )
                            raise PersistenceError(
                                _INTEGRITY_SAFE_MESSAGES["malformed_legacy_json"],
                                category="malformed_legacy_json",
                                offending_id=row_id,
                            )
                        refs.add(sha)
                if not hasattr(cur, "fetchmany"):
                    break
    except PersistenceError:
        raise
    except Exception as exc:
        db_target = None if _using_postgres() else _db_path()
        category, safe_msg = _classify_summary_error(exc, "query", db_target)
        raise PersistenceError(safe_msg, category=category) from exc
    return refs, row_count


def find_malformed_investigation_rows(limit: int = 50) -> list[dict[str, str]]:
    """Lists investigation IDs whose persisted `data_json` or artifact metadata is malformed."""
    import re as _re
    sha_re = _re.compile(r"^[0-9a-f]{64}$")
    bad: list[dict[str, str]] = []
    if not get_settings().database_enabled:
        return bad
    with _sqlite_connect_options(
        busy_timeout_s=get_settings().database_read_busy_timeout_seconds,
        read_only=True,
    ), _connect() as conn:
        cur = conn.execute("SELECT id, data_json FROM investigations")
        while len(bad) < limit:
            batch = cur.fetchmany(100) if hasattr(cur, "fetchmany") else cur.fetchall()
            if not batch:
                break
            for row in batch:
                row_id = str(row["id"])
                raw_json = row["data_json"]
                if not isinstance(raw_json, str):
                    bad.append({"id": row_id, "reason": "non_string_data_json"})
                    continue
                try:
                    doc = json.loads(raw_json)
                except Exception:
                    bad.append({"id": row_id, "reason": "invalid_json"})
                    continue
                if not isinstance(doc, dict):
                    bad.append({"id": row_id, "reason": "non_object_json"})
                    continue
                sat = doc.get("satellite")
                if sat is not None and not isinstance(sat, dict):
                    bad.append({"id": row_id, "reason": "invalid_satellite_object"})
                    continue
                amap = sat.get("imagery_artifacts") if isinstance(sat, dict) else None
                if amap is not None and not isinstance(amap, dict):
                    bad.append({"id": row_id, "reason": "invalid_imagery_artifacts_map"})
                    continue
                if isinstance(amap, dict):
                    for entry in amap.values():
                        if not isinstance(entry, dict) or not isinstance(entry.get("sha256"), str) or not sha_re.fullmatch(entry["sha256"]):
                            bad.append({"id": row_id, "reason": "invalid_artifact_entry_or_sha256"})
                            break
            if not hasattr(cur, "fetchmany"):
                break
    return bad[:limit]


def count_investigations(owner: str | None = None) -> int:
    if not get_settings().database_enabled:
        return 0
    try:
        with _sqlite_connect_options(read_only=True), _connect() as conn:
            if owner is not None:
                row = conn.execute("SELECT COUNT(*) AS n FROM investigations WHERE owner = ?", (owner,)).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS n FROM investigations").fetchone()
            return int(row["n"])
    except Exception as exc:  # pragma: no cover - defensive
        _log.warning("investigation_count_failed", extra={"error": type(exc).__name__})
        return 0


def resolve_attribution_status(inv_dict: dict) -> str | None:
    """The investigation's attribution gating status, with the same precedence
    everywhere: attribution_gating.status, then satellite.attribution_status."""
    sat = inv_dict.get("satellite") or {}
    return (sat.get("attribution_gating") or {}).get("status") or sat.get("attribution_status") or None


def _json_text_expr(*path: str) -> str:
    """SQL expression extracting a text value from data_json. `path` is
    always a constant from this module, never user input."""
    if _using_postgres():
        return "(data_json::jsonb #>> '{" + ",".join(path) + "}')"
    return "json_extract(data_json, '$." + ".".join(path) + "')"


def _legacy_status_expr() -> str:
    # For rows written before the attribution_status column existed (NULL):
    # same precedence as resolve_attribution_status, parsed from data_json.
    return (
        f"COALESCE(NULLIF({_json_text_expr('satellite', 'attribution_gating', 'status')}, ''), "
        f"NULLIF({_json_text_expr('satellite', 'attribution_status')}, ''), "
        "'NOT_RUN')"
    )


def _status_expr() -> str:
    # The stored column wins; COALESCE short-circuits, so the JSON fallback
    # is only evaluated for legacy rows.
    return f"COALESCE(NULLIF(attribution_status, ''), {_legacy_status_expr()})"


def summarize_investigations(
    owner: str | None = None,
    recent_limit: int = 10,
    *,
    raise_on_error: bool = False,
) -> dict | None:
    """One consistent snapshot for the command center: per-status counts (the
    total is their sum, so the two can never disagree), the same counts split
    by mode and detector (`groups`) and the most recent
    investigations. Scoped to `owner` when given.

    Returns None when the database is intentionally disabled (and on failure
    when `raise_on_error=False`). When `raise_on_error=True`, connection,
    query, and malformed-legacy-JSON failures raise a sanitized
    `PersistenceError` carrying a semantic `category`."""
    if not get_settings().database_enabled:
        return None
    where = " WHERE owner = ?" if owner is not None else ""
    and_owner = " AND owner = ?" if owner is not None else ""
    params: tuple = (owner,) if owner is not None else ()
    status = _status_expr()
    legacy = _legacy_status_expr()
    phase = "connect"
    try:
        with _sqlite_connect_options(
            busy_timeout_s=get_settings().database_read_busy_timeout_seconds,
            read_only=True,
            probe_write=raise_on_error,
        ), _connect() as conn:
            phase = "query"
            groups: list = []
            # Rows with the stored column: the status comes from the
            # (owner, attribution_status) index, because reading it from the row
            # means reading the (large) row body. SQLite needs telling so.
            # SQL bucketing must match _status_expr: '' counts as missing.
            for r in conn.execute(
                f"""SELECT attribution_status AS status, mode, detector_provenance, COUNT(*) AS n
                    FROM investigations{'' if _using_postgres() else ' INDEXED BY idx_investigations_owner_status'}
                    WHERE attribution_status IS NOT NULL AND attribution_status <> ''{and_owner}
                    GROUP BY attribution_status, mode, detector_provenance""",
                params,
            ).fetchall():
                groups.append((r["status"], r["mode"], r["detector_provenance"], int(r["n"])))
            # Legacy rows only: parse data_json.
            for r in conn.execute(
                f"""SELECT {legacy} AS status, mode, detector_provenance, COUNT(*) AS n FROM investigations
                    WHERE (attribution_status IS NULL OR attribution_status = ''){and_owner}
                    GROUP BY {legacy}, mode, detector_provenance""",
                params,
            ).fetchall():
                groups.append((r["status"], r["mode"], r["detector_provenance"], int(r["n"])))
            recent_rows = conn.execute(
                f"""SELECT id, created_at, mode, detector_provenance, candidate_count,
                           {status} AS attribution_status,
                           {_json_text_expr('satellite', 'geometry', 'area_km2')} AS area_km2,
                           {_json_text_expr('satellite', 'geometry', 'slick_quartile')} AS slick_quartile,
                           {"(data_json::jsonb #>> '{decisions,0}')" if _using_postgres() else "json_extract(data_json, '$.decisions[0]')"} AS latest_decision
                    FROM investigations{where} ORDER BY created_at DESC LIMIT ?""",
                params + (recent_limit,),
            ).fetchall()
            read_only = False
            if raise_on_error and not _using_postgres() and isinstance(conn, sqlite3.Connection):
                db_path = _db_path()
                if db_path != ":memory:":
                    _verify_sqlite_indexes(conn)
                    cap = _check_sqlite_write_capability(
                        conn, legacy_probe=False, non_blocking=True, path=db_path
                    )
                    if cap == "readonly":
                        if get_settings().database_mandatory:
                            raise PersistenceError(
                                _INTEGRITY_SAFE_MESSAGES["database_readonly"],
                                category="database_readonly",
                            )
                        read_only = True
        recent = []
        for r in recent_rows:
            area = r["area_km2"]
            try:
                area = float(area) if area is not None else 0
            except (TypeError, ValueError):
                area = 0
            recent.append({
                "id": r["id"],
                "created_at": r["created_at"],
                "mode": r["mode"],
                "detector_provenance": r["detector_provenance"] or "CLASSICAL_DARK_SPOT",
                "area_km2": area,
                "attribution_status": r["attribution_status"],
                "candidate_count": int(r["candidate_count"] or 0),
                "slick_quartile": r["slick_quartile"],
                "latest_decision": json.loads(r["latest_decision"]) if r["latest_decision"] else None,
            })
        by_status: dict = {}
        for status_name, _, _, n in groups:
            by_status[status_name] = by_status.get(status_name, 0) + n
        out = {"total": sum(by_status.values()), "by_status": by_status, "groups": groups, "recent": recent}
        if read_only:
            out["read_only"] = True
        return out
    except PersistenceError:
        if raise_on_error:
            raise
        return None
    except Exception as e:  # pragma: no cover - defensive
        db_target_path = None if _using_postgres() else _db_path()
        # R-7: if a SQLite file was swapped after initial startup validation,
        # re-check identity/schema so swapped files report unrelated/incomplete accurately.
        if (
            phase == "query"
            and raise_on_error
            and db_target_path
            and db_target_path != ":memory:"
            and os.path.isfile(db_target_path)
            and any(m in str(e).lower() for m in ("no such table", "no such column"))
        ):
            try:
                if not _sqlite_header_matches(db_target_path):
                    raise PersistenceError(
                        _INTEGRITY_SAFE_MESSAGES["database_corrupt"],
                        category="database_corrupt",
                    ) from e
                uri = pathlib.Path(db_target_path).resolve().as_uri() + "?mode=ro"
                ro_conn = sqlite3.connect(uri, uri=True, timeout=0.2)
                try:
                    ro_conn.row_factory = sqlite3.Row
                    _validate_sqlite_table_rows = ro_conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%';"
                    ).fetchall()
                    tbls = {r["name"] for r in _validate_sqlite_table_rows}
                    if not tbls:
                        raise PersistenceError(
                            _INTEGRITY_SAFE_MESSAGES["database_schema_incomplete"],
                            category="database_schema_incomplete",
                        ) from e
                    if "investigations" not in tbls:
                        cat = "database_schema_incomplete" if ("users" in tbls or "jobs" in tbls) else "database_unrelated"
                        raise PersistenceError(_INTEGRITY_SAFE_MESSAGES[cat], category=cat) from e
                    _validate_sqlite_table_invariants(
                        ro_conn,
                        "investigations",
                        required_cols=_REQUIRED_INVESTIGATIONS_LEGACY_COLS,
                        known_cols=_KNOWN_INVESTIGATIONS_COLS,
                        required_notnull=_REQUIRED_INVESTIGATIONS_NOTNULL,
                        pk_col="id",
                        col_kinds=_INVESTIGATIONS_COL_KINDS,
                    )
                finally:
                    ro_conn.close()
            except PersistenceError as pe:
                _log.warning(
                    "investigation_summary_failed",
                    extra={"category": pe.category, "error": _redact_credentials(str(e))},
                )
                raise
            except Exception as exc:
                _log.warning("the saved summaries could not be read (%s)", type(exc).__name__)
        category, safe_msg = _classify_summary_error(e, phase, db_target_path)
        _log.warning(
            "investigation_summary_failed",
            extra={"category": category, "error": _redact_credentials(str(e))},
        )
        if raise_on_error:
            raise PersistenceError(safe_msg, category=category) from e
        return None


# =============================================================================
# CP-01.6L: Durable operation lifecycle + Idempotency-Key persistence
# =============================================================================
def _is_unique_violation(exc: Exception) -> bool:
    if isinstance(exc, sqlite3.IntegrityError):
        return True
    pgcode = getattr(exc, "pgcode", None)
    if pgcode == "23505":
        return True
    msg = str(exc).lower()
    return "unique constraint" in msg or "duplicate key value violates unique constraint" in msg


def _find_linked_investigation_id_tx(conn, op_id: str) -> str | None:
    try:
        row = conn.execute(
            "SELECT investigation_id FROM investigation_operations WHERE operation_id = ? LIMIT 1",
            (op_id,),
        ).fetchone()
        return str(row["investigation_id"]) if row is not None else None
    except Exception as exc:
        _log.warning("linked_investigation_lookup_failed", extra={"operation_id": op_id, "error": type(exc).__name__})
        return None


def upsert_operation(op: dict[str, Any]) -> None:
    if not get_settings().database_enabled:
        return
    try:
        with _connect() as conn:
            conn.execute(
                """INSERT INTO operations (
                    id, owner, operation_type, idempotency_scope, idempotency_key,
                    request_fingerprint, status, progress_stage, result_investigation_id,
                    error, worker_active, deadline_exceeded, cancel_requested,
                    committing_started_at, created_at, updated_at, finished_at, expires_at,
                    worker_instance_id, worker_pid, heartbeat_at, lease_expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status=CASE
                        WHEN operations.result_investigation_id IS NOT NULL
                             AND excluded.status NOT IN ('completed', 'completed_after_deadline')
                        THEN operations.status
                        ELSE excluded.status
                    END,
                    progress_stage=CASE
                        WHEN operations.result_investigation_id IS NOT NULL
                             AND excluded.status NOT IN ('completed', 'completed_after_deadline')
                        THEN operations.progress_stage
                        ELSE excluded.progress_stage
                    END,
                    result_investigation_id=COALESCE(excluded.result_investigation_id, operations.result_investigation_id),
                    error=CASE
                        WHEN operations.result_investigation_id IS NOT NULL
                             AND excluded.status NOT IN ('completed', 'completed_after_deadline')
                        THEN operations.error
                        ELSE excluded.error
                    END,
                    worker_active=CASE
                        WHEN operations.result_investigation_id IS NOT NULL
                             AND excluded.status NOT IN ('completed', 'completed_after_deadline')
                        THEN 0
                        ELSE excluded.worker_active
                    END,
                    deadline_exceeded=CASE WHEN excluded.deadline_exceeded = 1 THEN 1 ELSE operations.deadline_exceeded END,
                    cancel_requested=CASE WHEN excluded.cancel_requested = 1 THEN 1 ELSE operations.cancel_requested END,
                    committing_started_at=COALESCE(excluded.committing_started_at, operations.committing_started_at),
                    updated_at=excluded.updated_at,
                    finished_at=COALESCE(excluded.finished_at, operations.finished_at),
                    expires_at=COALESCE(excluded.expires_at, operations.expires_at),
                    worker_instance_id=COALESCE(excluded.worker_instance_id, operations.worker_instance_id),
                    worker_pid=COALESCE(excluded.worker_pid, operations.worker_pid),
                    heartbeat_at=COALESCE(excluded.heartbeat_at, operations.heartbeat_at),
                    lease_expires_at=excluded.lease_expires_at""",
                (
                    op["id"],
                    op.get("owner") or "anonymous",
                    op.get("operation_type") or "investigation",
                    op.get("idempotency_scope"),
                    op.get("idempotency_key"),
                    op.get("request_fingerprint"),
                    op.get("status") or "queued",
                    op.get("progress_stage"),
                    op.get("result_investigation_id"),
                    op.get("error"),
                    1 if op.get("worker_active") else 0,
                    1 if op.get("deadline_exceeded") else 0,
                    1 if op.get("cancel_requested") else 0,
                    op.get("committing_started_at"),
                    op["created_at"],
                    op["updated_at"],
                    op.get("finished_at"),
                    op.get("expires_at"),
                    op.get("worker_instance_id"),
                    op.get("worker_pid"),
                    op.get("heartbeat_at"),
                    op.get("lease_expires_at"),
                ),
            )
    except Exception as e:
        _log.warning("operation_upsert_failed", extra={"operation_id": op.get("id"), "error": _redact_credentials(str(e))})


def heartbeat_operation(
    op_id: str,
    *,
    worker_instance_id: str,
    heartbeat_at: str,
    lease_expires_at: str,
) -> None:
    """Refreshes only heartbeat/lease columns for an active uncommitted operation."""
    if not get_settings().database_enabled or not op_id:
        return
    try:
        timeout_s = float(get_settings().database_reservation_busy_timeout_seconds)
        with _sqlite_connect_options(busy_timeout_s=timeout_s), _connect() as conn:
            conn.execute(
                """UPDATE operations
                   SET heartbeat_at = ?, lease_expires_at = ?, updated_at = ?
                   WHERE id = ?
                     AND (worker_instance_id = ? OR worker_instance_id IS NULL)
                     AND status IN ('queued', 'running', 'cancellation_requested', 'committing')
                     AND result_investigation_id IS NULL""",
                (heartbeat_at, lease_expires_at, heartbeat_at, op_id, worker_instance_id),
            )
    except Exception as e:
        _log.debug(
            "operation_heartbeat_skipped",
            extra={"operation_id": op_id, "error": _redact_credentials(str(e))},
        )


def reserve_operation(
    *,
    op_id: str,
    owner: str,
    operation_type: str,
    idempotency_scope: str | None,
    idempotency_key: str | None,
    request_fingerprint: str | None,
    status: str,
    progress_stage: str,
    worker_active: bool,
    worker_instance_id: str | None,
    worker_pid: int | None,
    heartbeat_at: str | None,
    lease_expires_at: str | None,
    expires_at: str | None,
    now_iso: str,
    is_local_active_fn=None,
) -> dict[str, Any]:
    """Atomically reserves an operation row using a plain SQL INSERT + unique constraint."""
    eff_owner = owner or "anonymous"
    new_row = {
        "id": op_id,
        "owner": eff_owner,
        "operation_type": operation_type or "investigation",
        "idempotency_scope": idempotency_scope,
        "idempotency_key": idempotency_key,
        "request_fingerprint": request_fingerprint,
        "status": status,
        "progress_stage": progress_stage,
        "result_investigation_id": None,
        "error": None,
        "worker_active": 1 if worker_active else 0,
        "deadline_exceeded": 0,
        "cancel_requested": 0,
        "committing_started_at": None,
        "created_at": now_iso,
        "updated_at": now_iso,
        "finished_at": None,
        "expires_at": expires_at,
        "worker_instance_id": worker_instance_id,
        "worker_pid": worker_pid,
        "heartbeat_at": heartbeat_at,
        "lease_expires_at": lease_expires_at,
    }
    if not get_settings().database_enabled:
        return {"outcome": "reserved", "operation": new_row}

    res_timeout = float(get_settings().database_reservation_busy_timeout_seconds)
    try:
        with _sqlite_connect_options(busy_timeout_s=res_timeout), _connect() as conn:
            if not _using_postgres():
                conn.execute("BEGIN IMMEDIATE;")
            for attempt in range(2):
                conn.execute("SAVEPOINT _sp_reserve_op;")
                try:
                    conn.execute(
                        """INSERT INTO operations (
                            id, owner, operation_type, idempotency_scope, idempotency_key,
                            request_fingerprint, status, progress_stage, result_investigation_id,
                            error, worker_active, deadline_exceeded, cancel_requested,
                            committing_started_at, created_at, updated_at, finished_at, expires_at,
                            worker_instance_id, worker_pid, heartbeat_at, lease_expires_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            new_row["id"],
                            new_row["owner"],
                            new_row["operation_type"],
                            new_row["idempotency_scope"],
                            new_row["idempotency_key"],
                            new_row["request_fingerprint"],
                            new_row["status"],
                            new_row["progress_stage"],
                            None,
                            None,
                            new_row["worker_active"],
                            0,
                            0,
                            None,
                            new_row["created_at"],
                            new_row["updated_at"],
                            None,
                            new_row["expires_at"],
                            new_row["worker_instance_id"],
                            new_row["worker_pid"],
                            new_row["heartbeat_at"],
                            new_row["lease_expires_at"],
                        ),
                    )
                    conn.execute("RELEASE SAVEPOINT _sp_reserve_op;")
                    return {"outcome": "reserved", "operation": new_row}
                except Exception as exc:
                    if not _is_unique_violation(exc):
                        raise
                    conn.execute("ROLLBACK TO SAVEPOINT _sp_reserve_op;")
                    conn.execute("RELEASE SAVEPOINT _sp_reserve_op;")

                if not idempotency_key:
                    raise PersistenceError("Duplicate operation ID generated during reservation.")

                existing_row = conn.execute(
                    """SELECT * FROM operations
                       WHERE owner = ? AND idempotency_scope = ? AND idempotency_key = ?
                       LIMIT 1""",
                    (eff_owner, idempotency_scope, idempotency_key),
                ).fetchone()
                if existing_row is None:
                    continue
                doc = dict(existing_row)
                existing_status = str(doc.get("status") or "")
                is_active_status = existing_status in ("queued", "running", "cancellation_requested", "committing")
                exp = doc.get("expires_at")
                is_expired = bool(exp and str(exp) < now_iso and not doc.get("worker_active") and not is_active_status)
                if is_expired and attempt == 0:
                    conn.execute("DELETE FROM operations WHERE id = ?", (doc["id"],))
                    conn.execute("DELETE FROM jobs WHERE id = ? AND result_investigation_id IS NULL", (doc["id"],))
                    continue

                if (
                    doc.get("request_fingerprint")
                    and request_fingerprint
                    and doc.get("request_fingerprint") != request_fingerprint
                ):
                    return {"outcome": "conflict", "operation": doc}

                linked_inv_id = doc.get("result_investigation_id") or _find_linked_investigation_id_tx(conn, doc["id"])
                if linked_inv_id:
                    if not doc.get("result_investigation_id") or existing_status in (
                        "queued", "running", "cancellation_requested", "committing", "interrupted"
                    ):
                        _finalize_operation_and_job_in_tx(
                            conn,
                            inv_id=str(linked_inv_id),
                            op_id=doc["id"],
                            now_iso=now_iso,
                        )
                        refreshed = conn.execute("SELECT * FROM operations WHERE id = ?", (doc["id"],)).fetchone()
                        if refreshed is not None:
                            doc = dict(refreshed)
                    return {"outcome": "completed", "operation": doc}

                if existing_status in ("failed", "timed_out", "cancelled", "interrupted") and attempt == 0:
                    conn.execute("DELETE FROM operations WHERE id = ? AND result_investigation_id IS NULL", (doc["id"],))
                    conn.execute("DELETE FROM jobs WHERE id = ? AND result_investigation_id IS NULL", (doc["id"],))
                    continue

                if is_active_status:
                    local_live = bool(is_local_active_fn is not None and is_local_active_fn(doc["id"]))
                    if local_live:
                        return {"outcome": "active", "operation": doc}
                    same_worker_owner = bool(
                        worker_instance_id and doc.get("worker_instance_id") == worker_instance_id
                    )
                    local_dead = bool(
                        same_worker_owner
                        and is_local_active_fn is not None
                        and not is_local_active_fn(doc["id"])
                    )
                    foreign_lease_expired = bool(
                        not same_worker_owner
                        and doc.get("lease_expires_at")
                        and str(doc.get("lease_expires_at")) < now_iso
                    )
                    if (local_dead or foreign_lease_expired) and attempt == 0:
                        conn.execute("DELETE FROM operations WHERE id = ? AND result_investigation_id IS NULL", (doc["id"],))
                        conn.execute("DELETE FROM jobs WHERE id = ? AND result_investigation_id IS NULL", (doc["id"],))
                        continue
                    return {"outcome": "active", "operation": doc}

                return {"outcome": "active", "operation": doc}

    except Exception as exc:
        if _is_sqlite_busy_exception(exc):
            raise PersistenceBusyError("Operation reservation temporarily unavailable due to database contention; please retry.") from exc
        raise

    raise PersistenceError("Could not reserve operation due to concurrent idempotency contention.")


def get_operation(op_id: str) -> dict[str, Any] | None:
    if not get_settings().database_enabled:
        return None
    try:
        with _sqlite_connect_options(read_only=True, busy_timeout_s=0.5), _connect() as conn:
            row = conn.execute("SELECT * FROM operations WHERE id = ?", (op_id,)).fetchone()
            if row is None:
                return None
            doc = dict(row)
            if not doc.get("result_investigation_id"):
                linked = _find_linked_investigation_id_tx(conn, op_id)
                if linked:
                    doc["_linked_investigation_id"] = linked
            return doc
    except Exception as exc:
        _log.warning("operation_lookup_failed", extra={"error": type(exc).__name__})
        return None


def find_operation_by_idempotency(
    *,
    owner: str,
    scope: str,
    idempotency_key: str,
    now_iso: str | None = None,
) -> dict[str, Any] | None:
    if not get_settings().database_enabled or not idempotency_key:
        return None
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT * FROM operations WHERE owner = ? AND idempotency_scope = ? AND idempotency_key = ? LIMIT 1",
                (owner or "anonymous", scope, idempotency_key),
            ).fetchone()
            if row is None:
                return None
            doc = dict(row)
            exp = doc.get("expires_at")
            if (
                now_iso
                and exp
                and exp < now_iso
                and not doc.get("worker_active")
                and doc.get("status") not in ("queued", "running", "cancellation_requested", "committing")
            ):
                return None
            return doc
    except Exception as exc:
        _log.warning("operation_lookup_failed", extra={"error": type(exc).__name__})
        return None


def delete_operation(op_id: str) -> None:
    if not get_settings().database_enabled:
        return
    try:
        with _connect() as conn:
            conn.execute("DELETE FROM operations WHERE id = ?", (op_id,))
    except Exception as exc:
        _log.warning("operation_not_deleted", extra={"job_id": op_id, "error": type(exc).__name__})


def prune_expired_operations(now_iso: str) -> int:
    if not get_settings().database_enabled:
        return 0
    try:
        with _connect() as conn:
            cur = conn.execute(
                """DELETE FROM operations
                WHERE worker_active = 0
                  AND status NOT IN ('queued', 'running', 'cancellation_requested', 'committing')
                  AND expires_at IS NOT NULL
                  AND expires_at < ?""",
                (now_iso,),
            )
            return int(getattr(cur, "rowcount", 0) or 0)
    except Exception as exc:
        _log.warning("expired_operation_cleanup_failed", extra={"error": type(exc).__name__})
        return 0
