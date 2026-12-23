"""Fail-closed CLI for auditing, applying, and rolling back anonymous-record ownership migration.

Reassigns valid legacy `'anonymous'` records (`investigations`, linked `jobs`, and linked
`operations`) to a single existing non-reserved user account without modifying `data_json`,
`created_at`, `mode`, `attribution_status`, `investigation_versions`, or
`investigation_operations`. Unknown/probe modes (such as `invalid_mode_x`) are quarantined
under `'anonymous'` (fail-closed `404` when `AUTH_ENABLED=true`).

Usage (always run `--dry-run` first in staging):

    python -m app.auth_ownership_migration --target-owner legacy-archive \\
      --expect-backend postgresql --confirm-production --dry-run

    python -m app.auth_ownership_migration --target-owner legacy-archive \\
      --expect-backend postgresql --confirm-production --apply

    python -m app.auth_ownership_migration --expect-backend postgresql \\
      --confirm-production --rollback
"""

from __future__ import annotations

import argparse
import hashlib
import json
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


def _in_placeholders(count: int) -> str:
    return ", ".join("?" for _ in range(count))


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


def _fetch_plan(conn: Any, *, target_owner: str, allowed_modes: tuple[str, ...]) -> dict[str, Any]:
    inv_rows = conn.execute(
        "SELECT id, mode FROM investigations WHERE owner = 'anonymous' ORDER BY id"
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
    if migrate_ids:
        ph = _in_placeholders(len(migrate_ids))
        job_rows = conn.execute(
            f"SELECT id FROM jobs WHERE owner = 'anonymous' AND result_investigation_id IN ({ph}) ORDER BY id",
            tuple(migrate_ids),
        ).fetchall()
        job_ids = [str(r["id"]) for r in job_rows]

        op_rows = conn.execute(
            f"SELECT id FROM operations WHERE owner = 'anonymous' AND result_investigation_id IN ({ph}) ORDER BY id",
            tuple(migrate_ids),
        ).fetchall()
        op_ids = [str(r["id"]) for r in op_rows]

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
        "migrate_job_ids": job_ids,
        "migrate_operation_ids": op_ids,
        "unlinked_anonymous_jobs_kept": int(orphan_jobs_row["cnt"]) if orphan_jobs_row else 0,
        "unlinked_anonymous_operations_kept": int(orphan_ops_row["cnt"]) if orphan_ops_row else 0,
        "idempotency_collisions": collisions,
    }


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
            if action == "rollback":
                meta_row = conn.execute(
                    "SELECT text_value FROM persistence_meta WHERE key = ?",
                    (meta_key,),
                ).fetchone()
                if meta_row is None or not meta_row["text_value"]:
                    raise OwnershipMigrationError(
                        f"No audit record '{meta_key}' found in persistence_meta; nothing to roll back.",
                        exit_code=EXIT_PRECONDITION_FAILED,
                        reason_code="migration_record_missing",
                    )
                audit = json.loads(meta_row["text_value"])
                rec_owner = str(audit["target_owner"])
                inv_ids = [str(x) for x in audit.get("migrated_investigation_ids") or []]
                job_ids = [str(x) for x in audit.get("migrated_job_ids") or []]
                op_ids = [str(x) for x in audit.get("migrated_operation_ids") or []]

                pre_digest = _payload_digest(conn)
                rb_inv = rb_jobs = rb_ops = 0
                if inv_ids:
                    ph = _in_placeholders(len(inv_ids))
                    rb_inv = conn.execute(
                        f"UPDATE investigations SET owner = 'anonymous' WHERE owner = ? AND id IN ({ph})",
                        (rec_owner, *inv_ids),
                    ).rowcount
                if job_ids:
                    ph = _in_placeholders(len(job_ids))
                    rb_jobs = conn.execute(
                        f"UPDATE jobs SET owner = 'anonymous' WHERE owner = ? AND id IN ({ph})",
                        (rec_owner, *job_ids),
                    ).rowcount
                if op_ids:
                    ph = _in_placeholders(len(op_ids))
                    rb_ops = conn.execute(
                        f"UPDATE operations SET owner = 'anonymous' WHERE owner = ? AND id IN ({ph})",
                        (rec_owner, *op_ids),
                    ).rowcount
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
                        "investigations": max(0, int(rb_inv)),
                        "jobs": max(0, int(rb_jobs)),
                        "operations": max(0, int(rb_ops)),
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
            user_row = conn.execute(
                "SELECT username FROM users WHERE username = ?",
                (clean_owner,),
            ).fetchone()
            if user_row is None:
                raise OwnershipMigrationError(
                    f"Target owner '{clean_owner}' does not exist in users table.",
                    exit_code=EXIT_PRECONDITION_FAILED,
                    reason_code="target_user_missing",
                )

            existing_meta = conn.execute(
                "SELECT int_value, text_value FROM persistence_meta WHERE key = ?",
                (meta_key,),
            ).fetchone()
            plan = _fetch_plan(conn, target_owner=clean_owner, allowed_modes=allowed_modes)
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

            upd_inv = upd_jobs = upd_ops = 0
            if inv_ids:
                ph = _in_placeholders(len(inv_ids))
                upd_inv = conn.execute(
                    f"UPDATE investigations SET owner = ? WHERE owner = 'anonymous' AND id IN ({ph})",
                    (clean_owner, *inv_ids),
                ).rowcount
            if job_ids:
                ph = _in_placeholders(len(job_ids))
                upd_jobs = conn.execute(
                    f"UPDATE jobs SET owner = ? WHERE owner = 'anonymous' AND id IN ({ph})",
                    (clean_owner, *job_ids),
                ).rowcount
            if op_ids:
                ph = _in_placeholders(len(op_ids))
                upd_ops = conn.execute(
                    f"UPDATE operations SET owner = ? WHERE owner = 'anonymous' AND id IN ({ph})",
                    (clean_owner, *op_ids),
                ).rowcount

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
                    "investigations": max(0, int(upd_inv)),
                    "jobs": max(0, int(upd_jobs)),
                    "operations": max(0, int(upd_ops)),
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
    except Exception as exc:  # noqa: BLE001 - top-level CLI boundary redacts DSNs/secrets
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
