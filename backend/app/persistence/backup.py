"""Consistent online SQLite backup CLI with integrity verification & retention.

Uses SQLite's native online backup API (`sqlite3.Connection.backup`), verifies
`PRAGMA integrity_check` before atomically promoting the backup file, and only
prunes older backups after a verified new backup succeeds.

Same-filesystem / same-disk backups only copy on-instance staging files and do NOT
survive persistent disk loss: by default this CLI refuses destinations on the
same directory/device as the source database unless `--allow-local-staging` is
passed explicitly (e.g. before shipping the verified file to off-instance storage).
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from typing import Any

from app.config import get_settings
from app.logging_config import get_logger
from app.persistence import db as pdb

_log = get_logger("persistence.backup")


class BackupError(RuntimeError):
    """Raised when SQLite backup creation or verification fails closed."""


def _nearest_existing_ancestor(path: str) -> str:
    cur = os.path.abspath(path)
    while not os.path.exists(cur):
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return cur


def _is_same_mount_or_dir(source_db: str, dest_dir: str) -> tuple[bool, str | None]:
    src_dir = os.path.normcase(os.path.dirname(os.path.abspath(source_db)))
    dst_abs = os.path.normcase(os.path.abspath(dest_dir))
    if dst_abs == src_dir or dst_abs.startswith(src_dir + os.sep):
        return True, "destination directory resides inside the database directory"
    try:
        src_dev = os.stat(os.path.dirname(os.path.abspath(source_db))).st_dev
        dst_ancestor = _nearest_existing_ancestor(dst_abs)
        dst_dev = os.stat(dst_ancestor).st_dev
        if src_dev == dst_dev:
            return True, "destination resides on the same filesystem/volume device as the database"
    except OSError as exc:
        _log.warning("the two disks could not be compared (%s)", type(exc).__name__)
    return False, None


def _verify_backup_sqlite(backup_path: str) -> None:
    uri = f"file:{os.path.abspath(backup_path)}?mode=ro"
    if os.name == "nt":
        from pathlib import Path

        uri = Path(backup_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, timeout=30.0, uri=True)
    try:
        rows = conn.execute("PRAGMA integrity_check;").fetchall()
        if len(rows) != 1 or str(rows[0][0]).lower() != "ok":
            raise BackupError(f"Backup failed PRAGMA integrity_check: {rows!r}")
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%';"
            ).fetchall()
        }
        if not {"investigations", "persistence_meta"}.issubset(tables):
            raise BackupError(
                f"Backup is missing expected application tables (found {sorted(tables)!r})."
            )
    finally:
        conn.close()


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run_backup(
    *,
    dest_dir: str,
    db_path: str | None = None,
    keep: int = 7,
    allow_local_staging: bool = False,
) -> dict[str, Any]:
    """Create a verified timestamped SQLite backup, then enforce retention."""
    settings = get_settings()
    if db_path is None:
        if settings.database_url:
            raise BackupError("SQLite backup CLI does not support PostgreSQL DATABASE_URL (use pg_dump).")
        raw_path = (settings.database_path or "").strip()
    else:
        raw_path = db_path.strip()

    if not raw_path or raw_path == ":memory:":
        raise BackupError("Source database path must be a file-backed SQLite database.")

    src_abs = os.path.abspath(raw_path)
    if not os.path.isfile(src_abs):
        raise BackupError(f"Source SQLite database does not exist: {src_abs}")
    if not pdb._sqlite_header_matches(src_abs):  # noqa: SLF001
        raise BackupError(f"Source file does not have a valid SQLite header: {src_abs}")

    dest_abs = os.path.abspath(dest_dir)
    same_disk, same_reason = _is_same_mount_or_dir(src_abs, dest_abs)
    if same_disk and not allow_local_staging:
        raise BackupError(
            f"Refusing backup to {dest_abs!r} ({same_reason}) because local same-disk files do NOT "
            "survive volume failure; pass --allow-local-staging only for temporary staging before "
            "shipping to an external off-instance destination."
        )

    keep_count = max(1, int(keep))
    os.makedirs(dest_abs, exist_ok=True)
    base_name = os.path.basename(src_abs)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    tmp_path = os.path.join(dest_abs, f".{base_name}.backup.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}.sqlite")
    final_path = os.path.join(dest_abs, f"{base_name}.{stamp}.sqlite")

    try:
        from pathlib import Path

        src_uri = Path(src_abs).resolve().as_uri() + "?mode=ro"
        src_conn = sqlite3.connect(src_uri, timeout=30.0, uri=True, isolation_level=None)
        try:
            dst_conn = sqlite3.connect(tmp_path, timeout=30.0)
            try:
                src_conn.backup(dst_conn)
                dst_conn.execute("PRAGMA journal_mode = DELETE;")
                dst_conn.commit()
            finally:
                dst_conn.close()
        finally:
            src_conn.close()

        _verify_backup_sqlite(tmp_path)
        sha256 = _sha256_file(tmp_path)
        size_bytes = os.path.getsize(tmp_path)
        os.replace(tmp_path, final_path)
    finally:
        for suffix in ("", "-wal", "-shm", "-journal"):
            candidate = tmp_path + suffix
            if os.path.exists(candidate):
                try:
                    os.remove(candidate)
                except OSError as clean_exc:
                    _log.warning("backup_temp_file_not_removed", extra={"path": candidate, "error": str(clean_exc)})

    # Prune older verified backups strictly AFTER the new backup succeeded and promoted.
    pattern = os.path.join(dest_abs, f"{glob.escape(base_name)}.*.sqlite")
    existing = sorted(glob.glob(pattern), key=os.path.basename, reverse=True)
    pruned: list[str] = []
    for old_path in existing[keep_count:]:
        if os.path.normcase(old_path) == os.path.normcase(final_path):
            continue
        try:
            os.remove(old_path)
            pruned.append(old_path)
        except OSError as clean_exc:
            _log.warning("old_backup_not_removed", extra={"path": old_path, "error": str(clean_exc)})

    return {
        "status": "ok",
        "source_path": src_abs,
        "backup_path": final_path,
        "size_bytes": size_bytes,
        "sha256": sha256,
        "integrity_check": "ok",
        "local_staging": bool(same_disk),
        "retained_count": min(len(existing), keep_count),
        "pruned_paths": pruned,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Take an integrity-verified SQLite online backup with retention pruning."
    )
    parser.add_argument(
        "--dest",
        required=True,
        help="Destination directory for verified timestamped backups (off-instance mount by default).",
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="Optional explicit SQLite file path (defaults to configured DATABASE_PATH).",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=7,
        help="Number of newest verified backups to retain after the new backup succeeds (default: 7).",
    )
    parser.add_argument(
        "--allow-local-staging",
        action="store_true",
        help="Allow staging backups on the same filesystem/device before shipping off-instance.",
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
        result = run_backup(
            dest_dir=args.dest,
            db_path=args.db_path,
            keep=args.keep,
            allow_local_staging=bool(args.allow_local_staging),
        )
    except Exception as exc:
        if args.json:
            print(json.dumps({"status": "error", "error": str(exc)}), file=sys.stderr)
        else:
            print(f"Backup failed: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result))
    else:
        print(f"Backup verified: {result['backup_path']} ({result['size_bytes']} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
