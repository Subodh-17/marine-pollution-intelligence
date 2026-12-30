"""
Offline SQLite investigation artifact compaction utility (CP-01 / CP-01.1).

Safely moves legacy inline `data:image/png;base64,...` images out of
`investigations.data_json` into the content-addressed artifact store.

CP-01.1 safety invariants:
  - Never invokes retention pruning during compaction.
  - Verifies read-back SHA-256 of every written PNG blob before updating rows.
  - Streams rows in batches (`fetchmany(50)`) rather than loading the DB into RAM.
  - Creates a pre-compaction SQLite online backup by default (opt out via `backup=False`).
  - Validates target `--artifacts-dir` matches configured `ARTIFACTS_DIR` unless
    explicitly overridden (`allow_custom_artifacts_dir=True`), and refuses touching the
    live default `backend/data/app.db` path without explicit `allow_live_db=True`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
import uuid

from app.config import get_settings
from app.logging_config import get_logger
from app.persistence.artifacts import (
    _release_owner_liveness_lock_handle_only,
    acquire_artifact_lease,
    decouple_investigation_imagery,
    force_cleanup_abandoned_lease_state,
    invalidate_artifact_health_cache,
    load_png_bytes,
    release_artifact_lease,
    validate_and_refresh_lease_for_commit,
)

_log = get_logger("persistence.compact_artifacts")


def _safe_log_post_commit(level: str, event: str, extra: dict, cleanup_warnings: list[str]) -> None:
    """Logs post-COMMIT warnings/errors without ever letting logger failures mask `committed=True`."""
    try:
        fn = getattr(_log, level, _log.warning)
        fn(event, extra=extra)
    except Exception as log_exc:
        cleanup_warnings.append(f"Post-commit logging failed ({event}): {log_exc}")


def _default_live_db_path() -> str:
    return os.path.normcase(
        os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "data", "app.db"))
    )


def compact_database_imagery(
    db_path: str,
    artifacts_dir: str,
    *,
    dry_run: bool = False,
    vacuum: bool = False,
    backup: bool = True,
    backup_path: str | None = None,
    overwrite_backup: bool = False,
    allow_custom_artifacts_dir: bool = False,
    allow_live_db: bool = False,
    lease_ttl_seconds: float | None = None,
) -> dict[str, object]:
    """Compacts inline base64 SAR PNGs inside `db_path` into `artifacts_dir`."""
    if not db_path or not os.path.isfile(db_path):
        raise FileNotFoundError(f"SQLite database file not found: {db_path!r}")

    abs_db = os.path.abspath(db_path)
    if not allow_live_db and os.path.normcase(abs_db) == _default_live_db_path():
        raise PermissionError(
            "Refusing to compact the default live database without explicit allow_live_db / --confirm-live-db."
        )

    configured_art = os.path.abspath(get_settings().artifacts_dir)
    abs_art = os.path.abspath(artifacts_dir)
    if not dry_run and not allow_custom_artifacts_dir and os.path.normcase(abs_art) != os.path.normcase(configured_art):
        raise ValueError(
            f"Target artifacts_dir ({abs_art}) does not match configured ARTIFACTS_DIR ({configured_art}); "
            "pass allow_custom_artifacts_dir=True / --allow-custom-artifacts-dir to override."
        )

    size_before = os.path.getsize(abs_db)
    created_backup_path: str | None = None

    # Use separate write transaction after verifying no active conflicting writer holds the DB.
    conn = sqlite3.connect(abs_db, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    rows_scanned = 0
    rows_compacted = 0
    rows_skipped = 0
    blobs_verified = 0
    json_bytes_before = 0
    json_bytes_after = 0

    # Transaction-scoped pre-commit lease (`F-01`): every newly stored or referenced blob
    # stays protected across slow batches, final read-back verification, and until
    # AFTER SQLite COMMIT / ROLLBACK finishes.
    compaction_lease_id: str | None = None
    required_shas: set[str] = set()
    committed = False
    cleanup_warnings: list[str] = []
    vacuum_attempted = False
    vacuum_succeeded: bool | None = None
    vacuum_ms = 0.0
    try:
        if not dry_run:
            # Fail loudly before backup if another process holds an active write lock,
            # then run sqlite online backup cleanly before opening the compaction transaction
            # (conn.backup cannot step on Windows while conn itself holds BEGIN IMMEDIATE).
            try:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute("ROLLBACK;")
            except sqlite3.OperationalError as exc:
                raise RuntimeError(f"Cannot acquire exclusive compaction lock on {abs_db!r}: {exc}") from exc

            if backup:
                bpath = backup_path or f"{abs_db}.precompact-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}.bak"
                if os.path.exists(bpath) and not overwrite_backup:
                    raise FileExistsError(
                        f"Refusing to overwrite existing backup file: {bpath!r} (pass overwrite_backup=True / --overwrite-backup to override)."
                    )
                if not os.path.exists(bpath):
                    # Atomically reserve new backup file exclusively before SQLite opens it.
                    with open(bpath, "xb"):
                        pass
                bconn = sqlite3.connect(bpath)
                try:
                    conn.backup(bconn)
                finally:
                    bconn.close()
                created_backup_path = bpath

            try:
                conn.execute("BEGIN IMMEDIATE;")
            except sqlite3.OperationalError as exc:
                raise RuntimeError(f"Cannot acquire exclusive compaction lock on {abs_db!r}: {exc}") from exc

            compaction_lease_id = acquire_artifact_lease(
                set(),
                abs_art,
                ttl_seconds=lease_ttl_seconds,
                allow_empty=True,
                auto_renew=True,
            )

        read_cur = conn.cursor()
        write_cur = conn.cursor()
        read_cur.execute("SELECT id, data_json FROM investigations ORDER BY rowid;")

        while True:
            batch = read_cur.fetchmany(50)
            if not batch:
                break
            for row in batch:
                rows_scanned += 1
                raw_json = row["data_json"]
                if not isinstance(raw_json, str):
                    rows_skipped += 1
                    continue
                json_bytes_before += len(raw_json.encode("utf-8"))
                try:
                    payload = json.loads(raw_json)
                except json.JSONDecodeError:
                    rows_skipped += 1
                    json_bytes_after += len(raw_json.encode("utf-8"))
                    continue

                if dry_run:
                    sat = payload.get("satellite") if isinstance(payload, dict) else None
                    has_inline = isinstance(sat, dict) and any(
                        isinstance(sat.get(k), str) and sat.get(k).startswith("data:image/png;base64,")
                        for k in ("original_image", "processed_image", "detection_overlay")
                    )
                    if has_inline:
                        rows_compacted += 1
                    json_bytes_after += len(raw_json.encode("utf-8"))
                    continue

                decoupled, changed = decouple_investigation_imagery(
                    payload,
                    row["id"],
                    abs_art,
                    prune=False,
                    hold_lease=True,
                    lease_id=compaction_lease_id,
                )
                if isinstance(decoupled, dict):
                    decoupled.pop("_cp013_lease_id", None)
                if not changed:
                    json_bytes_after += len(raw_json.encode("utf-8"))
                    continue

                # Read-back verification of every newly stored blob BEFORE updating data_json.
                refs = (decoupled.get("satellite") or {}).get("imagery_artifacts") or {}
                for meta in refs.values():
                    sha = meta.get("sha256")
                    verified = load_png_bytes(sha, abs_art)
                    if verified is None or hashlib.sha256(verified).hexdigest() != sha:
                        raise RuntimeError(
                            f"Read-back SHA-256 verification failed for investigation {row['id']} blob {sha}."
                        )
                    if isinstance(sha, str):
                        required_shas.add(sha)
                    blobs_verified += 1

                compact_json = json.dumps(decoupled, default=str)
                json_bytes_after += len(compact_json.encode("utf-8"))
                write_cur.execute(
                    "UPDATE investigations SET data_json = ? WHERE id = ?;",
                    (compact_json, row["id"]),
                )
                rows_compacted += 1

        if not dry_run:
            # F07: Validate lease existence, non-expiry, disk/memory consistency, and full SHA
            # coverage immediately before COMMIT; abort and ROLLBACK on any validation failure.
            validate_and_refresh_lease_for_commit(compaction_lease_id, required_shas, abs_art)
            if rows_compacted > 0:
                write_cur.execute(
                    "CREATE TABLE IF NOT EXISTS persistence_meta "
                    "(key TEXT PRIMARY KEY, int_value INTEGER NOT NULL DEFAULT 0);"
                )
                write_cur.execute(
                    "INSERT INTO persistence_meta (key, int_value) VALUES ('write_seq', 1) "
                    "ON CONFLICT(key) DO UPDATE SET int_value = persistence_meta.int_value + 1;"
                )
            conn.execute("COMMIT;")
            committed = True
    except Exception:
        if not dry_run and not committed:
            try:
                conn.execute("ROLLBACK;")
            except Exception as rb_exc:
                _log.warning("compaction_rollback_failed", extra={"db_path": abs_db, "error": str(rb_exc)})
        raise
    else:
        if not dry_run and committed:
            try:
                from app.persistence.db import _bump_db_write_seq
                _bump_db_write_seq()
            except Exception as seq_exc:
                cleanup_warnings.append(f"Post-commit DB write sequence update failed: {seq_exc}")
                _safe_log_post_commit(
                    "warning",
                    "compaction_post_commit_seq_bump_failed",
                    {"db_path": abs_db, "committed": True, "error": str(seq_exc)},
                    cleanup_warnings,
                )
            try:
                invalidate_artifact_health_cache()
            except Exception as cache_exc:
                cleanup_warnings.append(f"Post-commit health cache invalidation failed: {cache_exc}")
                _safe_log_post_commit(
                    "warning",
                    "compaction_post_commit_cache_invalidation_failed",
                    {"db_path": abs_db, "committed": True, "error": str(cache_exc)},
                    cleanup_warnings,
                )
            if vacuum:
                vacuum_attempted = True
                t_vac = time.perf_counter()
                try:
                    conn.execute("VACUUM;")
                    vacuum_succeeded = True
                except Exception as vac_exc:
                    vacuum_succeeded = False
                    vac_msg = f"Post-commit VACUUM failed (database changes WERE committed): {vac_exc}"
                    cleanup_warnings.append(vac_msg)
                    _safe_log_post_commit(
                        "warning",
                        "compaction_post_commit_vacuum_failed",
                        {"db_path": abs_db, "committed": True, "error": str(vac_exc)},
                        cleanup_warnings,
                    )
                finally:
                    vacuum_ms = round((time.perf_counter() - t_vac) * 1000.0, 3)
    finally:
        # Idempotent lease release ALWAYS runs strictly AFTER SQLite COMMIT or ROLLBACK,
        # and NEVER skips `conn.close()` or falsely reports a committed transaction as failed.
        try:
            if compaction_lease_id is not None:
                try:
                    release_artifact_lease(compaction_lease_id, abs_art)
                except Exception as rel_exc:
                    try:
                        force_cleanup_abandoned_lease_state(compaction_lease_id)
                    except Exception:
                        try:
                            _release_owner_liveness_lock_handle_only(compaction_lease_id)
                        except Exception as clean_exc:
                            _log.warning("lease_lock_release_failed", extra={"lease_id": compaction_lease_id, "error": str(clean_exc)})
                    err_msg = f"Post-{'commit' if committed else 'rollback'} lease release failed: {rel_exc}"
                    cleanup_warnings.append(err_msg)
                    _safe_log_post_commit(
                        "error",
                        "compaction_post_commit_lease_release_failed" if committed else "compaction_post_rollback_lease_release_failed",
                        {"lease_id": compaction_lease_id, "committed": committed, "error": str(rel_exc)},
                        cleanup_warnings,
                    )
        finally:
            try:
                conn.close()
            except Exception as close_exc:
                cleanup_warnings.append(f"SQLite close failed: {close_exc}")
                _safe_log_post_commit(
                    "warning",
                    "compaction_conn_close_failed",
                    {"db_path": abs_db, "error": str(close_exc)},
                    cleanup_warnings,
                )

    size_after: int | None
    try:
        size_after = os.path.getsize(abs_db)
    except Exception as stat_exc:
        size_after = None
        cleanup_warnings.append(f"Post-commit DB size check failed: {stat_exc}")
        _safe_log_post_commit(
            "warning",
            "compaction_post_commit_stat_failed",
            {"db_path": abs_db, "committed": committed, "error": str(stat_exc)},
            cleanup_warnings,
        )

    return {
        "rows_scanned": rows_scanned,
        "rows_compacted": rows_compacted,
        "rows_skipped": rows_skipped,
        "blobs_verified": blobs_verified,
        "backup_path": created_backup_path,
        "json_bytes_before": json_bytes_before,
        "json_bytes_after": json_bytes_after,
        "db_bytes_before": size_before,
        "db_bytes_after": size_after,
        "committed": committed,
        "vacuum_attempted": vacuum_attempted,
        "vacuum_succeeded": vacuum_succeeded,
        "vacuum_ms": vacuum_ms,
        "cleanup_incomplete": bool(cleanup_warnings),
        "cleanup_warnings": cleanup_warnings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Safely compact inline base64 SAR images out of SQLite data_json.")
    parser.add_argument("--db-path", required=True, help="Explicit path to target SQLite database.")
    parser.add_argument("--artifacts-dir", required=True, help="Target content-addressed artifacts directory.")
    parser.add_argument("--dry-run", action="store_true", help="Inspect without writing blobs or mutating DB.")
    parser.add_argument("--vacuum", action="store_true", help="Run SQLite VACUUM after compacting.")
    parser.add_argument("--no-backup", action="store_true", help="Skip creating pre-compaction backup file.")
    parser.add_argument("--overwrite-backup", action="store_true", help="Allow overwriting an existing explicit backup file.")
    parser.add_argument("--allow-custom-artifacts-dir", action="store_true", help="Allow compacting outside configured ARTIFACTS_DIR.")
    parser.add_argument("--confirm-live-db", action="store_true", help="Required if targeting default backend/data/app.db.")
    args = parser.parse_args(argv)

    summary = compact_database_imagery(
        args.db_path,
        args.artifacts_dir,
        dry_run=args.dry_run,
        vacuum=args.vacuum,
        backup=not args.no_backup,
        overwrite_backup=args.overwrite_backup,
        allow_custom_artifacts_dir=args.allow_custom_artifacts_dir,
        allow_live_db=args.confirm_live_db,
    )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
