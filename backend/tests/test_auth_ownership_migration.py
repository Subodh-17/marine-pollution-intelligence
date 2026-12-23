"""Unit tests for safe, audited, reversible anonymous-record ownership migration CLI."""

from __future__ import annotations

import json

import pytest
from fastapi import HTTPException

from app import auth as auth_module
from app import auth_ownership_migration as mig
from app.config import get_settings
from app.persistence import db as pdb


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "migration_test.db"
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_PATH", str(db_file))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", "test-secret-key-at-least-32-chars-long")
    get_settings.cache_clear()
    pdb.init_db(allow_create=True)
    yield db_file
    get_settings.cache_clear()


def _seed_legacy_rows():
    specs = (
        [(f"inv_sat_{i:02d}", "real_satellite", "ATTRIBUTION_PERMITTED") for i in range(1, 12)]
        + [("inv_demo_01", "demo", "ATTRIBUTION_PERMITTED"), ("inv_demo_02", "demo", "ABSTAINED_EMPTY_MASK")]
        + [("inv_bad_01", "invalid_mode_x", "ATTRIBUTION_PERMITTED")]
    )
    with pdb._connect() as conn:
        for idx, (inv_id, mode, attr) in enumerate(specs, start=1):
            ts = f"2026-12-22T{idx:02d}:00:00+00:00"
            conn.execute(
                """INSERT INTO investigations
                   (id, created_at, mode, owner, detector_provenance, processing_time_ms,
                    candidate_count, data_json, attribution_status)
                   VALUES (?, ?, ?, 'anonymous', 'ML_REAL_ZENODO_TRAINED', 100.0, 0, ?, ?)""",
                (inv_id, ts, mode, json.dumps({"id": inv_id, "mode": mode}), attr),
            )
            conn.execute("INSERT INTO investigation_versions (investigation_id, version) VALUES (?, 1)", (inv_id,))
        conn.execute(
            "INSERT INTO jobs (id, job_type, status, owner, created_at, result_investigation_id) VALUES ('job_1', 'upload', 'completed', 'anonymous', '2026-12-22T01:00:00+00:00', 'inv_sat_01')"
        )
        conn.execute(
            """INSERT INTO operations
               (id, owner, operation_type, idempotency_scope, idempotency_key, status,
                worker_active, deadline_exceeded, cancel_requested, created_at, updated_at, result_investigation_id)
               VALUES ('op_1', 'anonymous', 'upload', 'upload', 'key-1', 'completed', 0, 0, 0, '2026-12-22T01:00:00+00:00', '2026-12-22T01:00:00+00:00', 'inv_sat_01')"""
        )


def test_dry_run_apply_idempotent_quarantine_and_rollback(isolated_db):
    _seed_legacy_rows()
    auth_module.create_user("legacy-archive", "StrongPassphrase123!")
    auth_module.create_user("other-analyst", "OtherPassphrase123!")

    dry = mig.run_migration(action="dry-run", target_owner="legacy-archive", expect_backend="sqlite")
    assert dry["outcome"] == "planned"
    assert dry["planned_counts"]["investigations"] == 13
    assert dry["planned_counts"]["quarantined_investigations"] == 1
    assert dry["quarantined_modes"] == ["invalid_mode_x"]
    assert len(pdb.list_investigations(owner="legacy-archive")) == 0

    applied = mig.run_migration(action="apply", target_owner="legacy-archive", expect_backend="sqlite")
    assert applied["outcome"] == "migrated"
    assert applied["migrated_counts"] == {"investigations": 13, "jobs": 1, "operations": 1, "quarantined_investigations": 1}
    assert applied["payload_unchanged"] is True
    assert len(pdb.list_investigations(owner="legacy-archive")) == 13
    assert len(pdb.list_investigations(owner="other-analyst")) == 0

    bad = pdb.load_investigation("inv_bad_01")
    assert bad is not None and bad["_owner"] == "anonymous"
    with pytest.raises(HTTPException) as exc:
        auth_module.check_ownership(bad["_owner"], "legacy-archive")
    assert exc.value.status_code == 404

    again = mig.run_migration(action="apply", target_owner="legacy-archive", expect_backend="sqlite")
    assert again["outcome"] == "already_applied_noop"

    rb = mig.run_migration(action="rollback", target_owner=None, expect_backend="sqlite")
    assert rb["outcome"] == "rolled_back"
    assert rb["reverted_counts"] == {"investigations": 13, "jobs": 1, "operations": 1}
    assert rb["skipped_post_migration_changes"] == {"investigations": 0, "jobs": 0, "operations": 0}
    assert len(pdb.list_investigations(owner="anonymous")) == 14


def test_rollback_preserves_post_migration_ownership_change_and_rejects_mismatch(isolated_db):
    _seed_legacy_rows()
    auth_module.create_user("legacy-archive", "StrongPassphrase123!")
    auth_module.create_user("other-analyst", "OtherPassphrase123!")

    mig.run_migration(action="apply", target_owner="legacy-archive", expect_backend="sqlite")

    with pytest.raises(mig.OwnershipMigrationError) as e_mismatch:
        mig.run_migration(action="apply", target_owner="other-analyst", expect_backend="sqlite")
    assert e_mismatch.value.reason_code == "target_owner_mismatch"

    with pdb._connect() as conn:
        conn.execute("UPDATE investigations SET owner = 'other-analyst' WHERE id = 'inv_sat_01'")

    rb = mig.run_migration(action="rollback", target_owner=None, expect_backend="sqlite")
    assert rb["reverted_counts"]["investigations"] == 12
    assert rb["skipped_post_migration_changes"]["investigations"] == 1
    assert pdb.load_investigation("inv_sat_01")["_owner"] == "other-analyst"


def test_corrupted_audit_record_fails_explicitly(isolated_db):
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO persistence_meta (key, int_value, text_value) VALUES (?, 1, '{not-json')",
            (mig.MIGRATION_META_KEY,),
        )
    with pytest.raises(mig.OwnershipMigrationError) as exc:
        mig.run_migration(action="rollback", target_owner=None, expect_backend="sqlite")
    assert exc.value.reason_code == "invalid_audit_record"


def test_refuses_reserved_or_missing_target_owner(isolated_db):
    _seed_legacy_rows()
    with pytest.raises(mig.OwnershipMigrationError) as e1:
        mig.run_migration(action="dry-run", target_owner="anonymous", expect_backend="sqlite")
    assert e1.value.reason_code == "reserved_target_owner"

    with pytest.raises(mig.OwnershipMigrationError) as e2:
        mig.run_migration(action="dry-run", target_owner="missing-user", expect_backend="sqlite")
    assert e2.value.reason_code == "target_user_missing"


def test_refuses_idempotency_collision(isolated_db):
    _seed_legacy_rows()
    auth_module.create_user("legacy-archive", "StrongPassphrase123!")
    with pdb._connect() as conn:
        conn.execute(
            """INSERT INTO operations
               (id, owner, operation_type, idempotency_scope, idempotency_key, status,
                worker_active, deadline_exceeded, cancel_requested, created_at, updated_at)
               VALUES ('op_existing', 'legacy-archive', 'upload', 'upload', 'key-1', 'completed', 0, 0, 0, '2026-12-22T02:00:00+00:00', '2026-12-22T02:00:00+00:00')"""
        )
    with pytest.raises(mig.OwnershipMigrationError) as exc:
        mig.run_migration(action="apply", target_owner="legacy-archive", expect_backend="sqlite")
    assert exc.value.reason_code == "idempotency_collision"


def test_production_guard_and_backend_mismatch(isolated_db, monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    get_settings.cache_clear()
    with pytest.raises(mig.OwnershipMigrationError) as e1:
        mig.run_migration(action="dry-run", target_owner="legacy-archive", confirm_production=False, expect_backend="sqlite")
    assert e1.value.reason_code == "missing_production_confirmation"

    with pytest.raises(mig.OwnershipMigrationError) as e2:
        mig.run_migration(action="dry-run", target_owner="legacy-archive", confirm_production=True, expect_backend="postgresql")
    assert e2.value.reason_code == "backend_mismatch"
