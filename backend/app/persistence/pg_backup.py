"""Authenticated-encrypted (Encrypt-then-MAC), verified, off-instance PostgreSQL backup & restore CLI.

Never passes database URLs, passwords, or encryption passphrases on command-line
arguments — reads `DATABASE_URL` / `RESTORE_DATABASE_URL` and optional
`BACKUP_ENCRYPTION_PASSPHRASE` strictly from environment variables.

Authenticated encryption envelope (`MPIENC01`):
    b"MPIENC01" (8B) | mac_salt (16B) | hmac_sha256 (32B) | openssl_aes256_cbc_ciphertext
    - MAC subkey derived independently via PBKDF2-HMAC-SHA256(passphrase, b"mpi-backup-mac-v1:" + mac_salt, 200_000).
    - Ciphertext generated via `openssl enc -aes-256-cbc -salt -pbkdf2 -iter 200000 -pass env:<env>`.
    - MAC verified via `hmac.compare_digest` BEFORE decryption so any tampering,
      bit-flip, truncation, or wrong passphrase fails closed immediately.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import hmac
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

REPO_ROOT = Path(__file__).resolve().parents[3]
_ENVELOPE_MAGIC = b"MPIENC01"
_SALT_LEN = 16
_MAC_LEN = 32
_HEADER_LEN = len(_ENVELOPE_MAGIC) + _SALT_LEN + _MAC_LEN
_PBKDF2_ITERS = 200_000
_MAC_DOMAIN = b"mpi-backup-mac-v1:"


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


def _normalize_db_identity(db_url: str) -> tuple[str, int, str]:
    parsed = urllib.parse.urlparse(db_url)
    host = (parsed.hostname or "").lower()
    port = int(parsed.port or 5432)
    db_name = urllib.parse.unquote((parsed.path or "").lstrip("/"))
    return (host, port, db_name)


def _pg_env_from_url(db_url: str, *, base_env: dict[str, str] | None = None) -> dict[str, str]:
    parsed = urllib.parse.urlparse(db_url)
    if parsed.scheme not in ("postgres", "postgresql"):
        raise PgBackupError("Expected a postgres:// or postgresql:// connection URL.")
    db_name = (parsed.path or "").lstrip("/")
    if not parsed.hostname or not db_name:
        raise PgBackupError("PostgreSQL connection URL must include hostname and database name.")

    env = dict(os.environ if base_env is None else base_env)
    env.pop("DATABASE_URL", None)
    env.pop("RESTORE_DATABASE_URL", None)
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


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


@contextmanager
def _dir_lock(dest_dir: Path) -> Iterator[None]:
    lock_path = dest_dir / ".mpi_pg_backup.lock"
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise PgBackupError("Another backup/prune operation holds the destination lock; aborting to avoid artifact corruption.") from None
    try:
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        os.close(fd)
        yield
    finally:
        lock_path.unlink(missing_ok=True)


def _derive_mac_key(passphrase: str, mac_salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac(
        "sha256",
        passphrase.encode("utf-8"),
        _MAC_DOMAIN + mac_salt,
        _PBKDF2_ITERS,
        dklen=32,
    )


def _compute_stream_mac(mac_key: bytes, magic_and_salt: bytes, ct_path: Path) -> bytes:
    mac = hmac.new(mac_key, digestmod=hashlib.sha256)
    mac.update(magic_and_salt)
    with ct_path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            mac.update(chunk)
    return mac.digest()


def _encrypt_file(src: Path, dst: Path, *, passphrase_env: str = "BACKUP_ENCRYPTION_PASSPHRASE") -> None:
    passphrase = os.environ.get(passphrase_env)
    if not passphrase or len(passphrase) < 16:
        raise PgBackupError(f"Encryption requires {passphrase_env} to be set (>=16 chars).")
    openssl = _resolve_tool("openssl")
    with tempfile.TemporaryDirectory(prefix="mpi_enc_") as td:
        ct_path = Path(td) / "ct.bin"
        res = subprocess.run(
            [
                openssl, "enc", "-aes-256-cbc", "-salt", "-pbkdf2", "-iter", str(_PBKDF2_ITERS),
                "-in", str(src),
                "-out", str(ct_path),
                "-pass", f"env:{passphrase_env}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise PgBackupError(f"openssl encryption failed ({res.returncode}): {_redact_url_error(res.stderr)}")
        mac_salt = os.urandom(_SALT_LEN)
        mac_key = _derive_mac_key(passphrase, mac_salt)
        tag = _compute_stream_mac(mac_key, _ENVELOPE_MAGIC + mac_salt, ct_path)
        with dst.open("wb") as out, ct_path.open("rb") as ct_in:
            out.write(_ENVELOPE_MAGIC)
            out.write(mac_salt)
            out.write(tag)
            shutil.copyfileobj(ct_in, out, length=1024 * 1024)


def _decrypt_file(src: Path, dst: Path, *, passphrase_env: str = "BACKUP_ENCRYPTION_PASSPHRASE") -> None:
    passphrase = os.environ.get(passphrase_env)
    if not passphrase:
        raise PgBackupError(f"Decryption requested, but environment variable {passphrase_env} is not set.")
    openssl = _resolve_tool("openssl")

    with src.open("rb") as f:
        header = f.read(_HEADER_LEN)
    if len(header) < _HEADER_LEN or not header.startswith(_ENVELOPE_MAGIC):
        raise PgBackupError("Encrypted backup header invalid or unauthenticated legacy format rejected (expected MPIENC01).")

    mac_salt = header[len(_ENVELOPE_MAGIC):len(_ENVELOPE_MAGIC) + _SALT_LEN]
    expected_tag = header[len(_ENVELOPE_MAGIC) + _SALT_LEN:_HEADER_LEN]
    mac_key = _derive_mac_key(passphrase, mac_salt)

    with tempfile.TemporaryDirectory(prefix="mpi_dec_") as td:
        ct_path = Path(td) / "ct.bin"
        mac = hmac.new(mac_key, digestmod=hashlib.sha256)
        mac.update(_ENVELOPE_MAGIC + mac_salt)
        with src.open("rb") as fin, ct_path.open("wb") as ct_out:
            fin.seek(_HEADER_LEN)
            for chunk in iter(lambda: fin.read(1024 * 1024), b""):
                mac.update(chunk)
                ct_out.write(chunk)
        actual_tag = mac.digest()
        if not hmac.compare_digest(actual_tag, expected_tag):
            raise PgBackupError("Backup authentication MAC verification failed; archive tampered or wrong passphrase.")

        res = subprocess.run(
            [
                openssl, "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", str(_PBKDF2_ITERS),
                "-in", str(ct_path),
                "-out", str(dst),
                "-pass", f"env:{passphrase_env}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise PgBackupError(f"openssl decryption failed ({res.returncode}): {_redact_url_error(res.stderr)}")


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
    except Exception as exc:  # the backup itself is unaffected; the address may hold a secret, so it is not printed
        print(f"WARNING: the backup notification was not delivered ({type(exc).__name__}).", file=sys.stderr)


def _verify_sha256_sidecar(target: Path, sha256_file: Path, *, allow_missing: bool = False) -> tuple[str, bool]:
    if not sha256_file.is_file():
        if allow_missing:
            return _sha256_file(target).lower(), False
        raise PgBackupError(
            f"Checksum sidecar not found ({sha256_file.name}); refusing unverified archive "
            "(pass --allow-missing-sha256 only if you verify integrity externally)."
        )
    lines = sha256_file.read_text(encoding="utf-8").strip().splitlines()
    if not lines:
        raise PgBackupError("Checksum sidecar is empty.")
    expected = lines[0].split()[0].lower()
    actual = _sha256_file(target).lower()
    if len(expected) != 64 or not hmac.compare_digest(expected, actual):
        raise PgBackupError("Backup SHA-256 checksum mismatch; refusing to verify or restore.")
    return actual, True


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
    candidates = []
    for p_str in glob.glob(str(dest_dir / "mpi_pg_*.dump*")):
        p = Path(p_str)
        if p.name.endswith((".dump", ".dump.enc")) and p.is_file() and not p.is_symlink():
            candidates.append(p)
    files = sorted(candidates, key=lambda p: p.name, reverse=True)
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
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ") + "_" + secrets.token_hex(4)

    try:
        with _dir_lock(out_dir), tempfile.TemporaryDirectory(prefix="mpi_pg_bak_") as td:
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
            tmp_dest = out_dir / f".{final_name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
            try:
                shutil.copy2(tmp_final, tmp_dest)
                os.replace(tmp_dest, final_path)
            finally:
                if tmp_dest.exists():
                    tmp_dest.unlink(missing_ok=True)

            digest = _sha256_file(final_path)
            _atomic_write_text(Path(str(final_path) + ".sha256"), f"{digest}  {final_path.name}\n")

            meta = {
                "filename": final_path.name,
                "size_bytes": final_path.stat().st_size,
                "sha256": digest,
                "encrypted": bool(encrypt),
                "encryption_scheme": "MPIENC01_AES256CBC_HMACSHA256_PBKDF2" if encrypt else None,
                "toc_entries": toc_entries,
                "created_at_utc": datetime.now(timezone.utc).isoformat(),
                "database_name": env.get("PGDATABASE"),
            }
            _atomic_write_text(Path(str(final_path) + ".meta.json"), json.dumps(meta, indent=2, sort_keys=True) + "\n")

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
    allow_missing_sha256: bool = False,
    pg_bin_dir: str | None = None,
) -> dict[str, Any]:
    if not backup_file.is_file() or backup_file.is_symlink():
        raise PgBackupError(f"Backup file not found or symlink rejected: {backup_file}")
    sidecar = sha256_file or Path(str(backup_file) + ".sha256")
    digest, sidecar_checked = _verify_sha256_sidecar(backup_file, sidecar, allow_missing=allow_missing_sha256)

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
        "sha256_sidecar_checked": sidecar_checked,
        "encrypted": bool(decrypt),
        "toc_entries": toc_entries,
    }


def _count_user_objects(psql: str, env: dict[str, str]) -> int:
    sql = (
        "SELECT ("
        "(SELECT COUNT(*) FROM information_schema.tables WHERE table_schema NOT IN ('pg_catalog','information_schema'))"
        " + (SELECT COUNT(*) FROM information_schema.sequences WHERE sequence_schema NOT IN ('pg_catalog','information_schema'))"
        " + (SELECT COUNT(*) FROM information_schema.routines WHERE routine_schema NOT IN ('pg_catalog','information_schema'))"
        ");"
    )
    res = subprocess.run([psql, "-Atc", sql], env=env, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise PgBackupError(f"Target database inspection failed: {_redact_url_error(res.stderr)}")
    return int((res.stdout or "0").strip() or "0")


def restore_backup(
    *,
    backup_file: Path,
    target_db_url: str,
    source_db_url: str | None = None,
    decrypt: bool = False,
    sha256_file: Path | None = None,
    allow_missing_sha256: bool = False,
    force_clean: bool = False,
    pg_bin_dir: str | None = None,
) -> dict[str, Any]:
    if not backup_file.is_file() or backup_file.is_symlink():
        raise PgBackupError(f"Backup file not found or symlink rejected: {backup_file}")
    if source_db_url and _normalize_db_identity(target_db_url) == _normalize_db_identity(source_db_url):
        raise PgBackupError("Refusing restore: RESTORE_DATABASE_URL points to the same database as DATABASE_URL.")

    sidecar = sha256_file or Path(str(backup_file) + ".sha256")
    digest, sidecar_checked = _verify_sha256_sidecar(backup_file, sidecar, allow_missing=allow_missing_sha256)

    env = _pg_env_from_url(target_db_url)
    psql = _resolve_tool("psql", pg_bin_dir)
    pg_restore = _resolve_tool("pg_restore", pg_bin_dir)

    if not force_clean:
        existing_objs = _count_user_objects(psql, env)
        if existing_objs > 0:
            raise PgBackupError(
                f"Refusing restore into non-empty target database ({existing_objs} user objects present). "
                "Use an empty isolated database or pass --force-clean explicitly."
            )

    with tempfile.TemporaryDirectory(prefix="mpi_pg_rst_") as td:
        plain = Path(td) / "restore.dump"
        if decrypt:
            _decrypt_file(backup_file, plain)
        else:
            shutil.copy2(backup_file, plain)
        toc_entries = _verify_dump_toc(plain, pg_bin_dir=pg_bin_dir)

        cmd = [
            pg_restore,
            "--single-transaction",
            "--no-owner",
            "--no-acl",
            "--exit-on-error",
            "--dbname",
            env["PGDATABASE"],
        ]
        if force_clean:
            cmd.insert(2, "--clean")
            cmd.insert(3, "--if-exists")
        cmd.append(str(plain))

        res = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            raise PgBackupError(f"pg_restore failed ({res.returncode}, transaction rolled back): {_redact_url_error(res.stderr)}")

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
        "sha256_sidecar_checked": sidecar_checked,
        "toc_entries": toc_entries,
        "single_transaction": True,
        "target_database": env["PGDATABASE"],
        "table_counts": table_counts,
        "restored_at_utc": datetime.now(timezone.utc).isoformat(),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.persistence.pg_backup",
        description="Authenticated-encrypted, verified, off-instance PostgreSQL backup & restore CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_bak = sub.add_parser("backup", help="Create & verify a custom-format PostgreSQL backup.")
    p_bak.add_argument("--dest", required=True, help="Off-instance destination directory.")
    p_bak.add_argument("--keep", type=int, default=14, help="Verified backup retention count.")
    p_bak.add_argument("--encrypt", action="store_true", help="Encrypt with MPIENC01 (AES-256-CBC + HMAC-SHA256) via BACKUP_ENCRYPTION_PASSPHRASE.")
    p_bak.add_argument("--allow-local-staging", action="store_true", help="Permit writing inside repo directory for local staging/testing.")
    p_bak.add_argument("--pg-bin-dir", default=None, help="Optional directory containing pg_dump/pg_restore/psql.")

    p_ver = sub.add_parser("verify", help="Verify sidecar SHA-256, MAC (if encrypted), and pg_restore --list TOC.")
    p_ver.add_argument("--file", required=True, help="Backup file path.")
    p_ver.add_argument("--decrypt", action="store_true", help="Verify MAC and decrypt before TOC verification.")
    p_ver.add_argument("--sha256-file", default=None, help="Optional checksum sidecar path.")
    p_ver.add_argument("--allow-missing-sha256", action="store_true", help="Allow verification without a .sha256 sidecar.")
    p_ver.add_argument("--pg-bin-dir", default=None, help="Optional directory containing pg_restore.")

    p_rst = sub.add_parser("restore", help="Atomically restore a verified backup into an empty target PostgreSQL DB.")
    p_rst.add_argument("--file", required=True, help="Backup file path.")
    p_rst.add_argument("--decrypt", action="store_true", help="Verify MAC and decrypt before restore.")
    p_rst.add_argument("--sha256-file", default=None, help="Optional checksum sidecar path.")
    p_rst.add_argument("--allow-missing-sha256", action="store_true", help="Allow restore without a .sha256 sidecar.")
    p_rst.add_argument("--force-clean", action="store_true", help="Pass --clean --if-exists inside --single-transaction.")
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
                allow_missing_sha256=bool(args.allow_missing_sha256),
                pg_bin_dir=args.pg_bin_dir,
            )
        else:
            target_url = os.environ.get("RESTORE_DATABASE_URL", "")
            if not target_url:
                raise PgBackupError("RESTORE_DATABASE_URL environment variable is required.")
            result = restore_backup(
                backup_file=Path(args.file),
                target_db_url=target_url,
                source_db_url=os.environ.get("DATABASE_URL"),
                decrypt=bool(args.decrypt),
                sha256_file=Path(args.sha256_file) if args.sha256_file else None,
                allow_missing_sha256=bool(args.allow_missing_sha256),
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
