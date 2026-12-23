"""Fail-closed CLI for auditing, applying, and rolling back anonymous-record ownership migration."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timezone
from typing import Any

from app import auth as auth_module
from app.config import get_settings
from app.logging_config import get_logger
from app.persistence import db as _db

_log = get_logger("auth_ownership_migration")

MIGRATION_META_KEY = "ownership_migration_2026_12"
DEFAULT_VALID_MODES: tuple[str, ...] = ("real_satellite", "demo")
_CHUNK_SIZE = 400

EXIT_OK = 0
EXIT_CONFIG_OR_INPUT = 1
EXIT_PRECONDITION_FAILED = 2
EXIT_ALREADY_APPLIED = 3
EXIT_DB_ERROR = 4


class OwnershipMigrationError(Exception):
    def __init__(self, message: str, *, exit_code: int, reason_code: str) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.reason_code = reason_code


def _resolved_db_backend(settings: Any) -> str:
    url = (settings.database_url or "").strip().lower()
    if url.startswith(("postgres://", "postgresql://")):
        return "postgresql"
    return "sqlite"


def _validate_environment(*, settings: Any, confirm_production: bool, expect_backend: str) -> str:
    if not settings.database_enabled:
        raise OwnershipMigrationError(
            "DATABASE_ENABLED is false; refusing ownership migration.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="database_disabled",
        )
    is_prod = str(settings.app_env).strip().lower() == "production"
    if is_prod and not confirm_production:
        raise OwnershipMigrationError(
            "APP_ENV=production requires explicit --confirm-production flag.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="missing_production_confirmation",
        )
    if not is_prod and confirm_production:
        raise OwnershipMigrationError(
            "--confirm-production was passed, but APP_ENV is not 'production'.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="unexpected_production_confirmation",
        )
    actual_backend = _resolved_db_backend(settings)
    if expect_backend != actual_backend:
        raise OwnershipMigrationError(
            f"Expected database backend '{expect_backend}', but resolved '{actual_backend}'.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="backend_mismatch",
        )
    return actual_backend


def _payload_digest(conn: Any) -> str:
    h = hashlib.sha256()
    rows = conn.execute(
        "SELECT id, created_at, mode, attribution_status, data_json FROM investigations ORDER BY id"
    ).fetchall()
    for row in rows:
        item = [row["id"], row["created_at"], row["mode"], row["attribution_status"], row["data_json"]]
        h.update(json.dumps(item, sort_keys=True).encode("utf-8"))
    return h.hexdigest()


def _parse_modes(raw: str) -> tuple[str, ...]:
    modes = tuple(dict.fromkeys(m.strip() for m in raw.split(",") if m.strip()))
    if not modes:
        raise OwnershipMigrationError(
            "At least one allowed mode must be specified via --modes.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="empty_modes",
        )
    return modes


def _chunks(items: list[str], size: int = _CHUNK_SIZE) -> list[list[str]]:
    return [items[i:i + size] for i in range(0, len(items), size)]


def _in_placeholders(count: int) -> str:
    return ", ".join("?" for _ in range(count))


def _acquire_write_lock(conn: Any, *, db_backend: str, for_update_sql: bool) -> None:
    if not for_update_sql:
        return
    if db_backend == "sqlite" and isinstance(conn, sqlite3.Connection) and not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE;")
    elif db_backend == "postgresql":
        # Serialize concurrent ownership migration/rollback runs via transaction-scoped advisory lock
        conn.execute("SELECT pg_advisory_xact_lock(2614302026);")


def _select_by_ids(conn: Any, table: str, ids: list[str], *, where_extra: str = "", params_extra: tuple = ()) -> list[Any]:
    rows: list[Any] = []
    for chunk in _chunks(ids):
        ph = _in_placeholders(len(chunk))
        sql = f"SELECT id FROM {table} WHERE id IN ({ph}){where_extra} ORDER BY id"
        rows.extend(conn.execute(sql, (*chunk, *params_extra)).fetchall())
    return rows


def _update_owner_by_ids(conn: Any, table: str, ids: list[str], *, from_owner: str, to_owner: str) -> int:
    total = 0
    for chunk in _chunks(ids):
        ph = _in_placeholders(len(chunk))
        cur = conn.execute(
            f"UPDATE {table} SET owner = ? WHERE owner = ? AND id IN ({ph})",
            (to_owner, from_owner, *chunk),
        )
        total += max(0, int(cur.rowcount))
    return total


def _check_idempotency_collisions(conn: Any, target_owner: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT idempotency_scope, idempotency_key, COUNT(*) AS cnt
           FROM operations
           WHERE idempotency_key IS NOT NULL
             AND owner IN ('anonymous', ?)
           GROUP BY idempotency_scope, idempotency_key
           HAVING COUNT(*) > 1""",
        (target_owner,),
    ).fetchall()
    return [
        {"scope": r["idempotency_scope"], "key": r["idempotency_key"], "count": int(r["cnt"])}
        for r in rows
    ]


def _fetch_plan(conn: Any, *, target_owner: str, allowed_modes: tuple[str, ...], lock_rows: bool) -> dict[str, Any]:
    lock_clause = " FOR UPDATE" if lock_rows else ""
    inv_rows = conn.execute(
        f"SELECT id, mode FROM investigations WHERE owner = 'anonymous' ORDER BY id{lock_clause}"
    ).fetchall()
    allowed_set = set(allowed_modes)
    migrate_ids = [str(r["id"]) for r in inv_rows if r["mode"] in allowed_set]
    quarantined = [
        {"id": str(r["id"]), "mode": str(r["mode"])}
        for r in inv_rows
        if r["mode"] not in allowed_set
    ]

    job_ids: list[str] = []
    op_ids: list[str] = []
    for chunk in _chunks(migrate_ids):
        ph = _in_placeholders(len(chunk))
        job_rows = conn.execute(
            f"SELECT id FROM jobs WHERE owner = 'anonymous' AND result_investigation_id IN ({ph}) ORDER BY id{lock_clause}",
            tuple(chunk),
        ).fetchall()
        job_ids.extend(str(r["id"]) for r in job_rows)

        op_rows = conn.execute(
            f"SELECT id FROM operations WHERE owner = 'anonymous' AND result_investigation_id IN ({ph}) ORDER BY id{lock_clause}",
            tuple(chunk),
        ).fetchall()
        op_ids.extend(str(r["id"]) for r in op_rows)

    orphan_jobs_row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM jobs WHERE owner = 'anonymous' AND (result_investigation_id IS NULL OR result_investigation_id = '')"
    ).fetchone()
    orphan_ops_row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM operations WHERE owner = 'anonymous' AND (result_investigation_id IS NULL OR result_investigation_id = '')"
    ).fetchone()

    collisions = _check_idempotency_collisions(conn, target_owner)
    return {
        "migrate_investigation_ids": migrate_ids,
        "quarantined_investigations": quarantined,
        "migrate_job_ids": sorted(dict.fromkeys(job_ids)),
        "migrate_operation_ids": sorted(dict.fromkeys(op_ids)),
        "unlinked_anonymous_jobs_kept": int(orphan_jobs_row["cnt"]) if orphan_jobs_row else 0,
        "unlinked_anonymous_operations_kept": int(orphan_ops_row["cnt"]) if orphan_ops_row else 0,
        "idempotency_collisions": collisions,
    }


def _parse_audit_record(raw_text: str | None) -> dict[str, Any]:
    if not raw_text:
        raise OwnershipMigrationError(
            "Audit record in persistence_meta is empty.",
            exit_code=EXIT_PRECONDITION_FAILED,
            reason_code="invalid_audit_record",
        )
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        raise OwnershipMigrationError(
            "Audit record in persistence_meta is corrupted JSON; refusing rollback.",
            exit_code=EXIT_PRECONDITION_FAILED,
            reason_code="invalid_audit_record",
        ) from None
    if not isinstance(data, dict) or not isinstance(data.get("target_owner"), str) or not data["target_owner"].strip():
        raise OwnershipMigrationError(
            "Audit record in persistence_meta is missing required target_owner.",
            exit_code=EXIT_PRECONDITION_FAILED,
            reason_code="invalid_audit_record",
        )
    return data


def run_migration(
    *,
    action: str,
    target_owner: str | None,
    allowed_modes: tuple[str, ...] = DEFAULT_VALID_MODES,
    confirm_production: bool = False,
    expect_backend: str = "postgresql",
    meta_key: str = MIGRATION_META_KEY,
) -> dict[str, Any]:
    settings = get_settings()
    db_backend = _validate_environment(
        settings=settings,
        confirm_production=confirm_production,
        expect_backend=expect_backend,
    )

    if action not in ("dry-run", "apply", "rollback"):
        raise OwnershipMigrationError(
            f"Unsupported action: {action}",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="invalid_action",
        )

    try:
        with _db._connect() as conn:
            is_write = action in ("apply", "rollback")
            _acquire_write_lock(conn, db_backend=db_backend, for_update_sql=is_write)

            if action == "rollback":
                lock_clause = " FOR UPDATE" if db_backend == "postgresql" else ""
                meta_row = conn.execute(
                    f"SELECT text_value FROM persistence_meta WHERE key = ?{lock_clause}",
                    (meta_key,),
                ).fetchone()
                if meta_row is None:
                    raise OwnershipMigrationError(
                        f"No audit record '{meta_key}' found in persistence_meta; nothing to roll back.",
                        exit_code=EXIT_PRECONDITION_FAILED,
                        reason_code="migration_record_missing",
                    )
                audit = _parse_audit_record(meta_row["text_value"])
                rec_owner = audit["target_owner"].strip()
                inv_ids = [str(x) for x in audit.get("migrated_investigation_ids") or []]
                job_ids = [str(x) for x in audit.get("migrated_job_ids") or []]
                op_ids = [str(x) for x in audit.get("migrated_operation_ids") or []]

                pre_digest = _payload_digest(conn)
                rb_inv = _update_owner_by_ids(conn, "investigations", inv_ids, from_owner=rec_owner, to_owner="anonymous")
                rb_jobs = _update_owner_by_ids(conn, "jobs", job_ids, from_owner=rec_owner, to_owner="anonymous")
                rb_ops = _update_owner_by_ids(conn, "operations", op_ids, from_owner=rec_owner, to_owner="anonymous")
                conn.execute("DELETE FROM persistence_meta WHERE key = ?", (meta_key,))
                post_digest = _payload_digest(conn)
                if post_digest != pre_digest:
                    raise OwnershipMigrationError(
                        "Payload SHA-256 changed during rollback; aborting transaction.",
                        exit_code=EXIT_DB_ERROR,
                        reason_code="payload_digest_mismatch",
                    )
                result = {
                    "action": "rollback",
                    "outcome": "rolled_back",
                    "db_backend": db_backend,
                    "meta_key": meta_key,
                    "target_owner": rec_owner,
                    "reverted_counts": {
                        "investigations": rb_inv,
                        "jobs": rb_jobs,
                        "operations": rb_ops,
                    },
                    "skipped_post_migration_changes": {
                        "investigations": max(0, len(inv_ids) - rb_inv),
                        "jobs": max(0, len(job_ids) - rb_jobs),
                        "operations": max(0, len(op_ids) - rb_ops),
                    },
                    "payload_sha256": post_digest,
                    "payload_unchanged": True,
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                }
                _log.info("ownership_migration_rollback_succeeded", extra=result)
                return result

            if not target_owner or not target_owner.strip():
                raise OwnershipMigrationError(
                    "--target-owner is required for --dry-run and --apply.",
                    exit_code=EXIT_CONFIG_OR_INPUT,
                    reason_code="missing_target_owner",
                )
            clean_owner = target_owner.strip()
            if auth_module.is_reserved_username(clean_owner):
                raise OwnershipMigrationError(
                    f"Target owner '{clean_owner}' is reserved and cannot own migrated records.",
                    exit_code=EXIT_CONFIG_OR_INPUT,
                    reason_code="reserved_target_owner",
                )
            lock_clause = " FOR UPDATE" if (is_write and db_backend == "postgresql") else ""
            user_row = conn.execute(
                f"SELECT username FROM users WHERE username = ?{lock_clause}",
                (clean_owner,),
            ).fetchone()
            if user_row is None:
                raise OwnershipMigrationError(
                    f"Target owner '{clean_owner}' does not exist in users table.",
                    exit_code=EXIT_PRECONDITION_FAILED,
                    reason_code="target_user_missing",
                )

            existing_meta = conn.execute(
                f"SELECT int_value, text_value FROM persistence_meta WHERE key = ?{lock_clause}",
                (meta_key,),
            ).fetchone()
            plan = _fetch_plan(
                conn,
                target_owner=clean_owner,
                allowed_modes=allowed_modes,
                lock_rows=(is_write and db_backend == "postgresql"),
            )
            if plan["idempotency_collisions"]:
                raise OwnershipMigrationError(
                    "Refusing migration: moving anonymous operations would collide on (owner, idempotency_scope, idempotency_key).",
                    exit_code=EXIT_PRECONDITION_FAILED,
                    reason_code="idempotency_collision",
                )

            pre_digest = _payload_digest(conn)
            if action == "dry-run":
                result = {
                    "action": "dry-run",
                    "outcome": "planned",
                    "db_backend": db_backend,
                    "meta_key": meta_key,
                    "already_applied": existing_meta is not None,
                    "target_owner": clean_owner,
                    "allowed_modes": list(allowed_modes),
                    "planned_counts": {
                        "investigations": len(plan["migrate_investigation_ids"]),
                        "jobs": len(plan["migrate_job_ids"]),
                        "operations": len(plan["migrate_operation_ids"]),
                        "quarantined_investigations": len(plan["quarantined_investigations"]),
                        "unlinked_anonymous_jobs_kept": plan["unlinked_anonymous_jobs_kept"],
                        "unlinked_anonymous_operations_kept": plan["unlinked_anonymous_operations_kept"],
                    },
                    "quarantined_modes": sorted({q["mode"] for q in plan["quarantined_investigations"]}),
                    "payload_sha256": pre_digest,
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                }
                _log.info("ownership_migration_dry_run", extra=result)
                return result

            if existing_meta is not None:
                prior_audit = _parse_audit_record(existing_meta["text_value"])
                if prior_audit["target_owner"].strip() != clean_owner:
                    raise OwnershipMigrationError(
                        f"Migration '{meta_key}' was already applied for a different target owner.",
                        exit_code=EXIT_ALREADY_APPLIED,
                        reason_code="target_owner_mismatch",
                    )
                if not plan["migrate_investigation_ids"] and not plan["migrate_job_ids"] and not plan["migrate_operation_ids"]:
                    return {
                        "action": "apply",
                        "outcome": "already_applied_noop",
                        "db_backend": db_backend,
                        "meta_key": meta_key,
                        "target_owner": clean_owner,
                        "payload_sha256": pre_digest,
                        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                    }
                raise OwnershipMigrationError(
                    f"Migration '{meta_key}' is already recorded in persistence_meta; refusing partial overwrite.",
                    exit_code=EXIT_ALREADY_APPLIED,
                    reason_code="already_applied",
                )

            inv_ids = plan["migrate_investigation_ids"]
            job_ids = plan["migrate_job_ids"]
            op_ids = plan["migrate_operation_ids"]

            upd_inv = _update_owner_by_ids(conn, "investigations", inv_ids, from_owner="anonymous", to_owner=clean_owner)
            upd_jobs = _update_owner_by_ids(conn, "jobs", job_ids, from_owner="anonymous", to_owner=clean_owner)
            upd_ops = _update_owner_by_ids(conn, "operations", op_ids, from_owner="anonymous", to_owner=clean_owner)

            post_digest = _payload_digest(conn)
            if post_digest != pre_digest:
                raise OwnershipMigrationError(
                    "Payload SHA-256 changed during ownership migration; aborting transaction.",
                    exit_code=EXIT_DB_ERROR,
                    reason_code="payload_digest_mismatch",
                )

            audit_doc = {
                "migration_id": meta_key,
                "target_owner": clean_owner,
                "allowed_modes": list(allowed_modes),
                "quarantined_modes_kept_anonymous": sorted({q["mode"] for q in plan["quarantined_investigations"]}),
                "quarantined_investigation_ids": [q["id"] for q in plan["quarantined_investigations"]],
                "migrated_investigation_ids": inv_ids,
                "migrated_job_ids": job_ids,
                "migrated_operation_ids": op_ids,
                "pre_payload_sha256": pre_digest,
                "post_payload_sha256": post_digest,
                "applied_at_utc": datetime.now(timezone.utc).isoformat(),
            }
            conn.execute(
                "INSERT INTO persistence_meta (key, int_value, text_value) VALUES (?, ?, ?)",
                (meta_key, len(inv_ids), json.dumps(audit_doc, sort_keys=True)),
            )

            result = {
                "action": "apply",
                "outcome": "migrated",
                "db_backend": db_backend,
                "meta_key": meta_key,
                "target_owner": clean_owner,
                "migrated_counts": {
                    "investigations": upd_inv,
                    "jobs": upd_jobs,
                    "operations": upd_ops,
                    "quarantined_investigations": len(plan["quarantined_investigations"]),
                },
                "quarantined_modes": audit_doc["quarantined_modes_kept_anonymous"],
                "payload_sha256": post_digest,
                "payload_unchanged": True,
                "timestamp_utc": audit_doc["applied_at_utc"],
            }
            _log.info("ownership_migration_succeeded", extra=result)
            return result
    except OwnershipMigrationError:
        raise
    except Exception as exc:  # noqa: BLE001
        safe_err = _db._redact_credentials(str(exc))
        raise OwnershipMigrationError(
            f"Database error during ownership migration: {safe_err}",
            exit_code=EXIT_DB_ERROR,
            reason_code="database_error",
        ) from None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.auth_ownership_migration",
        description="Safe, audited, reversible ownership migration for legacy 'anonymous' rows.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--dry-run", action="store_true", help="Report planned changes without writing (default).")
    mode_group.add_argument("--apply", action="store_true", help="Execute transactional ownership migration.")
    mode_group.add_argument("--rollback", action="store_true", help="Revert migrated rows using persistence_meta audit record.")
    parser.add_argument("--target-owner", default=None, help="Existing non-reserved username to receive valid legacy records.")
    parser.add_argument(
        "--modes",
        default=",".join(DEFAULT_VALID_MODES),
        help="Comma-separated investigation modes eligible for migration (others remain quarantined as 'anonymous').",
    )
    parser.add_argument(
        "--expect-backend",
        required=True,
        choices=("postgresql", "sqlite"),
        help="Expected database backend; aborts on mismatch.",
    )
    parser.add_argument(
        "--confirm-production",
        action="store_true",
        help="Required when APP_ENV=production; rejected otherwise.",
    )
    parser.add_argument("--meta-key", default=MIGRATION_META_KEY, help="Audit key in persistence_meta.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    action = "rollback" if args.rollback else ("apply" if args.apply else "dry-run")
    try:
        modes = _parse_modes(args.modes) if action != "rollback" else DEFAULT_VALID_MODES
        result = run_migration(
            action=action,
            target_owner=args.target_owner,
            allowed_modes=modes,
            confirm_production=bool(args.confirm_production),
            expect_backend=args.expect_backend,
            meta_key=args.meta_key,
        )
        print(json.dumps(result, sort_keys=True))
        return EXIT_OK
    except OwnershipMigrationError as exc:
        print(
            json.dumps(
                {"outcome": "refused" if exc.exit_code != EXIT_DB_ERROR else "failed", "reason_code": exc.reason_code, "detail": str(exc)},
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return exc.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
