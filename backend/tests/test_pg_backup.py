"""Tests for authenticated-encrypted (MPIENC01), verified, off-instance PostgreSQL backup CLI."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from app.persistence import pg_backup


def test_pg_env_strips_secrets_from_argv_surface():
    url = "postgresql://backup_user:superSecret%21Pw@db.example.internal:5439/marine_prod?sslmode=require"
    env = pg_backup._pg_env_from_url(url, base_env={"PATH": os.environ.get("PATH", ""), "DATABASE_URL": url})
    assert "DATABASE_URL" not in env
    assert env["PGHOST"] == "db.example.internal"
    assert env["PGPORT"] == "5439"
    assert env["PGDATABASE"] == "marine_prod"
    assert env["PGUSER"] == "backup_user"
    assert env["PGPASSWORD"] == "superSecret!Pw"
    assert env["PGSSLMODE"] == "require"


def test_refuses_destination_inside_repo_without_explicit_flag():
    inside = pg_backup.REPO_ROOT / "backend" / "data" / "tmp_pg_bak_should_fail"
    with pytest.raises(pg_backup.PgBackupError, match="off-instance"):
        pg_backup._validate_off_instance_dest(inside, allow_local_dir=False)


def test_encrypt_decrypt_roundtrip_and_tamper_rejection(tmp_path, monkeypatch):
    if shutil.which("openssl") is None:
        pytest.skip("openssl not installed")
    monkeypatch.setenv("BACKUP_ENCRYPTION_PASSPHRASE", "TestOnlyBackupPassphrase-987654321")
    src = tmp_path / "plain.dump"
    enc = tmp_path / "plain.dump.enc"
    dec = tmp_path / "dec.dump"
    src.write_bytes(b"PGDMP-binary-payload-0123456789" * 4)
    pg_backup._encrypt_file(src, enc)
    raw = enc.read_bytes()
    assert raw.startswith(b"MPIENC01")
    assert b"PGDMP-binary-payload" not in raw
    pg_backup._decrypt_file(enc, dec)
    assert dec.read_bytes() == src.read_bytes()

    # Single-bit ciphertext flip MUST fail MAC before decryption
    tampered = tmp_path / "tampered.enc"
    tb = bytearray(raw)
    tb[-10] ^= 0x01
    tampered.write_bytes(tb)
    with pytest.raises(pg_backup.PgBackupError, match="MAC verification failed"):
        pg_backup._decrypt_file(tampered, tmp_path / "bad.dump")

    # Wrong passphrase MUST fail MAC before decryption
    monkeypatch.setenv("BACKUP_ENCRYPTION_PASSPHRASE", "WrongPassphrase-987654321")
    with pytest.raises(pg_backup.PgBackupError, match="MAC verification failed"):
        pg_backup._decrypt_file(enc, tmp_path / "bad2.dump")


def test_missing_sha256_sidecar_fails_closed(tmp_path):
    dump = tmp_path / "mpi_pg_20261223T000000_000000Z_abcd1234.dump"
    dump.write_bytes(b"PGDMP-authentic")
    with pytest.raises(pg_backup.PgBackupError, match="sidecar not found"):
        pg_backup.verify_backup_file(backup_file=dump)
    with pytest.raises(pg_backup.PgBackupError, match="sidecar not found"):
        pg_backup.restore_backup(
            backup_file=dump,
            target_db_url="postgresql://u:p@127.0.0.1:5432/isolated_empty",
        )


def test_refuses_restore_to_same_db_as_source(tmp_path):
    dump = tmp_path / "mpi_pg_20261223T000000_000000Z_abcd1234.dump"
    dump.write_bytes(b"PGDMP-authentic")
    with pytest.raises(pg_backup.PgBackupError, match="same database"):
        pg_backup.restore_backup(
            backup_file=dump,
            target_db_url="postgresql://other:pw@DB.Example.Internal:5432/prod_db",
            source_db_url="postgres://src:pw@db.example.internal/prod_db",
        )


def test_dir_lock_prevents_concurrent_backup_corruption(tmp_path):
    with pg_backup._dir_lock(tmp_path):
        with pytest.raises(pg_backup.PgBackupError, match="lock"):
            with pg_backup._dir_lock(tmp_path):
                pass
    # Lock released cleanly
    with pg_backup._dir_lock(tmp_path):
        pass


def test_retention_pruning_ignores_tmp_and_keeps_newest(tmp_path):
    created = []
    for i in range(4):
        f = tmp_path / f"mpi_pg_2026122{i}T000000_000000Z_0000000{i}.dump.enc"
        f.write_bytes(b"x")
        Path(str(f) + ".sha256").write_text("a" * 64, encoding="utf-8")
        Path(str(f) + ".meta.json").write_text("{}", encoding="utf-8")
        created.append(f)
    tmp_file = tmp_path / "mpi_pg_20261229T000000_000000Z_deadbeef.dump.enc.tmp"
    tmp_file.write_bytes(b"partial")

    removed = pg_backup._prune_old_backups(tmp_path, keep=2)
    assert len(removed) == 2
    assert created[0].name in removed and created[1].name in removed
    assert not created[0].exists()
    assert created[2].exists() and created[3].exists()
    assert tmp_file.exists()


def test_failure_webhook_called_without_secret_leak(tmp_path, monkeypatch):
    secret_pw = "UltraSecretDbPw-NeverLeak!"
    url = f"postgresql://u:{secret_pw}@127.0.0.1:5432/nonexistent_db"
    captured = []

    class FakeRes:
        returncode = 2
        stdout = ""
        stderr = f"connection failed for {secret_pw}"

    with (
        patch.object(pg_backup, "_notify_webhook", side_effect=lambda u, p: captured.append((u, p))),
        patch.object(pg_backup, "_resolve_tool", return_value="pg_dump"),
        patch.object(pg_backup.subprocess, "run", return_value=FakeRes()),
    ):
        monkeypatch.setenv("PGPASSWORD", secret_pw)
        with pytest.raises(pg_backup.PgBackupError) as exc:
            pg_backup.create_backup(
                dest_dir=tmp_path,
                db_url=url,
                allow_local_staging=True,
                webhook_url="https://hooks.example.test/alert",
            )
    assert secret_pw not in str(exc.value)
    assert captured and secret_pw not in str(captured[0][1])


def test_github_workflow_never_uploads_public_artifacts():
    wf = (pg_backup.REPO_ROOT / ".github" / "workflows" / "postgres-backup.yml").read_text(encoding="utf-8")
    assert "upload-artifact" not in wf
    assert "BACKUP_OFFSITE_URI" in wf
