"""CP-01.6L Phase 1, 2, & 4 deterministic tests:
- Atomic commit arbitration via threading barriers
- Sync deadline expiring during commit -> HTTP 202 + completed_after_deadline
- Idempotency-Key deduplication across retries & conflict detection (422)
- Worker-active capacity retention after HTTP/job deadline until thread exit
- Truthful cancellation lifecycle (queued -> cancelled; running -> cancellation_requested -> cancelled; committing -> uninterrupted)
- Single unified MAX_CONCURRENT_INFERENCE capacity across sync and background endpoints
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.investigation import orchestrator
from app.main import app
from app.persistence import db as pdb
from app.persistence import jobs as jobs_module


def _reset_jobs_and_slots():
    with jobs_module._JOBS_LOCK:
        jobs_module._JOBS.clear()
    with jobs_module._EXEC_LOCK:
        jobs_module._ACTIVE_EXEC_SLOTS = 0


def test_sync_timeout_before_commit_leaves_zero_db_rows_and_retains_slot_until_exit(monkeypatch, freeze_deadline_clock_until):
    _reset_jobs_and_slots()
    monkeypatch.setenv("MAX_CONCURRENT_INFERENCE", "1")
    monkeypatch.setenv("PROCESSING_TIMEOUT_SECONDS", "0.08")
    get_settings.cache_clear()

    entered = threading.Event()
    release_worker = threading.Event()

    def _slow_sea_mask(*a, **kw):
        freeze_deadline_clock_until()  # the 0.08 s deadline starts counting only once this stage is reached
        entered.set()
        release_worker.wait(timeout=30.0)
        import numpy as np
        return np.ones((128, 128), dtype=bool)

    client = TestClient(app)
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(orchestrator, "simple_sea_mask", _slow_sea_mask)
            r1 = client.post("/api/spill/detect", params={"mode": "demo"})
            assert r1.status_code == 504
            assert entered.is_set()
            # Worker has NOT exited yet -> ZERO investigations written AND global slot STILL held!
            assert pdb.count_investigations() == 0
            assert jobs_module.get_active_execution_slots() == 1

            # Concurrent sync OR async request MUST be rejected with 429 while slow worker still runs
            r_sync_blocked = client.post("/api/spill/detect", params={"mode": "demo"})
            assert r_sync_blocked.status_code == 429
            assert r_sync_blocked.headers.get("retry-after")

            r_async_blocked = client.post("/api/jobs/investigation", params={"mode": "demo"})
            assert r_async_blocked.status_code == 429
            assert r_async_blocked.headers.get("retry-after")

            release_worker.set()
            deadline = time.time() + 3.0
            while jobs_module.get_active_execution_slots() > 0 and time.time() < deadline:
                time.sleep(0.02)
            assert jobs_module.get_active_execution_slots() == 0
            assert pdb.count_investigations() == 0

        # After thread actually exited, capacity is cleanly usable again
        monkeypatch.setenv("PROCESSING_TIMEOUT_SECONDS", "15")
        get_settings.cache_clear()
        r_after = client.post("/api/spill/detect", params={"mode": "demo"})
        assert r_after.status_code == 200
    finally:
        release_worker.set()
        _reset_jobs_and_slots()


def test_sync_deadline_during_commit_returns_202_completes_after_deadline_and_idempotency_reuses_it(
    monkeypatch, freeze_deadline_clock_until
):
    _reset_jobs_and_slots()
    monkeypatch.setenv("MAX_CONCURRENT_INFERENCE", "2")
    monkeypatch.setenv("PROCESSING_TIMEOUT_SECONDS", "1.0")
    get_settings.cache_clear()

    in_save = threading.Event()
    allow_save_finish = threading.Event()
    orig_save = pdb.save_investigation

    def _barrier_save(inv):
        freeze_deadline_clock_until()  # the deadline starts counting only once the commit is reached
        in_save.set()
        allow_save_finish.wait(timeout=30.0)
        return orig_save(inv)

    client = TestClient(app)
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(pdb, "save_investigation", _barrier_save)
            # Deadline will expire WHILE thread is inside save_investigation (committing)
            r = client.post(
                "/api/spill/detect",
                params={"mode": "demo"},
                headers={"Idempotency-Key": "idem-commit-boundary-1"},
            )
            assert in_save.is_set()
            assert r.status_code == 202
            body = r.json()
            op_id = body["operation_id"]
            assert body["status"] == "committing"
            assert body["status_url"] == f"/api/operations/{op_id}"

            # Retry with SAME Idempotency-Key while still committing -> 202 pointing to SAME op, NO duplicate
            r_retry_mid = client.post(
                "/api/spill/detect",
                params={"mode": "demo"},
                headers={"Idempotency-Key": "idem-commit-boundary-1"},
            )
            assert r_retry_mid.status_code == 202
            assert r_retry_mid.json()["operation_id"] == op_id

            # Release commit to finish
            allow_save_finish.set()
            deadline = time.time() + 15.0
            op_status = None
            while time.time() < deadline:
                resp = client.get(f"/api/operations/{op_id}")
                assert resp.status_code == 200
                op_status = resp.json()
                if op_status["status"] in ("completed_after_deadline", "completed", "failed", "timed_out"):
                    break
                time.sleep(0.02)

            assert op_status is not None
            assert op_status["status"] == "completed_after_deadline"
            assert op_status["worker_active"] is False
            inv_id = op_status["result_investigation_id"]
            assert inv_id
            assert pdb.count_investigations() == 1

            # Retry with SAME Idempotency-Key now resolves to the exact committed investigation (200, zero duplicates)
            r_retry_done = client.post(
                "/api/spill/detect",
                params={"mode": "demo"},
                headers={"Idempotency-Key": "idem-commit-boundary-1"},
            )
            assert r_retry_done.status_code == 200
            assert r_retry_done.json()["id"] == inv_id
            assert pdb.count_investigations() == 1

            # Reusing same Idempotency-Key with DIFFERENT parameters MUST reject 422
            r_conflict = client.post(
                "/api/spill/detect",
                params={"mode": "demo", "search_radius_km": 99},
                headers={"Idempotency-Key": "idem-commit-boundary-1"},
            )
            assert r_conflict.status_code == 422
    finally:
        allow_save_finish.set()
        _reset_jobs_and_slots()


def test_background_job_holds_capacity_on_timeout_and_truthful_cancel_and_cleanup(monkeypatch, freeze_deadline_clock_until):
    _reset_jobs_and_slots()
    monkeypatch.setenv("MAX_CONCURRENT_INFERENCE", "1")
    monkeypatch.setenv("PROCESSING_TIMEOUT_SECONDS", "0.06")
    get_settings.cache_clear()

    started = threading.Event()
    release = threading.Event()

    def _blocked_task():
        freeze_deadline_clock_until()  # the 0.06 s job deadline starts counting only once the task runs
        started.set()
        release.wait(timeout=30.0)
        ctrl = jobs_module.get_active_execution_control()
        if ctrl and ctrl.cancel_event.is_set():
            raise jobs_module.ProcessingTimeoutError("Exited cleanly after deadline")
        return None

    client = TestClient(app)
    try:
        j1 = jobs_module.submit_job("investigation", _blocked_task)
        assert started.wait(timeout=2.0)

        # Wait past deadline while _blocked_task is STILL alive (polled: the watchdog runs every 0.05 s)
        poll_until = time.time() + 15.0
        st = client.get(f"/api/jobs/{j1.id}").json()
        while st["status"] == "running" and time.time() < poll_until:
            time.sleep(0.02)
            st = client.get(f"/api/jobs/{j1.id}").json()
        # Must NOT prematurely report terminal timed_out while worker is active!
        assert st["status"] == "cancellation_requested"
        assert st["worker_active"] is True
        assert st["deadline_exceeded"] is True

        # Active operation cleanup must NEVER evict active worker
        removed = jobs_module.cleanup_abandoned_jobs(max_age_hours=0.0)
        assert j1.id in jobs_module._JOBS

        # Submitting a new HTTP investigation MUST reject 429 while j1's worker still holds capacity
        r_full = client.post("/api/jobs/investigation", params={"mode": "demo"})
        assert r_full.status_code == 429
        assert r_full.headers.get("retry-after")

        release.set()
        j1._future.result(timeout=2.0)

        st_done = client.get(f"/api/jobs/{j1.id}").json()
        assert st_done["status"] == "timed_out"
        assert st_done["worker_active"] is False
        assert jobs_module.get_active_execution_slots() == 0

        # Queued job cancels immediately -> cancelled + cancellation_supported=True
        monkeypatch.setenv("PROCESSING_TIMEOUT_SECONDS", "15")
        get_settings.cache_clear()
        hold_ev = threading.Event()
        hold_started = threading.Event()
        runner = jobs_module.submit_job(
            "investigation",
            lambda: (hold_started.set(), hold_ev.wait(timeout=2.0)),
        )
        assert hold_started.wait(timeout=2.0)
        queued_job = jobs_module.submit_job("investigation", lambda: None)
        assert queued_job.status == "queued"

        cancel_q = client.post(f"/api/operations/{queued_job.id}/cancel").json()
        assert cancel_q["cancelled"] is True
        assert cancel_q["status"] == "cancelled"
        assert cancel_q["cancellation_supported"] is True

        # Running worker cooperative cancel transitions to cancellation_requested until exit -> cancelled
        cancel_r = client.post(f"/api/operations/{runner.id}/cancel").json()
        assert cancel_r["cancelled"] is False
        assert cancel_r["cancel_requested"] is True
        assert cancel_r["cancellation_supported"] is False
        assert cancel_r["status"] == "cancellation_requested"

        hold_ev.set()
        runner._future.result(timeout=2.0)
        assert client.get(f"/api/operations/{runner.id}").json()["status"] == "cancelled"
    finally:
        release.set()
        _reset_jobs_and_slots()


def test_unified_capacity_shared_between_sync_and_async_endpoints(monkeypatch):
    _reset_jobs_and_slots()
    monkeypatch.setenv("MAX_CONCURRENT_INFERENCE", "2")
    monkeypatch.setenv("PROCESSING_TIMEOUT_SECONDS", "10")
    get_settings.cache_clear()

    b1 = threading.Event()
    b2 = threading.Event()
    release = threading.Event()

    # Fill 1 slot with async worker + 1 slot with active sync slot acquisition
    j_async = jobs_module.submit_job("investigation", lambda: (b1.set(), release.wait(timeout=3.0)))
    assert b1.wait(timeout=2.0)
    assert jobs_module.try_acquire_execution_slot(timeout=0.2) is True
    b2.set()

    client = TestClient(app)
    try:
        # Now 2/2 slots used across 1 async + 1 sync -> overflow on BOTH sync and async gets 429!
        assert client.post("/api/spill/detect", params={"mode": "demo"}).status_code == 429
        assert client.post("/api/jobs/investigation", params={"mode": "demo"}).status_code == 429
    finally:
        jobs_module.release_execution_slot()
        release.set()
        j_async._future.result(timeout=2.0)
        _reset_jobs_and_slots()
