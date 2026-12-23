"""Tests for encrypted, verified, off-instance PostgreSQL backup & restore CLI."""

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


def test_verify_sha256_sidecar_detects_tampering(tmp_path):
    dump = tmp_path / "mpi_pg_20261223T000000Z.dump"
    dump.write_bytes(b"PGDMP-authentic")
    sha = tmp_path / (dump.name + ".sha256")
    digest = pg_backup._sha256_file(dump)
    sha.write_text(f"{digest}  {dump.name}\n", encoding="utf-8")
    assert pg_backup._verify_sha256_sidecar(dump, sha) == digest

    dump.write_bytes(b"PGDMP-tampered")
    with pytest.raises(pg_backup.PgBackupError, match="checksum mismatch"):
        pg_backup._verify_sha256_sidecar(dump, sha)


def test_retention_pruning_keeps_newest(tmp_path):
    created = []
    for i in range(4):
        f = tmp_path / f"mpi_pg_2026122{i}T000000Z.dump.enc"
        f.write_bytes(b"x")
        os.utime(f, (1700000000 + i * 10, 1700000000 + i * 10))
        Path(str(f) + ".sha256").write_text("a" * 64, encoding="utf-8")
        Path(str(f) + ".meta.json").write_text("{}", encoding="utf-8")
        created.append(f)

    removed = pg_backup._prune_old_backups(tmp_path, keep=2)
    assert len(removed) == 2
    assert created[0].name in removed and created[1].name in removed
    assert not created[0].exists()
    assert not Path(str(created[0]) + ".sha256").exists()
    assert created[2].exists() and created[3].exists()


def test_encrypt_decrypt_roundtrip_with_openssl(tmp_path, monkeypatch):
    if shutil.which("openssl") is None:
        pytest.skip("openssl not installed")
    monkeypatch.setenv("BACKUP_ENCRYPTION_PASSPHRASE", "TestOnlyBackupPassphrase-987654321")
    src = tmp_path / "plain.dump"
    enc = tmp_path / "plain.dump.enc"
    dec = tmp_path / "dec.dump"
    src.write_bytes(b"PGDMP-binary-payload-0123456789")
    pg_backup._encrypt_file(src, enc)
    assert b"PGDMP-binary-payload" not in enc.read_bytes()
    pg_backup._decrypt_file(enc, dec)
    assert dec.read_bytes() == src.read_bytes()


def test_failure_webhook_called_without_secret_leak(tmp_path, monkeypatch):
    secret_pw = "UltraSecretDbPw-NeverLeak!"
    url = f"postgresql://u:{secret_pw}@127.0.0.1:5432/nonexistent_db"
    captured = []

    def fake_notify(hook_url, payload):
        captured.append((hook_url, payload))

    class FakeRes:
        returncode = 2
        stdout = ""
        stderr = f"connection failed for {secret_pw}"

    with (
        patch.object(pg_backup, "_notify_webhook", side_effect=fake_notify),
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
