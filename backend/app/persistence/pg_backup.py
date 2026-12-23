"""Encrypted, verified, off-instance PostgreSQL backup & restore CLI.

Never passes database URLs, passwords, or encryption passphrases on command-line
arguments — reads `DATABASE_URL` (or standard `PGHOST`/`PGDATABASE`/`PGUSER`/
`PGPASSWORD`) and optional `BACKUP_ENCRYPTION_PASSPHRASE` strictly from environment
variables, and passes credentials to `pg_dump` / `pg_restore` / `openssl` via child
process environment only.

Subcommands:
    python -m app.persistence.pg_backup backup --dest <OFF_INSTANCE_DIR> [--keep 14] [--encrypt]
    python -m app.persistence.pg_backup restore --file <BACKUP_FILE> [--decrypt] [--verify-sha256 <FILE>]
    python -m app.persistence.pg_backup verify --file <BACKUP_FILE> [--decrypt] [--sha256-file <FILE>]
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]


class PgBackupError(RuntimeError):
    """Fail-closed PostgreSQL backup/restore error (never contains credentials)."""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _redact_url_error(text: str) -> str:
    if not text:
        return ""
    for env_name in ("DATABASE_URL", "RESTORE_DATABASE_URL", "PGPASSWORD", "BACKUP_ENCRYPTION_PASSPHRASE"):
        val = os.environ.get(env_name)
        if val and len(val) >= 4:
            text = text.replace(val, "[REDACTED]")
    return text.strip()


def _pg_env_from_url(db_url: str, *, base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Convert a postgres:// or postgresql:// URL into PG* env vars without exposing secrets in argv."""
    parsed = urllib.parse.urlparse(db_url)
    if parsed.scheme not in ("postgres", "postgresql"):
        raise PgBackupError("Expected a postgres:// or postgresql:// connection URL.")
    db_name = (parsed.path or "").lstrip("/")
    if not parsed.hostname or not db_name:
        raise PgBackupError("PostgreSQL connection URL must include hostname and database name.")

    env = dict(os.environ if base_env is None else base_env)
    # Strip raw URL variables so libpq uses explicit PG* settings cleanly
    env.pop("DATABASE_URL", None)
    env["PGHOST"] = parsed.hostname
    env["PGPORT"] = str(parsed.port or 5432)
    env["PGDATABASE"] = urllib.parse.unquote(db_name)
    if parsed.username:
        env["PGUSER"] = urllib.parse.unquote(parsed.username)
    if parsed.password is not None:
        env["PGPASSWORD"] = urllib.parse.unquote(parsed.password)
    qs = urllib.parse.parse_qs(parsed.query)
    if "sslmode" in qs and qs["sslmode"]:
        env["PGSSLMODE"] = qs["sslmode"][0]
    env["PGCONNECT_TIMEOUT"] = env.get("PGCONNECT_TIMEOUT", "10")
    return env


def _resolve_tool(name: str, explicit_bin_dir: str | None = None) -> str:
    if explicit_bin_dir:
        for candidate in (Path(explicit_bin_dir) / name, Path(explicit_bin_dir) / f"{name}.exe"):
            if candidate.is_file():
                return str(candidate)
    found = shutil.which(name)
    if found:
        return found
    raise PgBackupError(f"Required executable '{name}' not found on PATH (or --pg-bin-dir).")


def _validate_off_instance_dest(dest_dir: Path, *, allow_local_dir: bool) -> Path:
    resolved = dest_dir.resolve()
    if not allow_local_dir:
        try:
            resolved.relative_to(REPO_ROOT.resolve())
            raise PgBackupError(
                "Refusing to write PostgreSQL backup inside the repository working tree. "
                "Specify an off-instance destination or pass --allow-local-staging explicitly."
            )
        except ValueError:
            pass
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def _notify_webhook(webhook_url: str | None, payload: dict[str, Any]) -> None:
    if not webhook_url or not webhook_url.startswith("https://"):
        return
    try:
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        req = urllib.request.Request(
            webhook_url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10):
            pass
    except Exception:
        # Notification failures must never print webhook URLs/tokens or hide original error
        pass


def _encrypt_file(src: Path, dst: Path, *, passphrase_env: str = "BACKUP_ENCRYPTION_PASSPHRASE") -> None:
    if not os.environ.get(passphrase_env):
        raise PgBackupError(f"Encryption requested, but environment variable {passphrase_env} is not set.")
    openssl = _resolve_tool("openssl")
    res = subprocess.run(
        [
            openssl, "enc", "-aes-256-cbc", "-salt", "-pbkdf2", "-iter", "200000",
            "-in", str(src),
            "-out", str(dst),
            "-pass", f"env:{passphrase_env}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise PgBackupError(f"openssl encryption failed ({res.returncode}): {_redact_url_error(res.stderr)}")


def _decrypt_file(src: Path, dst: Path, *, passphrase_env: str = "BACKUP_ENCRYPTION_PASSPHRASE") -> None:
    if not os.environ.get(passphrase_env):
        raise PgBackupError(f"Decryption requested, but environment variable {passphrase_env} is not set.")
    openssl = _resolve_tool("openssl")
    res = subprocess.run(
        [
            openssl, "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000",
            "-in", str(src),
            "-out", str(dst),
            "-pass", f"env:{passphrase_env}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise PgBackupError(f"openssl decryption failed ({res.returncode}): {_redact_url_error(res.stderr)}")


def _verify_sha256_sidecar(target: Path, sha256_file: Path) -> str:
    if not sha256_file.is_file():
        raise PgBackupError(f"Checksum file not found: {sha256_file}")
    line = sha256_file.read_text(encoding="utf-8").strip().splitlines()[0]
    expected = line.split()[0].lower()
    actual = _sha256_file(target).lower()
    if len(expected) != 64 or expected != actual:
        raise PgBackupError("Backup SHA-256 checksum mismatch; refusing to verify or restore.")
    return actual


def _verify_dump_toc(dump_path: Path, *, pg_bin_dir: str | None = None) -> int:
    pg_restore = _resolve_tool("pg_restore", pg_bin_dir)
    res = subprocess.run(
        [pg_restore, "--list", str(dump_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise PgBackupError(f"pg_restore --list integrity check failed: {_redact_url_error(res.stderr)}")
    toc_lines = [ln for ln in res.stdout.splitlines() if ln.strip() and not ln.strip().startswith(";")]
    if not toc_lines:
        raise PgBackupError("pg_restore --list produced an empty archive table of contents.")
    return len(toc_lines)


def _prune_old_backups(dest_dir: Path, keep: int) -> list[str]:
    if keep <= 0:
        return []
    files = sorted(
        (Path(p) for p in glob.glob(str(dest_dir / "mpi_pg_*.dump*")) if not p.endswith((".sha256", ".meta.json"))),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    removed: list[str] = []
    for old in files[keep:]:
        for suffix in ("", ".sha256", ".meta.json"):
            cand = Path(str(old) + suffix)
            if cand.exists():
                cand.unlink()
        removed.append(old.name)
    return removed


def create_backup(
    *,
    dest_dir: Path,
    db_url: str,
    keep: int = 14,
    encrypt: bool = False,
    allow_local_staging: bool = False,
    pg_bin_dir: str | None = None,
    webhook_url: str | None = None,
) -> dict[str, Any]:
    out_dir = _validate_off_instance_dest(dest_dir, allow_local_dir=allow_local_staging)
    pg_dump = _resolve_tool("pg_dump", pg_bin_dir)
    env = _pg_env_from_url(db_url)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    try:
        with tempfile.TemporaryDirectory(prefix="mpi_pg_bak_") as td:
            raw_dump = Path(td) / f"mpi_pg_{stamp}.dump"
            res = subprocess.run(
                [pg_dump, "--format=custom", "--no-owner", "--no-acl", "--file", str(raw_dump)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                raise PgBackupError(f"pg_dump failed ({res.returncode}): {_redact_url_error(res.stderr)}")

            toc_entries = _verify_dump_toc(raw_dump, pg_bin_dir=pg_bin_dir)

            if encrypt:
                final_name = f"mpi_pg_{stamp}.dump.enc"
                tmp_final = Path(td) / final_name
                _encrypt_file(raw_dump, tmp_final)
            else:
                final_name = f"mpi_pg_{stamp}.dump"
                tmp_final = raw_dump

            final_path = out_dir / final_name
            tmp_dest = out_dir / f".{final_name}.tmp"
            shutil.copy2(tmp_final, tmp_dest)
            os.replace(tmp_dest, final_path)

            digest = _sha256_file(final_path)
            sha_path = Path(str(final_path) + ".sha256")
            sha_path.write_text(f"{digest}  {final_path.name}\n", encoding="utf-8")

            meta = {
                "filename": final_path.name,
                "size_bytes": final_path.stat().st_size,
                "sha256": digest,
                "encrypted": bool(encrypt),
                "toc_entries": toc_entries,
                "created_at_utc": datetime.now(timezone.utc).isoformat(),
                "database_name": env.get("PGDATABASE"),
            }
            Path(str(final_path) + ".meta.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")

            pruned = _prune_old_backups(out_dir, keep)
            meta["pruned"] = pruned
            meta["outcome"] = "backup_verified"
            return meta
    except Exception as exc:
        safe_msg = _redact_url_error(str(exc))
        _notify_webhook(
            webhook_url,
            {
                "event": "postgres_backup_failed",
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "error": safe_msg[:300],
            },
        )
        raise PgBackupError(safe_msg) from None


def verify_backup_file(
    *,
    backup_file: Path,
    decrypt: bool = False,
    sha256_file: Path | None = None,
    pg_bin_dir: str | None = None,
) -> dict[str, Any]:
    if not backup_file.is_file():
        raise PgBackupError(f"Backup file not found: {backup_file}")
    sidecar = sha256_file or Path(str(backup_file) + ".sha256")
    digest = _verify_sha256_sidecar(backup_file, sidecar) if sidecar.is_file() else _sha256_file(backup_file)

    with tempfile.TemporaryDirectory(prefix="mpi_pg_ver_") as td:
        if decrypt:
            plain = Path(td) / "plain.dump"
            _decrypt_file(backup_file, plain)
            toc_entries = _verify_dump_toc(plain, pg_bin_dir=pg_bin_dir)
        else:
            toc_entries = _verify_dump_toc(backup_file, pg_bin_dir=pg_bin_dir)

    return {
        "outcome": "verified",
        "filename": backup_file.name,
        "sha256": digest,
        "sha256_sidecar_checked": sidecar.is_file(),
        "encrypted": bool(decrypt),
        "toc_entries": toc_entries,
    }


def restore_backup(
    *,
    backup_file: Path,
    target_db_url: str,
    decrypt: bool = False,
    sha256_file: Path | None = None,
    force_clean: bool = False,
    pg_bin_dir: str | None = None,
) -> dict[str, Any]:
    if not backup_file.is_file():
        raise PgBackupError(f"Backup file not found: {backup_file}")
    sidecar = sha256_file or Path(str(backup_file) + ".sha256")
    if sidecar.is_file():
        digest = _verify_sha256_sidecar(backup_file, sidecar)
    else:
        digest = _sha256_file(backup_file)

    env = _pg_env_from_url(target_db_url)
    psql = _resolve_tool("psql", pg_bin_dir)
    pg_restore = _resolve_tool("pg_restore", pg_bin_dir)

    if not force_clean:
        check = subprocess.run(
            [psql, "-Atc", "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = 'public';"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if check.returncode != 0:
            raise PgBackupError(f"Target database inspection failed: {_redact_url_error(check.stderr)}")
        existing_tables = int((check.stdout or "0").strip() or "0")
        if existing_tables > 0:
            raise PgBackupError(
                f"Refusing restore into non-empty target database ({existing_tables} tables present). "
                "Use an empty isolated database or pass --force-clean explicitly."
            )

    with tempfile.TemporaryDirectory(prefix="mpi_pg_rst_") as td:
        plain = Path(td) / "restore.dump"
        if decrypt:
            _decrypt_file(backup_file, plain)
        else:
            shutil.copy2(backup_file, plain)
        toc_entries = _verify_dump_toc(plain, pg_bin_dir=pg_bin_dir)

        cmd = [pg_restore, "--no-owner", "--no-acl", "--exit-on-error", "--dbname", env["PGDATABASE"]]
        if force_clean:
            cmd.insert(1, "--clean")
            cmd.insert(2, "--if-exists")
        cmd.append(str(plain))

        res = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            raise PgBackupError(f"pg_restore failed ({res.returncode}): {_redact_url_error(res.stderr)}")

    cnt_res = subprocess.run(
        [
            psql,
            "-Atc",
            (
                "SELECT table_name || '=' || "
                "(xpath('/row/cnt/text()', query_to_xml(format('SELECT count(*) AS cnt FROM %I.%I', table_schema, table_name), false, true, '')))[1]::text "
                "FROM information_schema.tables WHERE table_schema = 'public' ORDER BY table_name;"
            ),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    table_counts: dict[str, int] = {}
    if cnt_res.returncode == 0:
        for line in cnt_res.stdout.splitlines():
            if "=" in line:
                t, n = line.split("=", 1)
                table_counts[t.strip()] = int(n.strip())

    return {
        "outcome": "restored",
        "filename": backup_file.name,
        "sha256": digest,
        "toc_entries": toc_entries,
        "target_database": env["PGDATABASE"],
        "table_counts": table_counts,
        "restored_at_utc": datetime.now(timezone.utc).isoformat(),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.persistence.pg_backup",
        description="Encrypted, verified, off-instance PostgreSQL backup & restore CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_bak = sub.add_parser("backup", help="Create & verify a custom-format PostgreSQL backup.")
    p_bak.add_argument("--dest", required=True, help="Off-instance destination directory.")
    p_bak.add_argument("--keep", type=int, default=14, help="Verified backup retention count.")
    p_bak.add_argument("--encrypt", action="store_true", help="AES-256-CBC (PBKDF2) encrypt using BACKUP_ENCRYPTION_PASSPHRASE env var.")
    p_bak.add_argument("--allow-local-staging", action="store_true", help="Permit writing inside repo directory for local staging/testing.")
    p_bak.add_argument("--pg-bin-dir", default=None, help="Optional directory containing pg_dump/pg_restore/psql.")

    p_ver = sub.add_parser("verify", help="Verify checksum and pg_restore --list TOC without restoring.")
    p_ver.add_argument("--file", required=True, help="Backup file path.")
    p_ver.add_argument("--decrypt", action="store_true", help="Decrypt before TOC verification.")
    p_ver.add_argument("--sha256-file", default=None, help="Optional checksum sidecar path.")
    p_ver.add_argument("--pg-bin-dir", default=None, help="Optional directory containing pg_restore.")

    p_rst = sub.add_parser("restore", help="Restore a verified backup into an empty target PostgreSQL DB.")
    p_rst.add_argument("--file", required=True, help="Backup file path.")
    p_rst.add_argument("--decrypt", action="store_true", help="Decrypt before restore.")
    p_rst.add_argument("--sha256-file", default=None, help="Optional checksum sidecar path.")
    p_rst.add_argument("--force-clean", action="store_true", help="Pass --clean --if-exists for non-empty target DB.")
    p_rst.add_argument("--pg-bin-dir", default=None, help="Optional directory containing pg_restore/psql.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "backup":
            db_url = os.environ.get("DATABASE_URL", "")
            if not db_url:
                raise PgBackupError("DATABASE_URL environment variable is required.")
            result = create_backup(
                dest_dir=Path(args.dest),
                db_url=db_url,
                keep=args.keep,
                encrypt=bool(args.encrypt),
                allow_local_staging=bool(args.allow_local_staging),
                pg_bin_dir=args.pg_bin_dir,
                webhook_url=os.environ.get("BACKUP_ALERT_WEBHOOK_URL"),
            )
        elif args.command == "verify":
            result = verify_backup_file(
                backup_file=Path(args.file),
                decrypt=bool(args.decrypt),
                sha256_file=Path(args.sha256_file) if args.sha256_file else None,
                pg_bin_dir=args.pg_bin_dir,
            )
        else:
            target_url = os.environ.get("RESTORE_DATABASE_URL", "")
            if not target_url:
                raise PgBackupError("RESTORE_DATABASE_URL environment variable is required (refuses DATABASE_URL by default).")
            result = restore_backup(
                backup_file=Path(args.file),
                target_db_url=target_url,
                decrypt=bool(args.decrypt),
                sha256_file=Path(args.sha256_file) if args.sha256_file else None,
                force_clean=bool(args.force_clean),
                pg_bin_dir=args.pg_bin_dir,
            )
        print(json.dumps(result, sort_keys=True))
        return 0
    except PgBackupError as exc:
        print(json.dumps({"outcome": "failed", "detail": _redact_url_error(str(exc))}, sort_keys=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
