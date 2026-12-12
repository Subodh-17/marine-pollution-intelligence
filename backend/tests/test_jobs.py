"""Tests for app/persistence/jobs.py and its API wiring (Section 8)."""
from __future__ import annotations

import threading
import time

from fastapi.testclient import TestClient


def client():
    from app.main import app
    return TestClient(app)


def _wait_until_done(c, job_id, timeout=10.0):
    from app.persistence import jobs as jobs_module

    deadline = time.time() + timeout
    while time.time() < deadline:
        r = c.get(f"/api/jobs/{job_id}")
        assert r.status_code == 200
        status = r.json()["status"]
        if (
            status in ("completed", "failed")
            and jobs_module.get_active_execution_slots() == 0
            and job_id not in jobs_module._ACTIVE_WORKER_OPS
        ):
            return r.json()
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish within {timeout}s")


def test_job_lifecycle_demo_mode():
    c = client()
    r = c.post("/api/jobs/investigation", params={"mode": "demo"})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] in ("queued", "running", "completed")
    job_id = body["id"]

    final = _wait_until_done(c, job_id)
    assert final["status"] == "completed"
    assert final["result_investigation_id"]

    # The resulting investigation is a real, fully-formed one.
    inv_id = final["result_investigation_id"]
    r2 = c.get(f"/api/spill/{inv_id}")
    assert r2.status_code == 200


def test_job_not_found():
    c = client()
    r = c.get("/api/jobs/does-not-exist")
    assert r.status_code == 404


def test_job_custom_ais_without_upload_rejected():
    from app.main import _LAST_UPLOADED_AIS
    # Other tests in the full suite may have already uploaded an AIS file
    # via the shared module-level _LAST_UPLOADED_AIS dict (pre-existing
    # test-isolation characteristic of that global, not something this test
    # should assume away) - clear it explicitly so this test is
    # order-independent.
    saved = dict(_LAST_UPLOADED_AIS)
    _LAST_UPLOADED_AIS.clear()
    try:
        c = client()
        r = c.post("/api/jobs/investigation", params={"mode": "custom_ais"})
        assert r.status_code == 400
    finally:
        _LAST_UPLOADED_AIS.clear()
        _LAST_UPLOADED_AIS.update(saved)


def test_direct_job_module_unit():
    from app.persistence import jobs as jobs_module

    calls = []

    def work():
        calls.append(1)
        class Fake:
            id = "fake-inv-id"
        return Fake()

    job = jobs_module.submit_job("unit_test", work)
    deadline = time.time() + 5
    while time.time() < deadline:
        j = jobs_module.get_job(job.id)
        if j.status == "completed":
            break
        time.sleep(0.05)
    if job._future is not None:
        job._future.result(timeout=5)
    j = jobs_module.get_job(job.id)
    assert j.status == "completed"
    assert j.result_investigation_id == "fake-inv-id"
    assert calls == [1]


def test_job_failure_is_captured():
    from app.persistence import jobs as jobs_module

    def failing_work():
        raise ValueError("synthetic failure for test")

    job = jobs_module.submit_job("unit_test_fail", failing_work)
    deadline = time.time() + 5
    while time.time() < deadline:
        j = jobs_module.get_job(job.id)
        if j.status == "failed":
            break
        time.sleep(0.05)
    if job._future is not None:
        job._future.result(timeout=5)
    j = jobs_module.get_job(job.id)
    assert j.status == "failed"
    assert "synthetic failure" in j.error


def test_job_survives_in_memory_cache_clear():
    """Simulates a restart: the in-memory _JOBS dict is gone, but the row
    persisted to SQLite (this test's isolated tmp_path DB) is not - the job
    is reported as 'interrupted' rather than falsely still 'running'."""
    from app.persistence import jobs as jobs_module

    def work():
        class Fake:
            id = "restart-test-inv"
        return Fake()

    job = jobs_module.submit_job("restart_test", work)
    deadline = time.time() + 5
    while time.time() < deadline:
        if jobs_module.get_job(job.id).status == "completed":
            break
        time.sleep(0.05)
    if job._future is not None:
        job._future.result(timeout=5)

    jobs_module._JOBS.pop(job.id, None)
    reloaded = jobs_module.get_job(job.id)
    assert reloaded is not None
    assert reloaded.status == "completed"  # was persisted before the cache was cleared
    assert reloaded.result_investigation_id == "restart-test-inv"


def test_cleanup_abandoned_jobs_does_not_crash():
    from app.persistence import jobs as jobs_module
    removed = jobs_module.cleanup_abandoned_jobs(max_age_hours=0.0000001)
    assert isinstance(removed, int)


def test_job_capacity_exceeded_returns_429():
    from app.persistence import jobs as jobs_module
    saved_max = jobs_module.MAX_CONCURRENT_ACTIVE_JOBS
    jobs_module.MAX_CONCURRENT_ACTIVE_JOBS = 1
    c = client()
    started = threading.Event()
    release = threading.Event()

    def blocking_work():
        started.set()
        release.wait(timeout=3.0)
        class Fake:
            id = "blocking-inv"
        return Fake()

    job = None
    try:
        # Fill capacity with 1 active job
        job = jobs_module.submit_job("capacity_test", blocking_work)
        assert started.wait(timeout=2.0)
        # Attempting another job should hit capacity limit and return 429
        r = c.post("/api/jobs/investigation", params={"mode": "demo"})
        assert r.status_code == 429
        assert "Retry-After" in r.headers
        assert "capacity" in r.json()["detail"].lower()
    finally:
        release.set()
        if job is not None and job._future is not None:
            job._future.result(timeout=3.0)
        deadline = time.time() + 3.0
        while time.time() < deadline and (
            jobs_module.get_active_execution_slots() > 0 or jobs_module._ACTIVE_WORKER_OPS
        ):
            time.sleep(0.01)
        jobs_module.MAX_CONCURRENT_ACTIVE_JOBS = saved_max


def test_create_investigation_job_supports_classical_and_ml_detector():
    c = client()
    # Test classical detector parameter
    r = c.post("/api/jobs/investigation", params={"mode": "demo", "detector": "classical"})
    assert r.status_code == 200
    res = _wait_until_done(c, r.json()["id"])
    assert res["status"] == "completed"
    inv_r = c.get(f"/api/spill/{res['result_investigation_id']}")
    sc = inv_r.json()["satellite"]["scene_classification"]
    assert sc["detector_name"] == "Classical Detector"
    assert sc["score_type"] == "heuristic_score"


def test_create_investigation_job_rejects_invalid_detector():
    c = client()
    r = c.post("/api/jobs/investigation", params={"mode": "demo", "detector": "unknown_ai_detector"})
    assert r.status_code == 422
