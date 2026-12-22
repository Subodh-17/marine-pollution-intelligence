"""CP-01.6M Phase 7 & 8 tests:
- Fail-closed production startup even when DATABASE_CREATE_IF_MISSING lingers
- Operator-only atomic bootstrap CLI (normal, restart, redeploy, wiped disk,
  missing marker vs path mismatch, unmounted dir, concurrent provisioning)
- Online SQLite backup CLI (`sqlite3.Connection.backup`, PRAGMA integrity_check,
  atomic promotion, failure-safe retention preservation, same-disk guard)
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app
from app.persistence import backup as pbackup
from app.persistence import bootstrap as pboot
from app.persistence import db as pdb


def _set_prod_sqlite_env(
    monkeypatch,
    db_path,
    art_dir,
    *,
    create_flag: str = "false",
    target_path: str | None = None,
):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", "prod-bootstrap-test-secret-0123456789")
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_MANDATORY", "true")
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    monkeypatch.setenv("ARTIFACTS_DIR", str(art_dir))
    monkeypatch.setenv("DATABASE_CREATE_IF_MISSING", create_flag)
    if target_path is not None:
        monkeypatch.setenv("DATABASE_CREATE_TARGET_PATH", target_path)
    else:
        monkeypatch.delenv("DATABASE_CREATE_TARGET_PATH", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    get_settings.cache_clear()
    pdb.reset_schema_cache()


def test_production_startup_never_autocreats_even_with_lingering_flags(monkeypatch, tmp_path):
    disk_dir = tmp_path / "var_data"
    disk_dir.mkdir()
    db_path = disk_dir / "app.db"
    art_dir = disk_dir / "artifacts"

    _set_prod_sqlite_env(
        monkeypatch,
        db_path,
        art_dir,
        create_flag=str(db_path),
        target_path=str(db_path),
    )

    with pytest.raises(RuntimeError, match="DATABASE_MANDATORY is true"):
        with TestClient(app):
            pass

    assert not db_path.exists()
    assert not (disk_dir / ".app.db.bootstrap.json").exists()


def test_bootstrap_normal_restart_redeploy_wiped_and_mismatch_paths(monkeypatch, tmp_path):
    disk_dir = tmp_path / "var_data"
    art_dir = disk_dir / "artifacts"
    db_path = disk_dir / "app.db"
    marker_path = disk_dir / ".app.db.bootstrap.json"

    # Unmounted persistent dir fails closed in production
    _set_prod_sqlite_env(monkeypatch, db_path, art_dir)
    assert pboot.main(["--confirm-path", str(db_path)]) == 1
    assert not disk_dir.exists()

    # Path mismatch on --confirm-path refuses immediately
    disk_dir.mkdir()
    assert pboot.main(["--confirm-path", str(tmp_path / "other.db")]) == 1
    assert not db_path.exists()

    # Valid operator provisioning succeeds and writes both marker and persistence_meta['bootstrap_state']
    assert pboot.main(["--confirm-path", str(db_path), "--json"]) == 0
    assert db_path.is_file()
    assert marker_path.is_file()

    # Normal production startup succeeds cleanly even if lingering creation env vars remain on redeploy
    _set_prod_sqlite_env(monkeypatch, db_path, art_dir, create_flag="true", target_path=str(db_path))
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 200

    # Idempotent re-run reports already_bootstrapped without wiping existing rows
    res_again = pboot.bootstrap_database(confirm_path=str(db_path))
    assert res_again["status"] == "already_bootstrapped"

    # Copied DB at a different path WITHOUT marker fails closed in production
    moved_dir = tmp_path / "moved_mount"
    moved_dir.mkdir()
    moved_db = moved_dir / "app.db"
    shutil.copy2(db_path, moved_db)
    _set_prod_sqlite_env(monkeypatch, moved_db, moved_dir / "artifacts")
    with pytest.raises(pdb.PersistenceError) as missing_marker_exc:
        pdb.init_db(allow_create=False)
    assert missing_marker_exc.value.category == "invalid_database_path"

    # Even if an external operator drops a fake matching marker next to the moved DB,
    # persistence_meta['bootstrap_state'] detects the path mismatch!
    fake_marker = moved_dir / ".app.db.bootstrap.json"
    fake_marker.write_text(
        json.dumps(
            {
                "version": 1,
                "database_path_norm": os.path.normcase(os.path.abspath(moved_db)),
                "database_basename": "app.db",
            }
        ),
        encoding="utf-8",
    )
    pdb.reset_schema_cache()
    with pytest.raises(pdb.PersistenceError) as meta_mismatch_exc:
        pdb.init_db(allow_create=False)
    assert meta_mismatch_exc.value.category == "invalid_database_path"

    # Wiped disk (old marker still present, original DB vanished) refuses startup AND refuses bootstrap recreate
    _set_prod_sqlite_env(monkeypatch, db_path, art_dir, create_flag="true")
    for suffix in ("", "-wal", "-shm"):
        p = disk_dir / f"app.db{suffix}"
        if p.exists():
            p.unlink()
    with pytest.raises(pdb.PersistenceError) as wiped_init_exc:
        pdb.init_db(allow_create=False)
    assert wiped_init_exc.value.category == "database_missing"

    with pytest.raises(pdb.PersistenceError) as wiped_boot_exc:
        pboot.bootstrap_database(confirm_path=str(db_path))
    assert wiped_boot_exc.value.category == "database_missing"
    assert not db_path.exists()


def test_bootstrap_concurrent_invocations_serialize_safely(monkeypatch, tmp_path):
    disk_dir = tmp_path / "var_data_conc"
    disk_dir.mkdir()
    db_path = disk_dir / "app.db"
    art_dir = disk_dir / "artifacts"
    _set_prod_sqlite_env(monkeypatch, db_path, art_dir)

    n = 6
    barrier = threading.Barrier(n)
    statuses: list[str] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        try:
            res = pboot.bootstrap_database(confirm_path=str(db_path))
            with lock:
                statuses.append(res["status"])
        except Exception as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert statuses.count("bootstrapped") == 1
    assert statuses.count("already_bootstrapped") == n - 1
    assert db_path.is_file()
    assert (disk_dir / ".app.db.bootstrap.json").is_file()


def test_bootstrap_lock_waits_when_windows_reports_lock_file_delete_pending(monkeypatch, tmp_path):
    """On Windows, creating a lock file another holder just deleted (still delete-pending, e.g. while
    antivirus has it open) fails with access denied rather than FileExistsError: that means busy, not fatal."""
    lock_path = str(tmp_path / ".app.db.bootstrap.lock")
    real_open = os.open
    attempts = []

    def open_denied_once(path, flags, *a):
        attempts.append(path)
        if len(attempts) == 1:
            raise PermissionError(13, "Permission denied")
        return real_open(path, flags, *a)

    monkeypatch.setattr(pboot.os, "name", "nt")
    monkeypatch.setattr(pboot.os, "open", open_denied_once)
    with pboot._exclusive_bootstrap_lock(lock_path, timeout_s=5.0):
        assert os.path.exists(lock_path)
    assert len(attempts) == 2
    assert not os.path.exists(lock_path)


def test_bootstrap_lock_permission_error_is_fatal_off_windows(monkeypatch, tmp_path):
    def open_denied(path, flags, *a):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(pboot.os, "name", "posix")
    monkeypatch.setattr(pboot.os, "open", open_denied)
    with pytest.raises(PermissionError):
        with pboot._exclusive_bootstrap_lock(str(tmp_path / ".lock"), timeout_s=5.0):
            pass


def test_backup_refuses_same_disk_unless_staging_verifies_and_preserves_on_failure(monkeypatch, tmp_path):
    disk_dir = tmp_path / "var_data"
    disk_dir.mkdir()
    db_path = disk_dir / "app.db"
    art_dir = disk_dir / "artifacts"
    _set_prod_sqlite_env(monkeypatch, db_path, art_dir)
    pboot.bootstrap_database(confirm_path=str(db_path))

    # Write a real row via normal app DB API while WAL is enabled
    inv = pdb.load_investigation("nonexistent")
    assert inv is None
    with pdb._connect() as conn:
        conn.execute(
            """INSERT INTO investigations (id, created_at, mode, owner, data_json, attribution_status)
               VALUES (?, ?, ?, ?, ?, ?)""",
            ("inv-backup-1", "2026-12-12T00:00:00Z", "demo", "alice", '{"id":"inv-backup-1"}', "clean"),
        )

    # Same directory / same filesystem refused unless --allow-local-staging
    with pytest.raises(pbackup.BackupError, match="allow-local-staging"):
        pbackup.run_backup(dest_dir=str(disk_dir / "local_bak"), db_path=str(db_path))

    # Explicit local staging succeeds cleanly
    staging_res = pbackup.run_backup(
        dest_dir=str(tmp_path / "staging_bak"),
        db_path=str(db_path),
        keep=2,
        allow_local_staging=True,
    )
    assert staging_res["status"] == "ok"
    assert staging_res["integrity_check"] == "ok"
    assert staging_res["local_staging"] is True
    assert os.path.isfile(staging_res["backup_path"])

    # Mock distinct off-instance mount device so default (non-staging) off-instance backup succeeds
    off_instance_dir = tmp_path / "off_instance_bak"
    off_instance_dir.mkdir()
    orig_stat = os.stat

    def fake_stat(p, *args, **kwargs):
        st = orig_stat(p, *args, **kwargs)
        abs_p = os.path.normcase(os.path.abspath(str(p)))
        if "off_instance_bak" in abs_p:
            return SimpleNamespace(st_dev=st.st_dev + 9999, st_mode=st.st_mode, st_size=st.st_size)
        return st

    monkeypatch.setattr(pbackup.os, "stat", fake_stat)

    b1 = pbackup.run_backup(dest_dir=str(off_instance_dir), db_path=str(db_path), keep=2)
    time.sleep(0.01)
    b2 = pbackup.run_backup(dest_dir=str(off_instance_dir), db_path=str(db_path), keep=2)
    assert os.path.isfile(b1["backup_path"])
    assert os.path.isfile(b2["backup_path"])

    # If integrity verification fails on backup #3, existing backups b1 & b2 MUST remain untouched!
    with monkeypatch.context() as mp:
        mp.setattr(
            pbackup,
            "_verify_backup_sqlite",
            lambda _p: (_ for _ in ()).throw(pbackup.BackupError("simulated corrupt backup")),
        )
        with pytest.raises(pbackup.BackupError, match="simulated corrupt backup"):
            pbackup.run_backup(dest_dir=str(off_instance_dir), db_path=str(db_path), keep=1)

    remaining = sorted(off_instance_dir.glob("app.db.*.sqlite"))
    assert len(remaining) == 2
    assert list(off_instance_dir.glob(".*backup.tmp*")) == []

    # Restore verification works end-to-end and retains committed investigation row
    time.sleep(0.01)
    b3 = pbackup.run_backup(dest_dir=str(off_instance_dir), db_path=str(db_path), keep=2)
    remaining_after_prune = sorted(off_instance_dir.glob("app.db.*.sqlite"))
    assert len(remaining_after_prune) == 2
    assert not os.path.exists(b1["backup_path"])
    assert os.path.exists(b2["backup_path"])
    assert os.path.exists(b3["backup_path"])

    restore_dir = tmp_path / "restored_disk"
    restore_dir.mkdir()
    restored_db = restore_dir / "app.db"
    shutil.copyfile(b3["backup_path"], restored_db)
    pbackup._verify_backup_sqlite(str(restored_db))  # noqa: SLF001
    # Verify data integrity & operator adopt-existing workflow on clean restore directory
    _set_prod_sqlite_env(monkeypatch, restored_db, restore_dir / "artifacts")
    adopted = pboot.bootstrap_database(confirm_path=str(restored_db), adopt_existing=True)
    assert adopted["status"] == "adopted_existing"
    with sqlite3.connect(restored_db) as rconn:
        row = rconn.execute("SELECT id FROM investigations WHERE id = 'inv-backup-1'").fetchone()
        assert row is not None and row[0] == "inv-backup-1"
