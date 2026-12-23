"""Fail-closed operator CLI for one-time first-user account bootstrap (M14).

Production deployments run with `AUTH_ENABLED=true`, `AUTH_ALLOW_REGISTRATION=false`,
and demo user auto-seeding disabled (`app.auth.authenticate`). Run this CLI once
inside an authorized operator shell to create the initial account:

    python -m app.auth_bootstrap \
      --username <lowercase_username> \
      --confirm-production \
      --expect-backend postgresql

Passwords are accepted ONLY via interactive `getpass.getpass()` (double-confirmed,
TTY required) or `--password-stdin`. There is deliberately no `--password` flag.
This CLI never modifies `AUTH_OPERATOR_USERNAMES`, never runs `UPDATE`/`UPSERT`,
and never logs passwords, hashes, salts, DSNs, tokens, or secret keys.
"""

from __future__ import annotations

import argparse
import getpass
import hmac
import json
import re
import sys
from datetime import datetime, timezone
from typing import Any

from app import auth as auth_module
from app.config import INSECURE_DEFAULT_AUTH_SECRET_KEY, get_settings
from app.logging_config import get_logger
from app.persistence import db as _db

_log = get_logger("auth_bootstrap")

EXIT_OK = 0
EXIT_CONFIG_OR_INPUT = 1
EXIT_ALREADY_BOOTSTRAPPED = 2
EXIT_DUPLICATE_USER = 3
EXIT_DB_ERROR = 4

_USERNAME_RE = re.compile(r"^[a-z][a-z0-9._-]{2,63}$")
_MIN_PASSWORD_LEN = 16
_MAX_PASSWORD_LEN = 256
_MAX_STDIN_READ = 1025

_DENYLISTED_PASSWORDS = frozenset(
    {
        "demo1234",
        "password",
        "password12345678",
        "password123456789",
        "changeme",
        "changeme12345678",
        "admin",
        "admin123",
        "admin1234567890",
        "operator",
        "operator12345678",
        "secret",
        "letmein",
        "qwerty",
    }
)


class BootstrapError(Exception):
    """Typed CLI error carrying a deterministic exit code and safe reason code."""

    def __init__(self, message: str, *, exit_code: int, reason_code: str) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.reason_code = reason_code


def _resolved_db_backend(settings: Any) -> str:
    url = (settings.database_url or "").strip().lower()
    if url.startswith(("postgres://", "postgresql://")):
        return "postgresql"
    return "sqlite"


def _emit_audit(
    *,
    level: str,
    event: str,
    outcome: str,
    reason_code: str,
    username: str | None = None,
    effective_role: str | None = None,
    db_backend: str | None = None,
    allow_additional_user: bool = False,
) -> dict[str, Any]:
    """Emit a strictly allow-listed, secret-free audit record."""
    record: dict[str, Any] = {
        "username": username,
        "effective_role": effective_role,
        "db_backend": db_backend,
        "allow_additional_user": bool(allow_additional_user),
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "outcome": outcome,
        "reason_code": reason_code,
    }
    log_fn = getattr(_log, level, _log.info)
    log_fn(event, extra=record)
    return record


def validate_username(username: str) -> str:
    """Validate canonical lowercase ASCII username without silently trimming."""
    if not isinstance(username, str) or not _USERNAME_RE.fullmatch(username):
        raise BootstrapError(
            "Username must match ^[a-z][a-z0-9._-]{2,63}$ (lowercase ASCII, no whitespace).",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="invalid_username",
        )
    if auth_module.is_reserved_username(username):
        raise BootstrapError(
            f"Username '{username}' is reserved and cannot be bootstrapped.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="reserved_username",
        )
    return username


def validate_password(password: str, username: str) -> None:
    """Enforce production bootstrap password policy without exposing the value."""
    if not isinstance(password, str) or len(password) < _MIN_PASSWORD_LEN:
        raise BootstrapError(
            f"Password must be at least {_MIN_PASSWORD_LEN} characters.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="password_too_short",
        )
    if len(password) > _MAX_PASSWORD_LEN:
        raise BootstrapError(
            f"Password must not exceed {_MAX_PASSWORD_LEN} characters.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="password_too_long",
        )
    if not password.strip() or password != password.strip():
        raise BootstrapError(
            "Password must not be blank or have leading/trailing whitespace.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="password_invalid_whitespace",
        )
    if len(set(password)) == 1:
        raise BootstrapError(
            "Password must not consist of a single repeated character.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="password_low_entropy",
        )
    lowered = password.lower()
    if username.lower() in lowered:
        raise BootstrapError(
            "Password must not equal or contain the username.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="password_contains_username",
        )
    if lowered in _DENYLISTED_PASSWORDS:
        raise BootstrapError(
            "Password matches a disallowed default or common value.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="password_denylisted",
        )


def validate_environment(
    *,
    settings: Any,
    confirm_production: bool,
    expect_backend: str,
) -> str:
    """Fail-closed preflight verification before reading passwords or opening the DB."""
    if not settings.database_enabled:
        raise BootstrapError(
            "DATABASE_ENABLED is false; refusing account bootstrap.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="database_disabled",
        )
    is_prod = str(settings.app_env).strip().lower() == "production"
    if is_prod and not confirm_production:
        raise BootstrapError(
            "APP_ENV=production requires explicit --confirm-production flag.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="missing_production_confirmation",
        )
    if not is_prod and confirm_production:
        raise BootstrapError(
            "--confirm-production was passed, but APP_ENV is not 'production'.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="unexpected_production_confirmation",
        )
    actual_backend = _resolved_db_backend(settings)
    if expect_backend != actual_backend:
        raise BootstrapError(
            f"Expected database backend '{expect_backend}', but resolved '{actual_backend}'.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="backend_mismatch",
        )
    if not settings.auth_enabled:
        raise BootstrapError(
            "AUTH_ENABLED must be true before bootstrapping an account.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="auth_disabled",
        )
    secret = settings.auth_secret_key
    if (
        not isinstance(secret, str)
        or not secret.strip()
        or secret == INSECURE_DEFAULT_AUTH_SECRET_KEY
        or len(secret.strip()) < 16
    ):
        raise BootstrapError(
            "AUTH_SECRET_KEY must be set to a strong non-default value (>=16 chars).",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="weak_or_missing_auth_secret",
        )
    if is_prod and settings.auth_allow_registration:
        raise BootstrapError(
            "AUTH_ALLOW_REGISTRATION must be false in production before bootstrap.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="registration_enabled_in_production",
        )
    return actual_backend


def _read_password(*, password_stdin: bool) -> str:
    if password_stdin:
        raw = sys.stdin.readline(_MAX_STDIN_READ)
        if not raw:
            raise BootstrapError(
                "No password received on stdin.",
                exit_code=EXIT_CONFIG_OR_INPUT,
                reason_code="password_stdin_empty",
            )
        if len(raw) >= _MAX_STDIN_READ and not raw.endswith("\n"):
            raise BootstrapError(
                "Stdin password input exceeded maximum allowed length.",
                exit_code=EXIT_CONFIG_OR_INPUT,
                reason_code="password_too_long",
            )
        return raw.rstrip("\r\n")

    if not sys.stdin.isatty():
        raise BootstrapError(
            "Interactive password prompt requires a TTY; use --password-stdin for piped input.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="non_interactive_stdin",
        )
    first = getpass.getpass("New account password: ")
    second = getpass.getpass("Confirm password: ")
    if not hmac.compare_digest(first.encode("utf-8"), second.encode("utf-8")):
        raise BootstrapError(
            "Password confirmation did not match.",
            exit_code=EXIT_CONFIG_OR_INPUT,
            reason_code="password_mismatch",
        )
    del second
    return first


def bootstrap_first_user(
    *,
    username: str,
    password: str,
    confirm_production: bool,
    expect_backend: str,
    allow_additional_user: bool = False,
) -> dict[str, Any]:
    """Create a single user row transactionally using pure INSERT only."""
    settings = get_settings()
    db_backend: str | None = None
    clean_user: str | None = None
    effective_role: str | None = None

    try:
        db_backend = validate_environment(
            settings=settings,
            confirm_production=confirm_production,
            expect_backend=expect_backend,
        )
        clean_user = validate_username(username)
        effective_role = (
            "operator" if auth_module.is_configured_operator(clean_user) else "user"
        )
        validate_password(password, clean_user)

        # Compute PBKDF2-HMAC-SHA256 hash outside the DB transaction to minimize lock duration.
        password_hash, salt = auth_module.hash_new_password(password)
        del password
        created_at = datetime.now(timezone.utc).isoformat()

        with _db._connect() as conn:
            count_row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
            existing_count = int(count_row["cnt"]) if count_row is not None else 0
            if existing_count > 0 and not allow_additional_user:
                raise BootstrapError(
                    "Users table is already populated; pass --allow-additional-user to add another account.",
                    exit_code=EXIT_ALREADY_BOOTSTRAPPED,
                    reason_code="users_table_non_empty",
                )
            dup_row = conn.execute(
                "SELECT username FROM users WHERE LOWER(username) = LOWER(?)",
                (clean_user,),
            ).fetchone()
            if dup_row is not None:
                raise BootstrapError(
                    f"An account matching '{clean_user}' (case-insensitive) already exists; refusing overwrite.",
                    exit_code=EXIT_DUPLICATE_USER,
                    reason_code="duplicate_username",
                )
            try:
                conn.execute(
                    "INSERT INTO users (username, password_hash, salt, created_at) VALUES (?, ?, ?, ?)",
                    (clean_user, password_hash, salt, created_at),
                )
            except Exception as exc:
                if any(
                    cls.__name__ in ("IntegrityError", "UniqueViolation")
                    for cls in type(exc).__mro__
                ):
                    raise BootstrapError(
                        f"Username '{clean_user}' already exists; refusing overwrite.",
                        exit_code=EXIT_DUPLICATE_USER,
                        reason_code="duplicate_username_race",
                    ) from None
                raise

        return _emit_audit(
            level="info",
            event="auth_bootstrap_succeeded",
            outcome="created",
            reason_code="ok",
            username=clean_user,
            effective_role=effective_role,
            db_backend=db_backend,
            allow_additional_user=allow_additional_user,
        )
    except BootstrapError as exc:
        _emit_audit(
            level="warning",
            event="auth_bootstrap_refused",
            outcome="refused",
            reason_code=exc.reason_code,
            username=clean_user,
            effective_role=effective_role,
            db_backend=db_backend,
            allow_additional_user=allow_additional_user,
        )
        raise
    except Exception as exc:  # noqa: BLE001 - top-level CLI boundary must redact driver errors and audit
        safe_err = _db._redact_credentials(str(exc))
        _emit_audit(
            level="error",
            event="auth_bootstrap_failed",
            outcome="failed",
            reason_code="database_error",
            username=clean_user,
            effective_role=effective_role,
            db_backend=db_backend,
            allow_additional_user=allow_additional_user,
        )
        raise BootstrapError(
            f"Database error during account bootstrap: {safe_err}",
            exit_code=EXIT_DB_ERROR,
            reason_code="database_error",
        ) from None


class _RedactingArgumentParser(argparse.ArgumentParser):
    """Prevents argparse from echoing argument values, which may be a mistyped password."""

    def error(self, message: str) -> None:
        # Allow-list: this is the only argparse message that names options but never values.
        if message.startswith("the following arguments are required"):
            safe_msg = message
        else:
            safe_msg = (
                "Invalid command-line arguments. Passwords must never be passed "
                "as CLI arguments; use interactive getpass or --password-stdin."
            )
        self.print_usage(sys.stderr)
        self.exit(EXIT_CONFIG_OR_INPUT, f"{self.prog}: error: {safe_msg}\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = _RedactingArgumentParser(
        prog="python -m app.auth_bootstrap",
        description="Fail-closed one-time first-user account bootstrap CLI (M14).",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--username",
        required=True,
        help="Canonical lowercase ASCII username (^[a-z][a-z0-9._-]{2,63}$).",
    )
    parser.add_argument(
        "--confirm-production",
        action="store_true",
        help="Required when APP_ENV=production; rejected otherwise.",
    )
    parser.add_argument(
        "--expect-backend",
        required=True,
        choices=("postgresql", "sqlite"),
        help="Expected database backend; aborts on mismatch.",
    )
    parser.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read password from a single line on stdin instead of interactive getpass.",
    )
    parser.add_argument(
        "--allow-additional-user",
        action="store_true",
        help="Permit creation when the users table is already non-empty (still refuses duplicates).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_CONFIG_OR_INPUT

    settings = get_settings()
    try:
        # Validate environment and username BEFORE prompting for password so bad runs fail fast.
        db_backend = validate_environment(
            settings=settings,
            confirm_production=bool(args.confirm_production),
            expect_backend=args.expect_backend,
        )
        clean_user = validate_username(args.username)
        password = _read_password(password_stdin=bool(args.password_stdin))
        result = bootstrap_first_user(
            username=clean_user,
            password=password,
            confirm_production=bool(args.confirm_production),
            expect_backend=db_backend,
            allow_additional_user=bool(args.allow_additional_user),
        )
        print(json.dumps(result, sort_keys=True))
        return EXIT_OK
    except BootstrapError as exc:
        print(
            json.dumps(
                {
                    "outcome": "refused"
                    if exc.exit_code != EXIT_DB_ERROR
                    else "failed",
                    "reason_code": exc.reason_code,
                    "detail": str(exc),
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return exc.exit_code


if __name__ == "__main__":
    sys.exit(main())
