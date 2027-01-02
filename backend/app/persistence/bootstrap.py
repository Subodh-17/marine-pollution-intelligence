"""Fail-closed operator CLI for one-time SQLite persistent disk provisioning.

Normal production app startups (`APP_ENV=production`) refuse auto-creating a
missing database even if `DATABASE_CREATE_IF_MISSING` lingers in environment
variables. Run this CLI explicitly in an operator shell when initializing a fresh
persistent volume:

    python -m app.persistence.bootstrap --confirm-path /var/data/app.db
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from contextlib import contextmanager
from typing import Any, Iterator

from app.config import get_settings
from app.logging_config import get_logger
from app.persistence import db as pdb

_log = get_logger("persistence.bootstrap")


@contextmanager
def _exclusive_bootstrap_lock(lock_path: str, timeout_s: float = 15.0) -> Iterator[None]:
    """Serialize concurrent bootstrap CLI invocations on the same target directory."""
    deadline = time.monotonic() + max(0.5, timeout_s)
    fd: int | None = None
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, f"pid={os.getpid()}\n".encode("ascii"))
            break
        except (FileExistsError, PermissionError) as exc:
            # Windows reports a lock file the previous holder just deleted (delete-pending) as access denied
            if isinstance(exc, PermissionError) and os.name != "nt":
                raise
            if time.monotonic() >= deadline:
                raise pdb.PersistenceError(
                    "Timed out waiting for concurrent bootstrap operation lock.",
                    category="database_locked",
                )
            time.sleep(0.025)
    try:
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError as exc:
                _log.debug("a lock file was not closed cleanly (%s)", type(exc).__name__)
        try:
            os.remove(lock_path)
        except OSError as exc:
            _log.warning("the start-up lock file could not be removed (%s)", type(exc).__name__)


def _probe_directory_writable(parent_dir: str) -> None:
    try:
        fd, probe_path = tempfile.mkstemp(prefix=".bootstrap_probe_", dir=parent_dir)
    except OSError as exc:
        raise pdb.PersistenceError(
            f"Persistent disk directory is not writable: {parent_dir}",
            category="database_unwritable",
        ) from exc
    try:
        os.write(fd, b"ok")
        os.fsync(fd)
    finally:
        try:
            os.close(fd)
        except OSError as exc:
            _log.debug("the probe file was not closed cleanly (%s)", type(exc).__name__)
        try:
            os.remove(probe_path)
        except OSError as exc:
            _log.warning("the probe file could not be removed (%s)", type(exc).__name__)


def _has_conflicting_bootstrap_marker(parent_dir: str, marker_path: str) -> bool:
    expected_norm = os.path.normcase(os.path.abspath(marker_path))
    for entry in os.listdir(parent_dir):
        if entry.startswith(".") and entry.endswith(".bootstrap.json"):
            candidate = os.path.normcase(os.path.abspath(os.path.join(parent_dir, entry)))
            if candidate != expected_norm:
                return True
    return False


def bootstrap_database(
    *,
    confirm_path: str,
    adopt_existing: bool = False,
) -> dict[str, Any]:
    """Explicitly provision a fresh SQLite database + durable completion markers."""
    settings = get_settings()
    if not settings.database_enabled:
        raise pdb.PersistenceError(
            "DATABASE_ENABLED is false; refusing database bootstrap.",
            category="database_disabled",
        )
    if settings.database_url:
        pdb.init_db(allow_create=False)
        return {
            "status": "postgres_initialized",
            "backend": "postgresql",
        }

    configured_raw = (settings.database_path or "").strip()
    if not configured_raw or configured_raw == ":memory:":
        raise pdb.PersistenceError(
            "SQLite bootstrap requires a file-backed DATABASE_PATH.",
            category="invalid_database_path",
        )

    abs_db = os.path.abspath(configured_raw)
    abs_confirm = os.path.abspath(confirm_path.strip()) if confirm_path else ""
    if not abs_confirm or os.path.normcase(abs_confirm) != os.path.normcase(abs_db):
        raise pdb.PersistenceError(
            f"--confirm-path ({confirm_path!r}) must exactly match configured DATABASE_PATH ({abs_db!r}).",
            category="invalid_database_path",
        )
    if os.path.isdir(abs_db):
        raise pdb.PersistenceError(
            f"Configured DATABASE_PATH points to a directory, not a database file: {abs_db}",
            category="invalid_database_path",
        )

    parent_dir = os.path.dirname(abs_db)
    if settings.app_env == "production":
        if not os.path.isdir(parent_dir):
            raise pdb.PersistenceError(
                f"Persistent volume directory does not exist in production: {parent_dir}",
                category="database_unwritable",
            )
    else:
        os.makedirs(parent_dir, exist_ok=True)
    _probe_directory_writable(parent_dir)

    marker_path = pdb._bootstrap_marker_path(abs_db)  # noqa: SLF001
    lock_path = os.path.join(parent_dir, f".{os.path.basename(abs_db)}.bootstrap.lock")

    with _exclusive_bootstrap_lock(lock_path):
        if _has_conflicting_bootstrap_marker(parent_dir, marker_path):
            raise pdb.PersistenceError(
                "Disk directory contains a bootstrap marker for a different database path; verify mount before provisioning.",
                category="invalid_database_path",
            )

        db_exists = os.path.exists(abs_db)
        marker_exists = os.path.exists(marker_path)

        if marker_exists and not db_exists:
            raise pdb.PersistenceError(
                "Bootstrap completion marker exists without the database file (wiped disk or partial failure); "
                "refusing automatic blank recreation. Restore from a verified backup instead.",
                category="database_missing",
            )

        if db_exists and not marker_exists:
            if not adopt_existing:
                raise pdb.PersistenceError(
                    "Database file already exists without a bootstrap marker; refusing silent initialization. "
                    "Verify provenance and pass --adopt-existing only if adopting a restored/verified database.",
                    category="invalid_database_path",
                )
            import sqlite3
            from pathlib import Path

            if not pdb._sqlite_header_matches(abs_db):  # noqa: SLF001
                raise pdb.PersistenceError(
                    "Existing database file does not have a valid SQLite header.",
                    category="database_corrupt",
                )
            raw_conn = sqlite3.connect(Path(abs_db).resolve().as_uri() + "?mode=rw", timeout=15.0, uri=True)
            try:
                raw_conn.row_factory = sqlite3.Row
                ic = raw_conn.execute("PRAGMA integrity_check;").fetchall()
                if len(ic) != 1 or str(ic[0][0]).lower() != "ok":
                    raise pdb.PersistenceError(
                        "Restored database failed PRAGMA integrity_check before adoption.",
                        category="database_corrupt",
                    )
                marker_payload = {
                    "version": 1,
                    "database_path_norm": os.path.normcase(abs_db),
                    "database_basename": os.path.basename(abs_db),
                    "adopted_existing": True,
                }
                meta_cols = {
                    r["name"] for r in raw_conn.execute("PRAGMA table_info(persistence_meta);").fetchall()
                }
                if "text_value" in meta_cols:
                    raw_conn.execute(
                        """INSERT INTO persistence_meta (key, int_value, text_value)
                           VALUES ('bootstrap_state', 1, ?)
                           ON CONFLICT(key) DO UPDATE SET int_value = 1, text_value = excluded.text_value""",
                        (json.dumps(marker_payload, sort_keys=True),),
                    )
                    raw_conn.commit()
            finally:
                raw_conn.close()

            pdb.reset_schema_cache()
            pdb._write_bootstrap_marker(abs_db)  # noqa: SLF001
            try:
                pdb.init_db(allow_create=False)
                pdb.record_bootstrap_state_metadata(abs_db, marker_payload)
            except Exception:
                try:
                    os.remove(marker_path)
                except OSError as clean_exc:
                    _log.warning("bootstrap_marker_not_removed", extra={"path": marker_path, "error": str(clean_exc)})
                raise
            return {
                "status": "adopted_existing",
                "backend": "sqlite",
                "database_path": abs_db,
                "marker_path": marker_path,
            }

        if db_exists and marker_exists:
            marker_payload = pdb._validate_bootstrap_marker(marker_path, abs_db)  # noqa: SLF001
            pdb.reset_schema_cache()
            pdb.init_db(allow_create=False)
            pdb.record_bootstrap_state_metadata(abs_db, marker_payload)
            return {
                "status": "already_bootstrapped",
                "backend": "sqlite",
                "database_path": abs_db,
                "marker_path": marker_path,
            }

        # Fresh provisioning on empty verified mount.
        pdb.reset_schema_cache()
        pdb.init_db(allow_create=True, explicit_bootstrap=True)
        marker_payload = pdb._validate_bootstrap_marker(marker_path, abs_db)  # noqa: SLF001
        pdb.record_bootstrap_state_metadata(abs_db, marker_payload)
        return {
            "status": "bootstrapped",
            "backend": "sqlite",
            "database_path": abs_db,
            "marker_path": marker_path,
        }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Explicitly provision initial SQLite persistent storage for Marine Pollution Intelligence."
    )
    parser.add_argument(
        "--confirm-path",
        required=True,
        help="Exact filesystem path matching DATABASE_PATH (e.g. /var/data/app.db) to guard against accidental creation.",
    )
    parser.add_argument(
        "--adopt-existing",
        action="store_true",
        help="Validate and adopt an existing restored database file that lacks a sibling bootstrap marker.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON result payload.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        result = bootstrap_database(
            confirm_path=args.confirm_path,
            adopt_existing=bool(args.adopt_existing),
        )
    except Exception as exc:
        if args.json:
            print(json.dumps({"status": "error", "error": str(exc)}), file=sys.stderr)
        else:
            print(f"Bootstrap failed: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result))
    else:
        print(f"Bootstrap {result['status']}: {result.get('database_path', result.get('backend'))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
