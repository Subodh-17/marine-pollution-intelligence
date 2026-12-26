"""
Unified in-process inference capacity & durable operation lifecycle (Section 8 + CP-01.6M).

Manages:
- A single global shared execution pool bounded by `MAX_CONCURRENT_INFERENCE`
  across synchronous endpoints (`/api/spill/detect`, `/api/satellite/upload`,
  `/api/satellite/sample`) and background job endpoints (`/api/jobs/investigation`,
  `async_job=true`).
- Worker-active capacity accounting: execution slots are held until the worker
  thread actually exits in `finally`, even if the HTTP/processing deadline has
  already expired.
- Atomic commit arbitration via `ExecutionControl` and single-transaction
  persistence via `_db.operation_save_context()`: once an investigation commits,
  `investigations` (`operation_id`), `operations`, and `jobs` commit atomically
  in one transaction.
- Atomic DB-level `Idempotency-Key` reservation via `_db.reserve_operation()`,
  worker instance + heartbeat lease tracking, read-only status inspection, and
  commit-safe restart reconciliation.
"""
from __future__ import annotations

import contextvars
import json
import os
import re
import socket
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from app.config import get_settings
from app.logging_config import get_logger
from app.persistence import db as _db

_log = get_logger("persistence.jobs")

_WORKER_INSTANCE_ID = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
_WORKER_PID = os.getpid()
_LEASE_TTL_OVERRIDE_SECONDS: float | None = None

_executor: ThreadPoolExecutor | None = None
_executor_max_workers: int = 0
_sync_executor: ThreadPoolExecutor | None = None
_sync_executor_max_workers: int = 0
_executor_lock = threading.Lock()

_JOBS: dict[str, "Job"] = {}
_ACTIVE_WORKER_OPS: dict[str, int] = {}
_JOBS_LOCK = threading.Lock()
_JOB_HANDLERS: dict[str, Callable[[dict], Any]] = {}

# Unified execution capacity condition across sync + background workers
_EXEC_LOCK = threading.Lock()
_EXEC_COND = threading.Condition(_EXEC_LOCK)
_ACTIVE_EXEC_SLOTS: int = 0

ACTIVE_STATUSES = ("queued", "running", "cancellation_requested", "committing")
TERMINAL_STATUSES = (
    "completed",
    "completed_after_deadline",
    "failed",
    "cancelled",
    "interrupted",
    "timed_out",
)
VALID_STATUSES = ACTIVE_STATUSES + TERMINAL_STATUSES
MAX_CONCURRENT_ACTIVE_JOBS = 20


def get_worker_instance_id() -> str:
    return _WORKER_INSTANCE_ID


def _lease_ttl_seconds() -> float:
    if _LEASE_TTL_OVERRIDE_SECONDS is not None:
        return max(0.05, float(_LEASE_TTL_OVERRIDE_SECONDS))
    try:
        timeout_s = float(get_settings().processing_timeout_seconds or 60.0)
    except Exception:
        timeout_s = 60.0
    return max(90.0, timeout_s + 60.0)


def _lease_expires_at_iso(now_dt: datetime | None = None) -> str:
    base = now_dt or datetime.now(timezone.utc)
    return (base + timedelta(seconds=_lease_ttl_seconds())).isoformat()


def _heartbeat_interval_seconds() -> float:
    return max(0.02, min(15.0, _lease_ttl_seconds() / 3.0))


class JobQueueCapacityExceeded(Exception):
    """Raised when active inference / job queue capacity is saturated."""


class ProcessingTimeoutError(TimeoutError):
    """Raised cleanly when investigation processing exceeds PROCESSING_TIMEOUT_SECONDS."""


class InvestigationCancelledError(RuntimeError):
    """Raised at a safe pre-commit boundary when cancellation was requested."""


@dataclass
class ExecutionControl:
    """Thread-safe arbitration state shared between deadline/cancel watchers and worker."""

    operation_id: str | None = None
    deadline: float | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    deadline_exceeded: bool = False
    cancel_requested: bool = False
    phase: str = "running"  # running | cancellation_requested | committing | committed | aborted
    committed_investigation_id: str | None = None
    post_commit_warnings: list[str] = field(default_factory=list)


_ACTIVE_EXECUTION_CONTROL: contextvars.ContextVar[tuple[float | None, threading.Event | None] | None] = (
    contextvars.ContextVar("_ACTIVE_EXECUTION_CONTROL", default=None)
)
_ACTIVE_EXECUTION_CTRL: contextvars.ContextVar[ExecutionControl | None] = (
    contextvars.ContextVar("_ACTIVE_EXECUTION_CTRL", default=None)
)


@contextmanager
def execution_guard(
    *,
    timeout_seconds: float | None = None,
    cancel_event: threading.Event | None = None,
    control: ExecutionControl | None = None,
):
    """Binds a deadline, cooperative cancellation event, ExecutionControl, and DB op-save context."""
    if control is not None:
        deadline = control.deadline
        ev = control.cancel_event
        ctrl = control
    else:
        deadline = (
            (time.monotonic() + timeout_seconds)
            if (timeout_seconds is not None and timeout_seconds > 0)
            else None
        )
        ev = cancel_event or threading.Event()
        ctrl = ExecutionControl(deadline=deadline, cancel_event=ev)
    tok_pair = _ACTIVE_EXECUTION_CONTROL.set((deadline, ev))
    tok_ctrl = _ACTIVE_EXECUTION_CTRL.set(ctrl)
    try:
        with _db.operation_save_context(
            operation_id=ctrl.operation_id,
            is_deadline_exceeded_fn=lambda: ctrl.deadline_exceeded,
            is_cancel_requested_fn=lambda: ctrl.cancel_requested,
        ):
            yield deadline, ev
    finally:
        _ACTIVE_EXECUTION_CTRL.reset(tok_ctrl)
        _ACTIVE_EXECUTION_CONTROL.reset(tok_pair)


def get_execution_guard() -> tuple[float | None, threading.Event | None]:
    val = _ACTIVE_EXECUTION_CONTROL.get()
    return val if val is not None else (None, None)


def get_active_execution_control() -> ExecutionControl | None:
    return _ACTIVE_EXECUTION_CTRL.get()


def get_max_concurrent_inference() -> int:
    try:
        return max(1, int(get_settings().max_concurrent_inference))
    except Exception:
        return 2


def get_active_execution_slots() -> int:
    with _EXEC_LOCK:
        return _ACTIVE_EXEC_SLOTS


def try_acquire_execution_slot(*, timeout: float = 0.0, cancel_event: threading.Event | None = None) -> bool:
    """Acquires one slot from the shared global inference pool; released only on worker exit."""
    cap = get_max_concurrent_inference()
    deadline = time.monotonic() + max(0.0, timeout)
    with _EXEC_COND:
        while _ACTIVE_EXEC_SLOTS >= cap:
            if cancel_event is not None and cancel_event.is_set():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _EXEC_COND.wait(timeout=min(remaining, 0.05))
            cap = get_max_concurrent_inference()
        globals()["_ACTIVE_EXEC_SLOTS"] += 1
        return True


def acquire_execution_slot_blocking(*, cancel_event: threading.Event | None = None) -> bool:
    """Blocks until an execution slot becomes available or cancellation fires."""
    with _EXEC_COND:
        while _ACTIVE_EXEC_SLOTS >= get_max_concurrent_inference():
            if cancel_event is not None and cancel_event.is_set():
                return False
            _EXEC_COND.wait(timeout=0.05)
        globals()["_ACTIVE_EXEC_SLOTS"] += 1
        return True


def release_execution_slot() -> None:
    """Releases a global execution slot inside worker `finally` on thread exit."""
    with _EXEC_COND:
        if _ACTIVE_EXEC_SLOTS > 0:
            globals()["_ACTIVE_EXEC_SLOTS"] -= 1
        _EXEC_COND.notify_all()


def get_inflight_inference_count() -> int:
    """Returns total capacity consumed by active workers + queued operations."""
    with _JOBS_LOCK:
        op_count = sum(
            1
            for j in _JOBS.values()
            if j.worker_active or j.status in ACTIVE_STATUSES
        )
    with _EXEC_LOCK:
        return max(_ACTIVE_EXEC_SLOTS, op_count)


def _sync_active_count_for_limit() -> int:
    """Counts active operations + active workers against unified pool capacity."""
    with _JOBS_LOCK:
        tracked_active = sum(
            1
            for j in _JOBS.values()
            if j.worker_active or j.status in ACTIVE_STATUSES
        )
    with _EXEC_LOCK:
        return max(_ACTIVE_EXEC_SLOTS, tracked_active)


def register_job_handler(job_type: str, handler: Callable[[dict], Any]) -> None:
    """Registers an idempotent handler callable capable of re-executing a job from its stored payload."""
    _JOB_HANDLERS[job_type] = handler


def _sanitize_error_message(err: str) -> str:
    """Strips stack traces, sensitive filesystem paths, and credentials from user-facing error messages."""
    if not err:
        return "Internal job execution error."
    msg = str(err).splitlines()[-1] if "\n" in str(err) else str(err)
    msg = re.sub(r"[A-Za-z]:\\[^:\s]+", "<path>", msg)
    msg = re.sub(r"/[^:\s]+/[^:\s]+", "<path>", msg)
    msg = _db._redact_credentials(msg)
    return msg[:300]


def _get_executor() -> ThreadPoolExecutor:
    global _executor, _executor_max_workers
    target_workers = max(1, get_max_concurrent_inference())
    with _executor_lock:
        if _executor is None or _executor_max_workers != target_workers:
            if _executor is not None:
                _executor.shutdown(wait=False)
            _executor = ThreadPoolExecutor(
                max_workers=target_workers,
                thread_name_prefix="inference-worker",
            )
            _executor_max_workers = target_workers
        return _executor


def get_worker_executor() -> ThreadPoolExecutor:
    """Executor for bounded sync HTTP inference workers so AnyIO/TestClient portals
    returning 504/202 never hang tearing down the default event-loop executor."""
    global _sync_executor, _sync_executor_max_workers
    target_workers = max(2, get_max_concurrent_inference() + 2)
    with _executor_lock:
        if _sync_executor is None or _sync_executor_max_workers < target_workers:
            if _sync_executor is not None:
                _sync_executor.shutdown(wait=False)
            _sync_executor = ThreadPoolExecutor(
                max_workers=target_workers,
                thread_name_prefix="sync-inference-worker",
            )
            _sync_executor_max_workers = target_workers
        return _sync_executor


def shutdown_executor(wait: bool = False) -> None:
    """Shuts down the shared background and sync worker pools."""
    global _executor, _executor_max_workers, _sync_executor, _sync_executor_max_workers
    with _executor_lock:
        if _executor is not None:
            _executor.shutdown(wait=wait, cancel_futures=True)
            _executor = None
            _executor_max_workers = 0
        if _sync_executor is not None:
            _sync_executor.shutdown(wait=wait, cancel_futures=True)
            _sync_executor = None
            _sync_executor_max_workers = 0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_expires_at() -> str:
    try:
        hours = max(1, int(get_settings().operation_ttl_hours))
    except Exception:
        hours = 24
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


@dataclass
class Job:
    id: str
    job_type: str
    status: str = "queued"
    owner: str = "anonymous"
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    started_at: str | None = None
    finished_at: str | None = None
    committing_started_at: str | None = None
    expires_at: str | None = field(default_factory=_default_expires_at)
    progress_stage: str = "queued"
    result_investigation_id: str | None = None
    error: str | None = None
    retry_count: int = 0
    max_retries: int = 0
    payload_json: str | None = None
    idempotency_scope: str | None = None
    idempotency_key: str | None = None
    request_fingerprint: str | None = None
    worker_active: bool = False
    timed_out: bool = False
    deadline_exceeded: bool = False
    cancel_requested: bool = False
    worker_instance_id: str | None = None
    worker_pid: int | None = None
    heartbeat_at: str | None = None
    lease_expires_at: str | None = None
    _future: Future | None = field(default=None, repr=False, compare=False)
    _cancel_event: threading.Event = field(default_factory=threading.Event, repr=False, compare=False)
    _control: ExecutionControl | None = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "operation_id": self.id,
            "job_id": self.id,
            "job_type": self.job_type,
            "operation_type": self.job_type,
            "status": self.status,
            "status_url": f"/api/operations/{self.id}",
            "owner": self.owner,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "started_at": self.started_at,
            "committing_started_at": self.committing_started_at,
            "finished_at": self.finished_at,
            "expires_at": self.expires_at,
            "progress_stage": self.progress_stage,
            "result_investigation_id": self.result_investigation_id,
            "error": self.error,
            "retry_count": self.retry_count,
            "max_retries": self.max_retries,
            "worker_active": bool(self.worker_active),
            "timed_out": bool(self.timed_out),
            "deadline_exceeded": bool(self.deadline_exceeded),
            "cancel_requested": bool(self.cancel_requested),
            "idempotency_key": self.idempotency_key,
            "worker_instance_id": self.worker_instance_id,
            "heartbeat_at": self.heartbeat_at,
            "lease_expires_at": self.lease_expires_at,
            "cancellation_supported": self.status == "queued",
            "worker_termination_supported": False,
        }


def _persist(job: Job, *, sync_jobs_table: bool = True) -> None:
    """Synchronized persistence across both `operations` and `jobs` tables."""
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    is_live = bool(job.worker_active or job.status in ACTIVE_STATUSES)
    if is_live:
        job.heartbeat_at = now_iso
        job.lease_expires_at = _lease_expires_at_iso(now_dt)
        if not job.worker_instance_id:
            job.worker_instance_id = _WORKER_INSTANCE_ID
        if job.worker_pid is None:
            job.worker_pid = _WORKER_PID
    else:
        job.lease_expires_at = None

    op_doc = {
        "id": job.id,
        "owner": job.owner,
        "operation_type": job.job_type,
        "idempotency_scope": job.idempotency_scope,
        "idempotency_key": job.idempotency_key,
        "request_fingerprint": job.request_fingerprint,
        "status": job.status,
        "progress_stage": job.progress_stage,
        "result_investigation_id": job.result_investigation_id,
        "error": job.error,
        "worker_active": job.worker_active,
        "deadline_exceeded": job.deadline_exceeded,
        "cancel_requested": job.cancel_requested,
        "committing_started_at": job.committing_started_at,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
        "finished_at": job.finished_at,
        "expires_at": job.expires_at,
        "worker_instance_id": job.worker_instance_id,
        "worker_pid": job.worker_pid,
        "heartbeat_at": job.heartbeat_at,
        "lease_expires_at": job.lease_expires_at,
    }
    _db.upsert_operation(op_doc)
    if sync_jobs_table:
        _sync_jobs_row_best_effort(job)


def refresh_operation_heartbeat(op_id: str) -> None:
    """Refreshes active worker lease/heartbeat timestamp for multi-worker crash detection."""
    if not op_id:
        return
    with _JOBS_LOCK:
        job = _JOBS.get(op_id)
        is_tracked_worker = _ACTIVE_WORKER_OPS.get(op_id, 0) > 0
        if job is None:
            return
        if not is_tracked_worker and not (job.worker_active or job.status in ACTIVE_STATUSES):
            return
        if job.result_investigation_id is not None:
            return
        now_dt = datetime.now(timezone.utc)
        hb_iso = now_dt.isoformat()
        lease_iso = _lease_expires_at_iso(now_dt)
        job.heartbeat_at = hb_iso
        job.lease_expires_at = lease_iso
        job.updated_at = hb_iso
        worker_id = job.worker_instance_id or _WORKER_INSTANCE_ID
    _db.heartbeat_operation(
        op_id,
        worker_instance_id=worker_id,
        heartbeat_at=hb_iso,
        lease_expires_at=lease_iso,
    )


@contextmanager
def operation_heartbeat(op_id: str | None):
    """Keeps worker lease/heartbeat fresh for the entire lifetime of a live worker thread,
    independent of progress callbacks, HTTP wait deadlines, cancellation, or committing state."""
    if not op_id:
        yield
        return
    with _JOBS_LOCK:
        _ACTIVE_WORKER_OPS[op_id] = _ACTIVE_WORKER_OPS.get(op_id, 0) + 1
    stop_event = threading.Event()

    def _hb_loop() -> None:
        while not stop_event.wait(timeout=_heartbeat_interval_seconds()):
            refresh_operation_heartbeat(op_id)

    hb_thread = threading.Thread(
        target=_hb_loop,
        daemon=True,
        name=f"op-heartbeat-{op_id[:8]}",
    )
    hb_thread.start()
    try:
        yield
    finally:
        stop_event.set()
        hb_thread.join(timeout=1.0)
        with _JOBS_LOCK:
            remaining = _ACTIVE_WORKER_OPS.get(op_id, 0) - 1
            if remaining <= 0:
                _ACTIVE_WORKER_OPS.pop(op_id, None)
            else:
                _ACTIVE_WORKER_OPS[op_id] = remaining


def _sync_jobs_row_best_effort(job: Job) -> None:
    if not get_settings().database_enabled:
        return
    try:
        with _db._connect() as conn:
            conn.execute(
                """INSERT INTO jobs (id, job_type, status, owner, created_at, updated_at, started_at,
                                      finished_at, progress_stage, result_investigation_id, error,
                                      retry_count, max_retries, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     status=CASE
                         WHEN jobs.result_investigation_id IS NOT NULL
                              AND excluded.status NOT IN ('completed', 'completed_after_deadline')
                         THEN jobs.status
                         ELSE excluded.status
                     END,
                     updated_at=excluded.updated_at, started_at=excluded.started_at,
                     finished_at=COALESCE(excluded.finished_at, jobs.finished_at),
                     progress_stage=CASE
                         WHEN jobs.result_investigation_id IS NOT NULL
                              AND excluded.status NOT IN ('completed', 'completed_after_deadline')
                         THEN jobs.progress_stage
                         ELSE excluded.progress_stage
                     END,
                     result_investigation_id=COALESCE(excluded.result_investigation_id, jobs.result_investigation_id),
                     error=CASE
                         WHEN jobs.result_investigation_id IS NOT NULL
                              AND excluded.status NOT IN ('completed', 'completed_after_deadline')
                         THEN jobs.error
                         ELSE excluded.error
                     END,
                     retry_count=excluded.retry_count, max_retries=excluded.max_retries,
                     payload_json=excluded.payload_json""",
                (
                    job.id, job.job_type, job.status, job.owner, job.created_at, job.updated_at, job.started_at,
                    job.finished_at, job.progress_stage, job.result_investigation_id, job.error,
                    job.retry_count, job.max_retries, job.payload_json,
                ),
            )
    except Exception as e:
        _log.warning("job_sync_failed", extra={"job_id": job.id, "error": str(e)})


def reserve_or_find_operation(
    *,
    operation_type: str,
    owner: str,
    status: str = "running",
    progress_stage: str | None = None,
    worker_active: bool = True,
    idempotency_scope: str | None = None,
    idempotency_key: str | None = None,
    request_fingerprint: str | None = None,
    operation_id: str | None = None,
    payload: dict | None = None,
    max_retries: int = 0,
    control: ExecutionControl | None = None,
) -> tuple[str, Job]:
    """Atomically reserve an operation in DB (or retrieve conflicting/active/completed op).

    Returns `(outcome, Job)` where `outcome` is one of:
    `'reserved'`, `'active'`, `'completed'`, `'conflict'`.
    """
    oid = operation_id or str(uuid.uuid4())
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    exp_iso = _default_expires_at()
    lease_iso = _lease_expires_at_iso(now_dt)
    eff_stage = progress_stage or status
    payload_str = json.dumps(payload, default=str) if payload is not None else None

    def _is_local_active(jid: str) -> bool:
        with _JOBS_LOCK:
            if _ACTIVE_WORKER_OPS.get(jid, 0) > 0:
                return True
            j = _JOBS.get(jid)
            return bool(j is not None and (j.worker_active or j.status in ACTIVE_STATUSES))

    # Fast in-process fallback check when persistence DB is disabled
    if not get_settings().database_enabled and idempotency_key:
        with _JOBS_LOCK:
            for existing in _JOBS.values():
                if (
                    existing.owner == (owner or "anonymous")
                    and existing.idempotency_scope == idempotency_scope
                    and existing.idempotency_key == idempotency_key
                ):
                    if (
                        existing.request_fingerprint
                        and request_fingerprint
                        and existing.request_fingerprint != request_fingerprint
                    ):
                        return "conflict", existing
                    if existing.result_investigation_id:
                        return "completed", existing
                    if existing.worker_active or existing.status in ACTIVE_STATUSES:
                        return "active", existing

    res = _db.reserve_operation(
        op_id=oid,
        owner=owner or "anonymous",
        operation_type=operation_type,
        idempotency_scope=idempotency_scope,
        idempotency_key=idempotency_key,
        request_fingerprint=request_fingerprint,
        status=status,
        progress_stage=eff_stage,
        worker_active=worker_active,
        worker_instance_id=_WORKER_INSTANCE_ID,
        worker_pid=_WORKER_PID,
        heartbeat_at=now_iso,
        lease_expires_at=lease_iso,
        expires_at=exp_iso,
        now_iso=now_iso,
        is_local_active_fn=_is_local_active,
    )
    outcome = res["outcome"]
    doc = res["operation"]
    if outcome == "reserved":
        job = Job(
            id=doc["id"],
            job_type=operation_type,
            status=status,
            owner=owner or "anonymous",
            created_at=now_iso,
            updated_at=now_iso,
            started_at=now_iso if status == "running" else None,
            expires_at=exp_iso,
            progress_stage=eff_stage,
            max_retries=max_retries,
            payload_json=payload_str,
            idempotency_scope=idempotency_scope,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
            worker_active=worker_active,
            worker_instance_id=_WORKER_INSTANCE_ID,
            worker_pid=_WORKER_PID,
            heartbeat_at=now_iso,
            lease_expires_at=lease_iso,
            _cancel_event=control.cancel_event if control else threading.Event(),
            _control=control,
        )
        if control is not None:
            control.operation_id = doc["id"]
        with _JOBS_LOCK:
            _JOBS[doc["id"]] = job
        _sync_jobs_row_best_effort(job)
        return "reserved", job

    with _JOBS_LOCK:
        local = _JOBS.get(doc["id"])
    if local is not None:
        return outcome, local
    return outcome, _job_from_db_row(doc)


def release_unstarted_operation(op_id: str) -> None:
    """Deletes an uncommitted reservation when slot acquisition fails before work starts."""
    with _JOBS_LOCK:
        existing = _JOBS.get(op_id)
        if existing is not None and existing.result_investigation_id is None:
            _JOBS.pop(op_id, None)
    _db.delete_operation(op_id)
    if get_settings().database_enabled:
        try:
            with _db._connect() as conn:
                conn.execute("DELETE FROM jobs WHERE id = ? AND result_investigation_id IS NULL", (op_id,))
        except Exception:
            pass


def enter_commit_phase(inv_id: str | None = None) -> bool:
    """Atomically arbitrates entering the DB commit boundary vs pending cancel/timeout."""
    ctrl = get_active_execution_control()
    if ctrl is None:
        return True
    op_to_persist: Job | None = None
    with ctrl.lock:
        now_mono = time.monotonic()
        timed_out_now = bool(
            ctrl.deadline_exceeded
            or (ctrl.deadline is not None and now_mono >= ctrl.deadline)
        )
        cancelled_now = bool(ctrl.cancel_event.is_set() or ctrl.cancel_requested)
        if timed_out_now or cancelled_now:
            ctrl.phase = "aborted"
            if timed_out_now:
                ctrl.deadline_exceeded = True
                raise ProcessingTimeoutError("Processing exceeded configured timeout before commit.")
            raise InvestigationCancelledError("Operation cancelled cooperatively before commit.")

        ctrl.phase = "committing"
        if ctrl.operation_id:
            with _JOBS_LOCK:
                job = _JOBS.get(ctrl.operation_id)
                if job is not None:
                    now_ts = _now()
                    job.status = "committing"
                    job.committing_started_at = now_ts
                    job.updated_at = now_ts
                    job.progress_stage = "committing"
                    op_to_persist = job
    if op_to_persist is not None:
        _persist(op_to_persist)
    return True


def record_commit_result(inv_id: str, warnings: list[str] | None = None) -> None:
    """Records a completed durable DB commit so late deadlines never erase the result."""
    ctrl = get_active_execution_control()
    if ctrl is None:
        return
    op_to_persist: Job | None = None
    with ctrl.lock:
        ctrl.phase = "committed"
        ctrl.committed_investigation_id = inv_id
        ctrl.post_commit_warnings = list(warnings or [])
        if ctrl.operation_id:
            with _JOBS_LOCK:
                job = _JOBS.get(ctrl.operation_id)
                if job is not None:
                    job.result_investigation_id = inv_id
                    job.updated_at = _now()
                    op_to_persist = job
    if op_to_persist is not None:
        _persist(op_to_persist)


def handle_deadline_expiry(ctrl: ExecutionControl, timeout_s: float) -> str:
    """Handles deadline expiration atomically against active commit state."""
    op_to_persist: Job | None = None
    with ctrl.lock:
        if ctrl.phase == "committed":
            ctrl.deadline_exceeded = True
            return "committed"
        if ctrl.phase == "committing":
            ctrl.deadline_exceeded = True
            if ctrl.operation_id:
                with _JOBS_LOCK:
                    job = _JOBS.get(ctrl.operation_id)
                    if job is not None:
                        job.deadline_exceeded = True
                        job.updated_at = _now()
                        op_to_persist = job
            phase_out = "committing"
        else:
            ctrl.deadline_exceeded = True
            ctrl.cancel_requested = True
            ctrl.cancel_event.set()
            ctrl.phase = "cancellation_requested"
            if ctrl.operation_id:
                with _JOBS_LOCK:
                    job = _JOBS.get(ctrl.operation_id)
                    if job is not None and job.status in ("queued", "running", "cancellation_requested"):
                        now_ts = _now()
                        job.timed_out = True
                        job.deadline_exceeded = True
                        job.cancel_requested = True
                        job.status = "cancellation_requested"
                        job.updated_at = now_ts
                        job.progress_stage = "deadline_exceeded_waiting_for_worker"
                        job.error = (
                            f"Processing exceeded the {timeout_s:.1f}s timeout; waiting for active "
                            "worker to reach a safe exit checkpoint."
                        )
                        op_to_persist = job
            phase_out = "cancellation_requested"
    if op_to_persist is not None:
        _persist(op_to_persist)
    return phase_out


def create_sync_operation(
    *,
    operation_type: str,
    owner: str,
    operation_id: str | None = None,
    idempotency_scope: str | None = None,
    idempotency_key: str | None = None,
    request_fingerprint: str | None = None,
    control: ExecutionControl | None = None,
) -> Job:
    """Creates a tracked operation record for a synchronous inference request."""
    oid = operation_id or str(uuid.uuid4())
    now_dt = datetime.now(timezone.utc)
    now_ts = now_dt.isoformat()
    job = Job(
        id=oid,
        job_type=operation_type,
        status="running",
        owner=owner or "anonymous",
        created_at=now_ts,
        updated_at=now_ts,
        started_at=now_ts,
        progress_stage="running",
        idempotency_scope=idempotency_scope,
        idempotency_key=idempotency_key,
        request_fingerprint=request_fingerprint,
        worker_active=True,
        worker_instance_id=_WORKER_INSTANCE_ID,
        worker_pid=_WORKER_PID,
        heartbeat_at=now_ts,
        lease_expires_at=_lease_expires_at_iso(now_dt),
        _cancel_event=control.cancel_event if control else threading.Event(),
        _control=control,
    )
    if control is not None:
        control.operation_id = oid
    with _JOBS_LOCK:
        _JOBS[oid] = job
    _persist(job, sync_jobs_table=True)
    return job


def _committed_inv_id_for_op(op_id: str, local_committed_id: str | None) -> str | None:
    if local_committed_id:
        return local_committed_id
    db_row = _db.get_operation(op_id)
    if db_row is None:
        return None
    val = db_row.get("result_investigation_id") or db_row.get("_linked_investigation_id")
    return str(val) if val else None


def finalize_sync_operation(
    op_id: str,
    *,
    result_investigation_id: str | None = None,
    error: str | None = None,
    control: ExecutionControl | None = None,
) -> None:
    """Finalizes a synchronous operation only once its worker thread actually exits."""
    with _JOBS_LOCK:
        job = _JOBS.get(op_id)
        if job is None:
            return
        now_ts = _now()
        ctrl = control or job._control
        local_committed_id = result_investigation_id or (ctrl.committed_investigation_id if ctrl else None) or job.result_investigation_id
    committed_id = _committed_inv_id_for_op(op_id, local_committed_id)
    with _JOBS_LOCK:
        job = _JOBS.get(op_id)
        if job is None:
            return
        ctrl = control or job._control
        deadline_hit = bool((ctrl and ctrl.deadline_exceeded) or job.deadline_exceeded or job.timed_out)
        cancel_hit = bool((ctrl and ctrl.cancel_requested) or job.cancel_requested)

        if committed_id:
            job.result_investigation_id = committed_id
            job.status = "completed_after_deadline" if (deadline_hit or cancel_hit) else "completed"
            job.progress_stage = job.status
            job.error = None
            job.timed_out = deadline_hit
        elif deadline_hit:
            job.status = "timed_out"
            job.timed_out = True
            job.progress_stage = "timed_out"
            if error:
                job.error = _sanitize_error_message(error)
        elif cancel_hit:
            job.status = "cancelled"
            job.progress_stage = "cancelled"
            job.error = _sanitize_error_message(error) if error else "Operation cancelled before commit."
        elif error:
            job.status = "failed"
            job.progress_stage = "failed"
            job.error = _sanitize_error_message(error)
        else:
            job.status = "completed"
            job.progress_stage = "completed"

        job.worker_active = False
        job.updated_at = now_ts
        job.finished_at = now_ts
        snapshot = job
    _persist(snapshot, sync_jobs_table=True)


def _run(job: Job, fn: Callable[[], Any], *, holds_exec_slot: bool = False) -> None:
    slot_held = holds_exec_slot
    ctrl = job._control
    if ctrl is None:
        ctrl = ExecutionControl(operation_id=job.id, cancel_event=job._cancel_event)
        job._control = ctrl
    ctrl.operation_id = job.id

    with _JOBS_LOCK:
        if job.status == "cancelled" or job._cancel_event.is_set():
            job.status = "cancelled"
            job.progress_stage = "cancelled"
            job.worker_active = False
            job.finished_at = _now()
            job.updated_at = job.finished_at
            if slot_held:
                release_execution_slot()
                slot_held = False
            _persist(job)
            return
        timeout_s = float(get_settings().processing_timeout_seconds or 0.0)
        ctrl.deadline = (time.monotonic() + timeout_s) if timeout_s > 0 else None
        now_ts = _now()
        job.status = "running"
        job.started_at = now_ts
        job.updated_at = now_ts
        job.progress_stage = "running"
        job.worker_active = True
    _persist(job)

    watchdog_stop = threading.Event()
    watchdog_thread: threading.Thread | None = None
    if ctrl.deadline is not None:
        def _watchdog():
            while not watchdog_stop.is_set():
                remaining = (ctrl.deadline or 0.0) - time.monotonic()
                if remaining <= 0:
                    handle_deadline_expiry(ctrl, timeout_s)
                    return
                watchdog_stop.wait(timeout=min(remaining, 0.05))

        watchdog_thread = threading.Thread(target=_watchdog, daemon=True, name=f"op-watchdog-{job.id[:8]}")
        watchdog_thread.start()

    try:
        with operation_heartbeat(job.id):
            if not slot_held:
                if not acquire_execution_slot_blocking(cancel_event=ctrl.cancel_event):
                    raise InvestigationCancelledError("Job cancelled while waiting for execution slot.")
                slot_held = True
            with execution_guard(control=ctrl):
                res = fn()
        if getattr(res, "persisted", None) is False and get_settings().database_enabled:
            # Only the id reaches the caller, and nothing can be loaded with it.
            raise _db.PersistenceError("The analysis finished, but its result could not be saved. Please run it again.")
        with _JOBS_LOCK:
            committed_id = getattr(res, "id", None) or ctrl.committed_investigation_id or job.result_investigation_id
            deadline_hit = bool(ctrl.deadline_exceeded or job.deadline_exceeded or job.timed_out)
            cancel_hit = bool(ctrl.cancel_requested or job.cancel_requested)
            now_ts = _now()
            if committed_id:
                job.result_investigation_id = str(committed_id)
                job.status = "completed_after_deadline" if (deadline_hit or cancel_hit) else "completed"
                job.progress_stage = job.status
                job.error = None
            elif cancel_hit and not deadline_hit:
                job.status = "cancelled"
                job.progress_stage = "cancelled"
                job.error = "Job cancelled before completing investigation."
            elif deadline_hit:
                job.status = "timed_out"
                job.timed_out = True
                job.progress_stage = "timed_out"
            else:
                job.status = "completed"
                job.progress_stage = "completed"
            job.finished_at = now_ts
            job.updated_at = now_ts
            job.worker_active = False
    except ProcessingTimeoutError as exc:
        with _JOBS_LOCK:
            now_ts = _now()
            if ctrl.committed_investigation_id:
                job.result_investigation_id = ctrl.committed_investigation_id
                job.status = "completed_after_deadline"
                job.progress_stage = "completed_after_deadline"
                job.error = None
            else:
                job.status = "timed_out"
                job.timed_out = True
                job.deadline_exceeded = True
                job.progress_stage = "timed_out"
                job.error = _sanitize_error_message(str(exc))
            job.finished_at = now_ts
            job.updated_at = now_ts
            job.worker_active = False
    except InvestigationCancelledError as exc:
        with _JOBS_LOCK:
            now_ts = _now()
            if ctrl.committed_investigation_id:
                job.result_investigation_id = ctrl.committed_investigation_id
                job.status = "completed_after_deadline"
                job.progress_stage = "completed_after_deadline"
                job.error = None
            elif ctrl.deadline_exceeded or job.deadline_exceeded:
                job.status = "timed_out"
                job.timed_out = True
                job.progress_stage = "timed_out"
                job.error = _sanitize_error_message(str(exc))
            else:
                job.status = "cancelled"
                job.progress_stage = "cancelled"
                job.error = _sanitize_error_message(str(exc))
            job.finished_at = now_ts
            job.updated_at = now_ts
            job.worker_active = False
    except Exception as e:
        db_committed = _committed_inv_id_for_op(job.id, ctrl.committed_investigation_id)
        with _JOBS_LOCK:
            now_ts = _now()
            if db_committed:
                job.result_investigation_id = db_committed
                job.status = "completed_after_deadline" if (ctrl.deadline_exceeded or ctrl.cancel_requested) else "completed"
                job.progress_stage = job.status
                job.error = None
            elif ctrl.deadline_exceeded or job.deadline_exceeded:
                job.status = "timed_out"
                job.timed_out = True
                job.progress_stage = "timed_out"
                job.error = _sanitize_error_message(str(e))
            elif ctrl.cancel_requested or job.cancel_requested:
                job.status = "cancelled"
                job.progress_stage = "cancelled"
                job.error = _sanitize_error_message(str(e))
            else:
                job.status = "failed"
                job.progress_stage = "failed"
                job.error = _sanitize_error_message(str(e))
            job.finished_at = now_ts
            job.updated_at = now_ts
            job.worker_active = False
    finally:
        watchdog_stop.set()
        if watchdog_thread is not None:
            watchdog_thread.join(timeout=0.5)
        if slot_held:
            release_execution_slot()
        with _JOBS_LOCK:
            job.worker_active = False
        _persist(job)


def update_job_progress(job_id: str, stage: str) -> None:
    """Best-effort live progress stage + worker lease heartbeat update."""
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return
        if job.status in ("queued", "running"):
            now_dt = datetime.now(timezone.utc)
            job.progress_stage = stage
            job.updated_at = now_dt.isoformat()
            job.heartbeat_at = job.updated_at
            job.lease_expires_at = _lease_expires_at_iso(now_dt)
            snapshot = job
        else:
            return
    _persist(snapshot)


def submit_job(
    job_type: str,
    fn: Callable[[], Any],
    *,
    owner: str = "anonymous",
    job_id: str | None = None,
    payload: dict | None = None,
    max_retries: int = 0,
    enforce_shared_capacity: bool = False,
    idempotency_scope: str | None = None,
    idempotency_key: str | None = None,
    request_fingerprint: str | None = None,
    reserved_job: Job | None = None,
) -> Job:
    """Enqueues a background job under unified capacity enforcement."""
    holds_slot = False
    if enforce_shared_capacity:
        holds_slot = try_acquire_execution_slot(timeout=0.05)
        if not holds_slot:
            cap = get_max_concurrent_inference()
            raise JobQueueCapacityExceeded(
                f"Inference capacity busy ({cap} concurrent workers active); please retry shortly."
            )

    try:
        if reserved_job is not None:
            job = reserved_job
            ctrl = job._control or ExecutionControl(operation_id=job.id, cancel_event=job._cancel_event)
            job._control = ctrl
            if payload is not None:
                job.payload_json = json.dumps(payload, default=str)
            job.max_retries = max_retries
            job.worker_active = holds_slot
        else:
            jid = job_id or str(uuid.uuid4())
            payload_str = json.dumps(payload, default=str) if payload is not None else None
            now_dt = datetime.now(timezone.utc)
            now_iso = now_dt.isoformat()
            ctrl = ExecutionControl(operation_id=jid)
            job = Job(
                id=jid,
                job_type=job_type,
                owner=owner or "anonymous",
                created_at=now_iso,
                updated_at=now_iso,
                progress_stage="queued",
                max_retries=max_retries,
                payload_json=payload_str,
                idempotency_scope=idempotency_scope,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
                worker_active=holds_slot,
                worker_instance_id=_WORKER_INSTANCE_ID,
                worker_pid=_WORKER_PID,
                heartbeat_at=now_iso,
                lease_expires_at=_lease_expires_at_iso(now_dt),
                _cancel_event=ctrl.cancel_event,
                _control=ctrl,
            )
        with _JOBS_LOCK:    # count and add in one step, or simultaneous submissions can all take the last place
            total_active = sum(1 for j in _JOBS.values() if j.status in ACTIVE_STATUSES or j.worker_active)
            if total_active >= MAX_CONCURRENT_ACTIVE_JOBS:
                raise JobQueueCapacityExceeded(
                    f"Active job queue capacity reached ({MAX_CONCURRENT_ACTIVE_JOBS}); retry shortly."
                )
            _JOBS[job.id] = job
        if reserved_job is None:
            _persist(job)
        job._future = _get_executor().submit(_run, job, fn, holds_exec_slot=holds_slot)
        return job
    except Exception:
        if holds_slot:
            release_execution_slot()
        raise


def _job_from_db_row(row: dict[str, Any]) -> Job:
    """Pure read-only projection from a DB row (never mutates DB state on GET)."""
    raw_status = str(row.get("status") or "interrupted")
    deadline_exceeded = bool(row.get("deadline_exceeded"))
    cancel_requested = bool(row.get("cancel_requested"))
    res_inv_id = row.get("result_investigation_id") or row.get("_linked_investigation_id")
    err = row.get("error")
    progress_stage = row.get("progress_stage") or raw_status
    worker_active = bool(row.get("worker_active"))
    row_worker_id = row.get("worker_instance_id")
    row_lease = row.get("lease_expires_at")
    now_iso = _now()

    if res_inv_id:
        eff_status = "completed_after_deadline" if (deadline_exceeded or cancel_requested) else "completed"
        progress_stage = eff_status
        worker_active = False
        err = None
    elif raw_status in ACTIVE_STATUSES:
        # Distinguish live foreign workers holding a fresh lease from stale/dead workers.
        foreign_worker_live = bool(
            row_worker_id
            and row_worker_id != _WORKER_INSTANCE_ID
            and row_lease
            and str(row_lease) >= now_iso
        )
        if foreign_worker_live:
            eff_status = raw_status
        else:
            eff_status = "interrupted"
            progress_stage = "interrupted"
            worker_active = False
            err = err or "Background job was interrupted by a server restart before completing."
    else:
        eff_status = raw_status

    return Job(
        id=row["id"],
        job_type=row.get("operation_type") or row.get("job_type") or "investigation",
        status=eff_status,
        owner=row.get("owner") or "anonymous",
        created_at=row.get("created_at") or _now(),
        updated_at=row.get("updated_at") or row.get("created_at") or _now(),
        started_at=row.get("started_at"),
        finished_at=row.get("finished_at"),
        committing_started_at=row.get("committing_started_at"),
        expires_at=row.get("expires_at"),
        progress_stage=progress_stage,
        result_investigation_id=res_inv_id,
        error=err,
        retry_count=int(row.get("retry_count") or 0),
        max_retries=int(row.get("max_retries") or 0),
        payload_json=row.get("payload_json"),
        idempotency_scope=row.get("idempotency_scope"),
        idempotency_key=row.get("idempotency_key"),
        request_fingerprint=row.get("request_fingerprint"),
        worker_active=worker_active,
        timed_out=bool(eff_status == "timed_out" or deadline_exceeded),
        deadline_exceeded=deadline_exceeded,
        cancel_requested=cancel_requested,
        worker_instance_id=row_worker_id,
        worker_pid=row.get("worker_pid"),
        heartbeat_at=row.get("heartbeat_at"),
        lease_expires_at=row_lease,
    )


def get_job(job_id: str) -> Job | None:
    """Strictly read-only operation/job lookup across memory and DB."""
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
    if job is not None:
        return job

    op_row = _db.get_operation(job_id)
    if op_row is not None:
        return _job_from_db_row(op_row)

    if not get_settings().database_enabled:
        return None
    try:
        with _db._sqlite_connect_options(read_only=True, busy_timeout_s=0.5), _db._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            doc = dict(row)
            if not doc.get("result_investigation_id"):
                linked = _db._find_linked_investigation_id_tx(conn, job_id)
                if linked:
                    doc["_linked_investigation_id"] = linked
            return _job_from_db_row(doc)
    except Exception:
        return None


def get_operation(op_id: str) -> Job | None:
    return get_job(op_id)


def find_existing_idempotent_operation(
    *,
    owner: str,
    scope: str,
    idempotency_key: str,
) -> Job | None:
    if not idempotency_key:
        return None
    norm_owner = owner or "anonymous"
    now_iso = _now()
    with _JOBS_LOCK:
        for job in _JOBS.values():
            if (
                job.owner == norm_owner
                and job.idempotency_scope == scope
                and job.idempotency_key == idempotency_key
            ):
                if (
                    job.expires_at
                    and job.expires_at < now_iso
                    and not job.worker_active
                    and job.status not in ACTIVE_STATUSES
                ):
                    continue
                return job
    row = _db.find_operation_by_idempotency(
        owner=norm_owner,
        scope=scope,
        idempotency_key=idempotency_key,
        now_iso=now_iso,
    )
    if row is None:
        return None
    return _job_from_db_row(row)


def reclaim_failed_idempotent_operation(job_id: str) -> None:
    """Removes a cleanly aborted (uncommitted, worker-inactive) idempotent operation so retry runs cleanly."""
    with _JOBS_LOCK:
        existing = _JOBS.get(job_id)
        if existing is not None and not existing.worker_active and existing.result_investigation_id is None:
            _JOBS.pop(job_id, None)
    _db.delete_operation(job_id)


def cancel_job(job_id: str) -> bool:
    """Best-effort truthful cancellation across queued, running, and committing states."""
    job_to_persist: Job | None = None
    cancelled = False
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return False
        ctrl = job._control
        if ctrl is not None:
            with ctrl.lock:
                if ctrl.phase in ("committing", "committed") or job.status == "committing":
                    return False
                if job.status == "queued":
                    job.status = "cancelled"
                    job.progress_stage = "cancelled"
                    job.cancel_requested = True
                    job.worker_active = False
                    job.finished_at = _now()
                    job.updated_at = job.finished_at
                    job.error = "Job cancelled before execution started."
                    job._cancel_event.set()
                    ctrl.cancel_requested = True
                    ctrl.phase = "aborted"
                    cancelled = True
                    job_to_persist = job
                elif job.status in ("running", "cancellation_requested"):
                    job._cancel_event.set()
                    ctrl.cancel_requested = True
                    ctrl.phase = "cancellation_requested"
                    job.cancel_requested = True
                    job.status = "cancellation_requested"
                    job.progress_stage = "cancellation_requested"
                    job.updated_at = _now()
                    job.error = "Cancellation requested; waiting for worker to unwind cleanly."
                    cancelled = False
                    job_to_persist = job
        else:
            if job.status == "queued":
                job.status = "cancelled"
                job.progress_stage = "cancelled"
                job.cancel_requested = True
                job.worker_active = False
                job.finished_at = _now()
                job.updated_at = job.finished_at
                cancelled = True
                job_to_persist = job
            elif job.status in ("running", "cancellation_requested"):
                job._cancel_event.set()
                job.cancel_requested = True
                job.status = "cancellation_requested"
                job.progress_stage = "cancellation_requested"
                job.updated_at = _now()
                cancelled = False
                job_to_persist = job
    if job_to_persist is not None:
        _persist(job_to_persist)
    return cancelled


def cancel_job_with_details(job_id: str) -> dict[str, Any]:
    """Returns truthful cancellation disposition for `/api/jobs/{id}/cancel` and `/api/operations/{id}/cancel`."""
    cancelled = cancel_job(job_id)
    job = get_job(job_id)
    status = job.status if job else "unknown"
    cancel_requested = bool(getattr(job, "cancel_requested", False))
    worker_active = bool(getattr(job, "worker_active", False))
    if cancelled:
        detail = "Queued operation cancelled before execution started."
    elif status == "committing":
        detail = (
            "Operation is already committing to persistent storage and cannot be aborted "
            "without risking partial state."
        )
    elif status == "cancellation_requested":
        detail = (
            "Cooperative cancellation requested while worker is still executing; status "
            "remains 'cancellation_requested' until the worker reaches a safe checkpoint and exits."
        )
    elif status in TERMINAL_STATUSES:
        detail = f"Operation already finished with status '{status}'."
    else:
        detail = f"Operation state is '{status}'."
    return {
        "cancelled": cancelled,
        "cancel_requested": cancel_requested,
        "cancellation_supported": bool(cancelled or status == "queued"),
        "worker_termination_supported": False,
        "worker_active": worker_active,
        "status": status,
        "detail": detail,
        "job": job.to_dict() if job else None,
    }


def _reconcile_table_rows_on_restart(
    *,
    conn,
    table_name: str,
    now_iso: str,
    summary: dict[str, int],
    rows_to_retry: list[dict[str, Any]],
    live_op_ids: set[str],
) -> None:
    rows = conn.execute(
        f"SELECT * FROM {table_name} WHERE status IN ('queued', 'running', 'cancellation_requested', 'committing')"
    ).fetchall()
    for raw in rows:
        doc = dict(raw)
        op_id = str(doc["id"])

        with _JOBS_LOCK:
            local_live = _ACTIVE_WORKER_OPS.get(op_id, 0) > 0 or (
                op_id in _JOBS and (_JOBS[op_id].worker_active or _JOBS[op_id].status in ACTIVE_STATUSES)
            )
        if local_live or op_id in live_op_ids:
            continue

        row_worker_id = doc.get("worker_instance_id")
        row_lease = doc.get("lease_expires_at")
        foreign_live = bool(
            row_worker_id
            and row_worker_id != _WORKER_INSTANCE_ID
            and row_lease
            and str(row_lease) >= now_iso
        )
        if foreign_live:
            live_op_ids.add(op_id)
            summary["skipped_live"] += 1
            continue

        linked_inv_id = doc.get("result_investigation_id") or _db._find_linked_investigation_id_tx(conn, op_id)
        if linked_inv_id:
            _db._finalize_operation_and_job_in_tx(
                conn,
                inv_id=str(linked_inv_id),
                op_id=op_id,
                now_iso=now_iso,
            )
            summary["reconciled_completed"] += 1
            continue

        # Legacy retryable jobs from `jobs` table when handler & retry budget remain
        if table_name == "jobs":
            payload_json = doc.get("payload_json")
            job_type = doc.get("job_type")
            retry_count = int(doc.get("retry_count") or 0)
            max_retries = int(doc.get("max_retries") or 0)
            status = str(doc.get("status") or "")
            if (
                payload_json
                and job_type in _JOB_HANDLERS
                and retry_count < max_retries
                and status != "committing"
            ):
                try:
                    payload = json.loads(payload_json)
                    rows_to_retry.append({"doc": doc, "payload": payload})
                    continue
                except Exception:
                    pass

        msg = "Background job was interrupted by a server restart before completing."
        conn.execute(
            """UPDATE operations
               SET status = 'interrupted',
                   progress_stage = 'interrupted',
                   error = COALESCE(error, ?),
                   worker_active = 0,
                   updated_at = ?,
                   finished_at = COALESCE(finished_at, ?),
                   lease_expires_at = NULL
               WHERE id = ? AND result_investigation_id IS NULL""",
            (msg, now_iso, now_iso, op_id),
        )
        conn.execute(
            """UPDATE jobs
               SET status = 'interrupted',
                   progress_stage = 'interrupted',
                   error = COALESCE(error, ?),
                   updated_at = ?,
                   finished_at = COALESCE(finished_at, ?)
               WHERE id = ? AND result_investigation_id IS NULL""",
            (msg, now_iso, now_iso, op_id),
        )
        summary["marked_interrupted"] += 1


def recover_interrupted_jobs() -> dict[str, int]:
    """Reconciles incomplete operations/jobs after a restart without clobbering committed work."""
    summary = {
        "recovered_retried": 0,
        "marked_interrupted": 0,
        "reconciled_completed": 0,
        "skipped_live": 0,
    }
    now_iso = _now()
    rows_to_retry: list[dict[str, Any]] = []
    try:
        if not get_settings().database_enabled:
            return summary
        with _db._connect() as conn:
            live_op_ids: set[str] = set()
            # Scan `operations` first so committed/live ops reconcile before checking `jobs`.
            _reconcile_table_rows_on_restart(
                conn=conn,
                table_name="operations",
                now_iso=now_iso,
                summary=summary,
                rows_to_retry=[],
                live_op_ids=live_op_ids,
            )
            _reconcile_table_rows_on_restart(
                conn=conn,
                table_name="jobs",
                now_iso=now_iso,
                summary=summary,
                rows_to_retry=rows_to_retry,
                live_op_ids=live_op_ids,
            )
    except Exception as e:
        _log.warning("recover_interrupted_jobs_failed", extra={"error": str(e)})
        return summary

    for item in rows_to_retry:
        row = item["doc"]
        payload = item["payload"]
        jid = row["id"]
        job_type = row["job_type"]
        handler = _JOB_HANDLERS[job_type]
        new_retry = int(row.get("retry_count") or 0) + 1
        job = Job(
            id=jid,
            job_type=job_type,
            status="queued",
            owner=row.get("owner") or "anonymous",
            created_at=row.get("created_at") or _now(),
            updated_at=_now(),
            progress_stage="retrying_after_restart",
            retry_count=new_retry,
            max_retries=int(row.get("max_retries") or 0),
            payload_json=row.get("payload_json"),
            worker_instance_id=_WORKER_INSTANCE_ID,
            worker_pid=_WORKER_PID,
        )
        with _JOBS_LOCK:
            _JOBS[jid] = job
        _persist(job)
        try:
            job._future = _get_executor().submit(_run, job, lambda p=payload, h=handler: h(p))
            summary["recovered_retried"] += 1
        except Exception as e:
            job.status = "interrupted"
            job.error = _sanitize_error_message(f"Retry scheduling failed after restart: {e}")
            job.finished_at = _now()
            _persist(job)
            summary["marked_interrupted"] += 1

    _db.prune_expired_operations(_now())
    return summary


def cleanup_abandoned_jobs(max_age_hours: float = 24.0) -> int:
    """Removes finished, non-active operations/jobs older than `max_age_hours`."""
    now_dt = datetime.now(timezone.utc)
    cutoff = now_dt.timestamp() - max_age_hours * 3600
    removed = 0
    with _JOBS_LOCK:
        for jid in list(_JOBS.keys()):
            job = _JOBS[jid]
            if job.worker_active or job.status in ACTIVE_STATUSES:
                continue
            if job.status in TERMINAL_STATUSES and job.finished_at:
                try:
                    dt = datetime.fromisoformat(job.finished_at)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if dt.timestamp() < cutoff:
                        del _JOBS[jid]
                        removed += 1
                except Exception:
                    pass
    _db.prune_expired_operations(now_dt.isoformat())
    return removed
