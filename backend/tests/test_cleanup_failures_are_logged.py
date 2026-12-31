"""A clean-up step that fails must leave a line in the log: files left behind fill the small server disk."""
import logging
import os
import sqlite3

import pytest

from app import main
from app.persistence import artifacts, backup, db, jobs


@pytest.fixture
def warnings():
    records = []

    class _Keep(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler, logger = _Keep(logging.WARNING), logging.getLogger("marine_pollution_intel")
    logger.addHandler(handler)
    yield records
    logger.removeHandler(handler)


def _deny(*_args, **_kwargs):
    raise PermissionError("file is in use")


def test_a_temp_file_that_cannot_be_removed_is_logged(tmp_path, monkeypatch, warnings):
    kept = tmp_path / "upload.tif"
    kept.write_bytes(b"x")
    monkeypatch.setattr(os, "unlink", _deny)
    main._remove_files(None, str(kept))
    assert [(r.getMessage(), r.path) for r in warnings] == [("temp_file_not_removed", str(kept))]


def test_a_file_that_is_already_gone_is_not_a_warning_and_the_rest_are_removed(tmp_path, warnings):
    second = tmp_path / "second.tif"
    second.write_bytes(b"x")
    main._remove_files(str(tmp_path / "gone.tif"), str(second))
    assert not second.exists() and warnings == []


def test_an_old_backup_that_cannot_be_removed_is_logged_and_the_new_one_is_kept(tmp_path, monkeypatch, warnings):
    source = tmp_path / "source.sqlite"
    con = sqlite3.connect(source)
    con.execute("CREATE TABLE t (x)")
    con.commit()
    con.close()
    monkeypatch.setattr(backup, "_verify_backup_sqlite", lambda _path: None)
    copy = {"dest_dir": str(tmp_path / "copies"), "db_path": str(source), "keep": 1, "allow_local_staging": True}
    old = backup.run_backup(**copy)["backup_path"]
    monkeypatch.setattr(os, "remove", _deny)
    new = backup.run_backup(**copy)["backup_path"]
    assert [(r.getMessage(), r.path) for r in warnings] == [("old_backup_not_removed", old)]
    assert os.path.exists(old) and os.path.exists(new)


def test_a_lease_lock_file_that_cannot_be_removed_is_logged(tmp_path, monkeypatch, warnings):
    lock = tmp_path / "lease.owner.lock"
    lock.write_bytes(b"")
    monkeypatch.setattr(artifacts, "_release_owner_liveness_lock_handle_only", lambda _lid: (str(tmp_path), str(lock)))
    monkeypatch.setattr(artifacts, "_retry_transient_fs_op", _deny)
    artifacts._release_owner_liveness_lock_locked("lease")
    assert [r.getMessage() for r in warnings] == ["owner_lock_file_not_removed"]


def test_a_database_that_cannot_be_read_is_logged_not_just_reported_as_missing(monkeypatch, warnings):
    monkeypatch.setattr(db, "_connect", _deny)
    monkeypatch.setattr(db, "get_settings", lambda: type("S", (), {"database_enabled": True})())
    monkeypatch.setattr(jobs, "get_settings", db.get_settings)
    assert jobs.get_job("job-1") is None
    assert [r.getMessage() for r in warnings] == ["operation_lookup_failed", "job_lookup_failed"]


def test_a_table_upgrade_that_fails_is_logged(tmp_path, warnings):
    con = sqlite3.connect(tmp_path / "old.sqlite")
    con.row_factory = sqlite3.Row
    con.executescript(db._SCHEMA)
    con.execute("ALTER TABLE investigations DROP COLUMN attribution_status")

    class _NoAlter:
        def __getattr__(self, name):
            return getattr(con, name)

        def execute(self, sql, *args):
            if sql.startswith("ALTER TABLE investigations"):
                raise sqlite3.OperationalError("disk I/O error")
            return con.execute(sql, *args)

    db._ensure_schema_sqlite(_NoAlter(), str(tmp_path / "old.sqlite"))
    con.close()
    assert "schema_upgrade_failed" in [r.getMessage() for r in warnings]
