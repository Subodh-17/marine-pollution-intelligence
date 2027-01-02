"""
Content-addressed, reference-aware SAR PNG artifact storage and retention (CP-01 / CP-01.1 / CP-01.2 / CP-01.3).

Stores rendered grayscale/overlay PNG images outside `investigations.data_json`
under `<ARTIFACTS_DIR>/blobs/<sha256[:2]>/<sha256>.png`.

Lock Hierarchy Invariant (RB-01 / RB-02):
  1. `_MAINT_LOCK` (`threading.Lock`, serializes maintenance prunes / deep scrubs in-process
     WITHOUT ever blocking `store_png_bytes()` writers).
  2. `_LEASE_LOCK` (`threading.Lock`, microsecond protection of `_INFLIGHT_LEASES`).
  3. `_ARTIFACT_LOCK` (`threading.RLock`, in-process) -> `<ARTIFACTS_DIR>/.retention.lock`
     (OS inter-process lock via `msvcrt.locking` / `fcntl.flock`). Held ONLY for:
       - `store_png_bytes()`: temp write + reparse re-check + `os.replace` (~1-5 ms).
       - `prune_artifacts()` unlink phase: fast lease refresh + optional DB delta re-check
         + confined `unlink` (~1-10 ms common case).
  4. DB read (`db.collect_persisted_artifact_refs()`) & full-store SHA-256 hashing ALWAYS
     run OUTSIDE `_ARTIFACT_LOCK` / `.retention.lock` so maintenance never starves stores.
     During `prune_artifacts()`, if DB change signature advances while candidates await
     deletion, references are re-verified inside the brief unlink lock (zero TOCTOU loss
     even at `grace_seconds=0`).

In-Flight Pre-Commit Lease Protocol (RB-01):
  Both `orchestrator.run_investigation()` and `db.save_investigation()` acquire an
  explicit lease (`acquire_artifact_lease`, backed both in-memory and in
  `<ARTIFACTS_DIR>/.leases/<lease_id>.json` for multi-worker safety) BEFORE calling
  `store_png_bytes()`, and release it in a `finally:` block only AFTER DB commit or
  optional-fallback completion. No prune (at any `grace_seconds`) can evict leased SHAs.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import copy
import errno
import hashlib
import io
import json
import math
import os
import re
import stat
import struct
import threading
import time
import uuid
import zlib

from PIL import Image

from app.config import get_settings
from app.logging_config import get_logger

_log = get_logger("persistence.artifacts")

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_DATA_URI_PREFIX = "data:image/png;base64,"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_PNG_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_MAX_VERIFY_PIXEL_COUNT = 64_000_000  # bounds decompression memory (< ~256 MB)

IMAGERY_KINDS: dict[str, str] = {
    "original": "original_image",
    "processed": "processed_image",
    "overlay": "detection_overlay",
}

_MAINT_LOCK = threading.Lock()
_PRUNE_COALESCE_LOCK = threading.Lock()
_LAST_COALESCED_PRUNE_TS: float = 0.0
_PRUNE_COALESCE_SECONDS: float = 2.0

_ARTIFACT_LOCK = threading.RLock()
_LEASE_LOCK = threading.RLock()
_INFLIGHT_LEASES: dict[str, tuple[str, set[str], float]] = {}

_STATUS_LOCK = threading.Lock()
_LAST_RETENTION_STATUS: dict | None = None

_HEALTH_CACHE_LOCK = threading.Lock()
_HEALTH_GEN: int = 0
_HEALTH_CACHE: dict[tuple, tuple[float, int, dict]] = {}
_HEALTH_INFLIGHT: dict[tuple, threading.Event] = {}
_HEALTH_CACHE_TTL_SECONDS = 15.0

_LOCK_METRICS_LOCK = threading.Lock()
_LOCK_WAIT_MS: list[float] = []
_LOCK_HOLD_MS: list[float] = []
_MAINT_WAIT_MS: list[float] = []
_MAINT_HOLD_MS: list[float] = []
_LEASE_WAIT_MS: list[float] = []
_LEASE_HOLD_MS: list[float] = []
_RENEW_LATENCY_MS: list[float] = []
_OWNER_LOCK_ACQ_MS: list[float] = []
_OWNER_LOCK_REL_MS: list[float] = []
_LOCK_TIMEOUTS: int = 0
_LEASE_TIMEOUTS: int = 0
_LOCK_RETRIES: int = 0
_FS_RETRIES: int = 0
_OWNER_LIVENESS_SKIPS: int = 0
_OWNER_LOCKS_CLEANED: int = 0
_OWNER_LOCK_PROBE_ERRORS: int = 0
_LONG_LIVED_OWNER_PINS: int = 0
_MAX_EXPIRED_LIVE_PIN_SECONDS: float = 0.0
_LONG_LIVED_WARNINGS_EMITTED: int = 0
_LONG_LIVED_WARNINGS_SUPPRESSED: int = 0
_LONG_LIVED_WARN_COOLDOWN_SECONDS: float = 300.0
_LONG_LIVED_WARN_STATE: dict[str, tuple[float, int, float]] = {}  # lease_id -> (last_warn_mono, tier, warn_threshold)
_OWNER_LOCK_HANDLES: dict[str, tuple[str, str, object, int]] = {}  # lease_id -> (norm_root, lock_path, fh, pid)
_HELD_ROOT_LOCKS = threading.local()
_LEASE_SCAN_CTX = threading.local()

OWNER_STATE_ALIVE = "alive"
OWNER_STATE_FREE = "free"
OWNER_STATE_MISSING = "missing"
OWNER_STATE_UNKNOWN = "unknown"

_DEFAULT_LEASE_TTL_SECONDS: float = 600.0
_MAX_LEASE_TTL_SECONDS: float = 3600.0
_MALFORMED_LEASE_QUARANTINE_SECONDS: float = 3600.0
_TRANSIENT_WINERRORS: frozenset[int] = frozenset({5, 32, 33})  # ACCESS_DENIED, SHARING_VIOLATION, LOCK_VIOLATION
_FS_RETRY_MAX_ATTEMPTS: int = 8
_FS_RETRY_BASE_SLEEP_SECONDS: float = 0.01
_FS_RETRY_MAX_SLEEP_SECONDS: float = 0.16
_LEASE_RENEWAL_THREADS_LOCK = threading.Lock()
_LEASE_RENEWAL_REGISTRY: dict[str, tuple[str | None, float, float]] = {}  # lease_id -> (root_or_none, ttl_s, next_renew_at)
_LEASE_RENEWAL_STOP = threading.Event()
_LEASE_RENEWAL_WAKE = threading.Event()
_LEASE_RENEWAL_THREAD: threading.Thread | None = None


class LeaseValidationError(RuntimeError):
    """Raised when `.leases` or a lease file is corrupt, expired-invalid, or unsafe."""

    def __init__(self, message: str, *, lease_file: str | None = None, reason: str = "lease_reference_lookup_failed"):
        super().__init__(message)
        self.lease_file = lease_file
        self.reason = reason


def reset_lock_metrics() -> None:
    global _LOCK_TIMEOUTS, _LEASE_TIMEOUTS, _LOCK_RETRIES, _FS_RETRIES
    global _OWNER_LIVENESS_SKIPS, _OWNER_LOCKS_CLEANED, _OWNER_LOCK_PROBE_ERRORS
    global _LONG_LIVED_OWNER_PINS, _MAX_EXPIRED_LIVE_PIN_SECONDS
    global _LONG_LIVED_WARNINGS_EMITTED, _LONG_LIVED_WARNINGS_SUPPRESSED
    with _LOCK_METRICS_LOCK:
        _LOCK_WAIT_MS.clear()
        _LOCK_HOLD_MS.clear()
        _MAINT_WAIT_MS.clear()
        _MAINT_HOLD_MS.clear()
        _LEASE_WAIT_MS.clear()
        _LEASE_HOLD_MS.clear()
        _RENEW_LATENCY_MS.clear()
        _OWNER_LOCK_ACQ_MS.clear()
        _OWNER_LOCK_REL_MS.clear()
        _LONG_LIVED_WARN_STATE.clear()
        _LOCK_TIMEOUTS = 0
        _LEASE_TIMEOUTS = 0
        _LOCK_RETRIES = 0
        _FS_RETRIES = 0
        _OWNER_LIVENESS_SKIPS = 0
        _OWNER_LOCKS_CLEANED = 0
        _OWNER_LOCK_PROBE_ERRORS = 0
        _LONG_LIVED_OWNER_PINS = 0
        _MAX_EXPIRED_LIVE_PIN_SECONDS = 0.0
        _LONG_LIVED_WARNINGS_EMITTED = 0
        _LONG_LIVED_WARNINGS_SUPPRESSED = 0


def _pct(vals: list[float], q: float) -> float:
    if not vals:
        return 0.0
    idx = min(len(vals) - 1, max(0, int(round(q * (len(vals) - 1)))))
    return round(vals[idx], 3)


def get_lock_metrics() -> dict[str, float | int | str]:
    with _LOCK_METRICS_LOCK:
        waits = sorted(_LOCK_WAIT_MS)
        holds = sorted(_LOCK_HOLD_MS)
        m_waits = sorted(_MAINT_WAIT_MS)
        m_holds = sorted(_MAINT_HOLD_MS)
        l_waits = sorted(_LEASE_WAIT_MS)
        l_holds = sorted(_LEASE_HOLD_MS)
        r_lats = sorted(_RENEW_LATENCY_MS)
        o_acq = sorted(_OWNER_LOCK_ACQ_MS)
        o_rel = sorted(_OWNER_LOCK_REL_MS)
        timeouts = _LOCK_TIMEOUTS
        l_timeouts = _LEASE_TIMEOUTS
        retries = _LOCK_RETRIES
        fs_retries = _FS_RETRIES
        owner_skips = _OWNER_LIVENESS_SKIPS
        owner_cleaned = _OWNER_LOCKS_CLEANED
        owner_probe_errors = _OWNER_LOCK_PROBE_ERRORS
        long_lived_pins = _LONG_LIVED_OWNER_PINS
        max_pin_s = _MAX_EXPIRED_LIVE_PIN_SECONDS
        ll_warn_emitted = _LONG_LIVED_WARNINGS_EMITTED
        ll_warn_suppressed = _LONG_LIVED_WARNINGS_SUPPRESSED
        ll_warn_active = len(_LONG_LIVED_WARN_STATE)

    warn_threshold_s = get_settings().artifact_long_lived_lease_warning_seconds
    return {
        "clock_source": "perf_counter",
        "samples": len(waits),
        "wait_p50_ms": _pct(waits, 0.50),
        "wait_p95_ms": _pct(waits, 0.95),
        "wait_max_ms": round(waits[-1], 3) if waits else 0.0,
        "hold_p50_ms": _pct(holds, 0.50),
        "hold_p95_ms": _pct(holds, 0.95),
        "hold_max_ms": round(holds[-1], 3) if holds else 0.0,
        "maint_samples": len(m_waits),
        "maint_wait_p50_ms": _pct(m_waits, 0.50),
        "maint_wait_p95_ms": _pct(m_waits, 0.95),
        "maint_wait_max_ms": round(m_waits[-1], 3) if m_waits else 0.0,
        "maint_hold_p95_ms": _pct(m_holds, 0.95),
        "maint_hold_max_ms": round(m_holds[-1], 3) if m_holds else 0.0,
        "lease_samples": len(l_waits),
        "lease_wait_p50_ms": _pct(l_waits, 0.50),
        "lease_wait_p95_ms": _pct(l_waits, 0.95),
        "lease_wait_max_ms": round(l_waits[-1], 3) if l_waits else 0.0,
        "lease_hold_p50_ms": _pct(l_holds, 0.50),
        "lease_hold_p95_ms": _pct(l_holds, 0.95),
        "lease_hold_max_ms": round(l_holds[-1], 3) if l_holds else 0.0,
        "lease_timeouts": l_timeouts,
        "renew_samples": len(r_lats),
        "renew_p50_ms": _pct(r_lats, 0.50),
        "renew_p95_ms": _pct(r_lats, 0.95),
        "renew_max_ms": round(r_lats[-1], 3) if r_lats else 0.0,
        "owner_lock_acq_samples": len(o_acq),
        "owner_lock_acq_p50_ms": _pct(o_acq, 0.50),
        "owner_lock_acq_p95_ms": _pct(o_acq, 0.95),
        "owner_lock_acq_max_ms": round(o_acq[-1], 3) if o_acq else 0.0,
        "owner_lock_rel_samples": len(o_rel),
        "owner_lock_rel_p50_ms": _pct(o_rel, 0.50),
        "owner_lock_rel_p95_ms": _pct(o_rel, 0.95),
        "owner_lock_rel_max_ms": round(o_rel[-1], 3) if o_rel else 0.0,
        "owner_liveness_skips": owner_skips,
        "owner_locks_cleaned": owner_cleaned,
        "owner_lock_probe_errors": owner_probe_errors,
        "long_lived_owner_pins": long_lived_pins,
        "max_expired_live_pin_seconds": round(max_pin_s, 3),
        "long_lived_lease_warning_seconds": warn_threshold_s,
        "long_lived_warnings_emitted": ll_warn_emitted,
        "long_lived_warnings_suppressed": ll_warn_suppressed,
        "active_long_lived_warned_leases": ll_warn_active,
        "long_lived_warn_cooldown_seconds": _LONG_LIVED_WARN_COOLDOWN_SECONDS,
        "owner_liveness_policy_note": (
            "Live owner OS locks never auto-expire on age alone; data-safety retention skips "
            "take precedence over retention caps until the owning process releases or exits."
        ),
        "timeouts": timeouts,
        "retries": retries,
        "fs_retries": fs_retries,
    }


def _record_lock_sample(wait_ms: float, hold_ms: float) -> None:
    with _LOCK_METRICS_LOCK:
        _LOCK_WAIT_MS.append(wait_ms)
        _LOCK_HOLD_MS.append(hold_ms)
        if len(_LOCK_WAIT_MS) > 2000:
            del _LOCK_WAIT_MS[:1000]
            del _LOCK_HOLD_MS[:1000]


def _record_maint_sample(wait_ms: float, hold_ms: float) -> None:
    with _LOCK_METRICS_LOCK:
        _MAINT_WAIT_MS.append(wait_ms)
        _MAINT_HOLD_MS.append(hold_ms)
        if len(_MAINT_WAIT_MS) > 2000:
            del _MAINT_WAIT_MS[:1000]
            del _MAINT_HOLD_MS[:1000]


def _record_lease_sample(wait_ms: float, hold_ms: float) -> None:
    with _LOCK_METRICS_LOCK:
        _LEASE_WAIT_MS.append(wait_ms)
        _LEASE_HOLD_MS.append(hold_ms)
        if len(_LEASE_WAIT_MS) > 2000:
            del _LEASE_WAIT_MS[:1000]
            del _LEASE_HOLD_MS[:1000]


def _record_renew_latency(ms: float) -> None:
    with _LOCK_METRICS_LOCK:
        _RENEW_LATENCY_MS.append(ms)
        if len(_RENEW_LATENCY_MS) > 2000:
            del _RENEW_LATENCY_MS[:1000]


def _record_owner_lock_acq(ms: float) -> None:
    with _LOCK_METRICS_LOCK:
        _OWNER_LOCK_ACQ_MS.append(ms)
        if len(_OWNER_LOCK_ACQ_MS) > 2000:
            del _OWNER_LOCK_ACQ_MS[:1000]


def _record_owner_lock_rel(ms: float) -> None:
    with _LOCK_METRICS_LOCK:
        _OWNER_LOCK_REL_MS.append(ms)
        if len(_OWNER_LOCK_REL_MS) > 2000:
            del _OWNER_LOCK_REL_MS[:1000]


def invalidate_artifact_health_cache() -> None:
    """Clears cached `/ready` & `/api/command-center` health summaries and bumps generation."""
    global _HEALTH_GEN
    with _HEALTH_CACHE_LOCK:
        _HEALTH_GEN += 1
        _HEALTH_CACHE.clear()


def _resolve_root(artifacts_dir: str | None = None) -> str:
    raw = artifacts_dir if artifacts_dir is not None else get_settings().artifacts_dir
    if not raw or not str(raw).strip():
        raise ValueError("ARTIFACTS_DIR must be a non-empty filesystem path.")
    return os.path.abspath(str(raw).strip())


def _norm_real(path: str) -> str:
    """Resolves `os.path.realpath` and strips Windows `\\\\?\\` / `\\\\?\\UNC\\` extended
    prefixes so `os.path.commonpath` never raises spurious drive mismatches during
    concurrent `os.replace` / unlink operations."""
    try:
        resolved = os.path.realpath(path)
    except OSError:
        resolved = path
    if os.name == "nt":
        if resolved.startswith("\\\\?\\UNC\\"):
            resolved = "\\\\" + resolved[8:]
        elif resolved.startswith("\\\\?\\"):
            resolved = resolved[4:]
    return os.path.normcase(os.path.abspath(resolved))


def _is_reparse_or_link(path: str) -> bool:
    """Detects symbolic links on all platforms AND Windows NTFS junctions / reparse points."""
    try:
        if os.path.islink(path):
            return True
    except OSError as exc:
        _log.debug("the path could not be checked for a link (%s)", type(exc).__name__)
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    if os.name == "nt":
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if getattr(st, "st_file_attributes", 0) & reparse_flag:
            return True
    return False


def _is_confined(norm_root: str, candidate: str) -> bool:
    """Checks `candidate` sits strictly under `norm_root` using normalized realpaths."""
    for _attempt in range(2):
        try:
            return os.path.commonpath([norm_root, _norm_real(candidate)]) == norm_root
        except ValueError:
            # Transient Windows realpath drive formatting glitch during concurrent replace
            continue
    return False


def _reject_symlink_component(path: str, label: str = "artifact path", *, allow_junction: bool = False) -> None:
    bad = os.path.islink(path) if allow_junction else _is_reparse_or_link(path)
    if bad:
        raise ValueError(f"Refusing symlink/reparse point in {label}: {path!r}")


def _blob_path(sha256_hex: str, artifacts_dir: str | None = None) -> str:
    if not isinstance(sha256_hex, str) or not _SHA256_RE.fullmatch(sha256_hex):
        raise ValueError("Invalid artifact sha256 digest.")
    root = _resolve_root(artifacts_dir)
    _reject_symlink_component(root, "artifacts root", allow_junction=True)
    blobs_dir = os.path.join(root, "blobs")
    _reject_symlink_component(blobs_dir, "blobs directory")
    shard_dir = os.path.join(blobs_dir, sha256_hex[:2])
    _reject_symlink_component(shard_dir, "shard directory")
    target = os.path.abspath(os.path.join(shard_dir, f"{sha256_hex}.png"))
    _reject_symlink_component(target, "blob file")

    norm_root = _norm_real(root)
    if not _is_confined(norm_root, blobs_dir) or not _is_confined(norm_root, shard_dir):
        raise ValueError("Resolved artifact path escapes artifacts root.")
    # Confine existing parent dir + validated filename (avoids Windows mid-replace target realpath glitches)
    stable_target = os.path.join(_norm_real(shard_dir), f"{sha256_hex}.png")
    if not _is_confined(norm_root, stable_target) or (os.path.lexists(target) and not _is_confined(norm_root, target)):
        raise ValueError("Resolved artifact path escapes artifacts root.")
    return target


@contextlib.contextmanager
def _acquire_maint_lock():
    """In-process maintenance serializer with high-res `time.perf_counter()` contention metrics."""
    t0 = time.perf_counter()
    _MAINT_LOCK.acquire()
    t_acq = time.perf_counter()
    try:
        yield
    finally:
        t_rel = time.perf_counter()
        _MAINT_LOCK.release()
        _record_maint_sample((t_acq - t0) * 1000.0, (t_rel - t_acq) * 1000.0)


@contextlib.contextmanager
def _acquire_named_root_lock(
    root: str,
    lock_filename: str,
    label: str,
    thread_lock: threading.RLock,
    *,
    metric_kind: str | None = None,
):
    """Thread + inter-process lock scoped to `root/<lock_filename>`. Keeps critical sections brief.

    Same-thread re-entrant acquisitions reuse the already-held OS lock handle instead of opening
    a conflicting second OS file-lock handle (`N4`), while preserving strict cross-process exclusion."""
    norm_root = _norm_real(root)
    lock_key = (lock_filename, norm_root)
    t_start = time.perf_counter()
    with thread_lock:
        held = getattr(_HELD_ROOT_LOCKS, "depths", None)
        if held is None:
            held = {}
            _HELD_ROOT_LOCKS.depths = held
        cur_depth = held.get(lock_key, 0)
        if cur_depth > 0:
            held[lock_key] = cur_depth + 1
            try:
                yield
            finally:
                held[lock_key] = cur_depth
            return

        _reject_symlink_component(root, "artifacts root", allow_junction=True)
        os.makedirs(root, exist_ok=True)
        lock_path = os.path.join(root, lock_filename)
        _reject_symlink_component(lock_path, label)
        if not _is_confined(norm_root, lock_path):
            raise ValueError("Lock path escapes artifacts root.")
        fh = open(lock_path, "a+b")
        locked = False
        acquired_at = time.perf_counter()
        try:
            deadline = time.perf_counter() + 10.0
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt
                        if os.fstat(fh.fileno()).st_size == 0:
                            fh.write(b"\0")
                            fh.flush()
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:  # pragma: no cover - POSIX path not verified locally on Windows
                        import fcntl
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        if os.fstat(fh.fileno()).st_size == 0:
                            fh.write(b"\0")
                            fh.flush()
                    locked = True
                    acquired_at = time.perf_counter()
                    break
                except OSError:
                    now_pc = time.perf_counter()
                    if now_pc >= deadline:
                        if metric_kind == "artifact":
                            with _LOCK_METRICS_LOCK:
                                global _LOCK_TIMEOUTS
                                _LOCK_TIMEOUTS += 1
                            _record_lock_sample((now_pc - t_start) * 1000.0, 0.0)
                        elif metric_kind == "lease":
                            with _LOCK_METRICS_LOCK:
                                global _LEASE_TIMEOUTS
                                _LEASE_TIMEOUTS += 1
                            _record_lease_sample((now_pc - t_start) * 1000.0, 0.0)
                        raise TimeoutError("Timed out waiting for artifact store lock.")
                    time.sleep(0.002)
            held[lock_key] = 1
            yield
        finally:
            held.pop(lock_key, None)
            if locked:
                now_rel = time.perf_counter()
                hold_ms = (now_rel - acquired_at) * 1000.0
                wait_ms = (acquired_at - t_start) * 1000.0
                try:
                    if os.name == "nt":
                        import msvcrt
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:  # pragma: no cover - POSIX path not verified locally on Windows
                        import fcntl
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError as exc:
                    _log.warning("the lock was not released cleanly (%s)", type(exc).__name__)
                if metric_kind == "artifact":
                    _record_lock_sample(wait_ms, hold_ms)
                elif metric_kind == "lease":
                    _record_lease_sample(wait_ms, hold_ms)
            try:
                fh.close()
            except OSError as exc:
                _log.debug("a lock file was not closed cleanly (%s)", type(exc).__name__)


@contextlib.contextmanager
def _acquire_artifact_lock(root: str):
    """Thread + inter-process lock scoped to `root/.retention.lock`. Keeps critical sections brief."""
    with _acquire_named_root_lock(
        root, ".retention.lock", "retention lock", _ARTIFACT_LOCK, metric_kind="artifact"
    ):
        yield


@contextlib.contextmanager
def _acquire_lease_lock(root: str):
    """Thread (`_LEASE_LOCK`) + inter-process (`root/.leases.lock`) lease lock.

    Lock order invariant: always acquired strictly AFTER `_MAINT_LOCK` / `.retention.lock` (if held),
    never vice versa, and always acquires `_LEASE_LOCK` BEFORE opening `.leases.lock`."""
    with _acquire_named_root_lock(
        root, ".leases.lock", "leases lock", _LEASE_LOCK, metric_kind="lease"
    ):
        yield


def _assert_lease_lock_held(norm_root: str) -> None:
    held = getattr(_HELD_ROOT_LOCKS, "depths", None) or {}
    if held.get((".leases.lock", norm_root), 0) <= 0:
        raise RuntimeError(f"_leases.lock is not held by current thread for {norm_root!r}")


# ---------------------------------------------------------------------------
# RB-01: Pre-commit In-Flight Artifact Leases (In-Process + Multi-Process)
# ---------------------------------------------------------------------------
def _leases_dir(root: str) -> str:
    return os.path.join(root, ".leases")


def _owner_lock_path(root: str, lease_id: str) -> str:
    return os.path.join(_leases_dir(root), f"{lease_id}.owner.lock")


def _lock_fd_nonblocking(fh) -> None:
    if os.name == "nt":
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    else:  # pragma: no cover - POSIX path not verified locally on Windows
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_fd(fh) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:  # pragma: no cover - POSIX path not verified locally on Windows
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError as exc:
        _log.warning("the lock was not released cleanly (%s)", type(exc).__name__)


def _acquire_owner_liveness_lock_locked(root: str, norm_root: str, lease_id: str) -> None:
    """Acquires a per-lease OS-level exclusive liveness lock before publishing `<lease_id>.json`.

    Held open by the owner process for the lease lifetime so OS-suspended or stalled live owners
    stay protected even past wall-clock `expires_at`, while process exit/crash releases the OS lock."""
    _assert_lease_lock_held(norm_root)
    t0 = time.perf_counter()
    _reject_symlink_component(root, "artifacts root", allow_junction=True)
    ldir = _leases_dir(root)
    _reject_symlink_component(ldir, "leases directory")
    os.makedirs(ldir, exist_ok=True)
    _reject_symlink_component(ldir, "leases directory")
    if not _is_confined(norm_root, ldir):
        raise ValueError("Leases directory escapes artifacts root.")
    lock_path = _owner_lock_path(root, lease_id)
    _reject_symlink_component(lock_path, "lease owner lock")
    if not _is_confined(norm_root, lock_path):
        raise ValueError("Lease owner lock path escapes artifacts root.")

    fh = open(lock_path, "a+b")
    try:
        try:
            os.set_inheritable(fh.fileno(), False)
        except OSError as exc:
            _log.debug("the lock file stays inheritable (%s)", type(exc).__name__)
        if os.fstat(fh.fileno()).st_size == 0:
            fh.write(b"\0")
            fh.flush()
        _lock_fd_nonblocking(fh)
        _OWNER_LOCK_HANDLES[lease_id] = (norm_root, lock_path, fh, os.getpid())
    except BaseException:
        try:
            fh.close()
        except OSError as exc:
            _log.debug("a lock file was not closed cleanly (%s)", type(exc).__name__)
        try:
            if os.path.lexists(lock_path) and not _is_reparse_or_link(lock_path):
                os.remove(lock_path)
        except OSError as exc:
            _log.debug("a temporary file could not be removed (%s)", type(exc).__name__)
        raise
    _record_owner_lock_acq((time.perf_counter() - t0) * 1000.0)


def _on_posix_fork_in_child() -> None:  # pragma: no cover - POSIX fork child cleanup
    """Closes inherited owner-lock fds after fork WITHOUT calling LOCK_UN, preserving parent flock
    while preventing a child process from pinning parent's lock past parent exit."""
    global _LEASE_RENEWAL_THREAD, _HELD_ROOT_LOCKS
    recs = list(_OWNER_LOCK_HANDLES.values())
    _OWNER_LOCK_HANDLES.clear()
    _INFLIGHT_LEASES.clear()
    _LEASE_RENEWAL_REGISTRY.clear()
    _LEASE_RENEWAL_THREAD = None
    _HELD_ROOT_LOCKS = threading.local()
    for _lroot, _lpath, fh, _pid in recs:
        try:
            fh.close()
        except OSError:
            pass


if os.name != "nt" and hasattr(os, "register_at_fork"):  # pragma: no cover - POSIX only
    os.register_at_fork(after_in_child=_on_posix_fork_in_child)


def _release_owner_liveness_lock_handle_only(lease_id: str) -> tuple[str, str] | None:
    """Unlocks and closes the in-process OS owner-liveness file handle without requiring `.leases.lock`."""
    rec = _OWNER_LOCK_HANDLES.pop(lease_id, None)
    if rec is None:
        return None
    lroot, lock_path, fh, _pid = rec
    t0 = time.perf_counter()
    try:
        _unlock_fd(fh)
    finally:
        try:
            fh.close()
        except OSError as exc:
            _log.debug("a lock file was not closed cleanly (%s)", type(exc).__name__)
    _record_owner_lock_rel((time.perf_counter() - t0) * 1000.0)
    return lroot, lock_path


def _release_owner_liveness_lock_locked(lease_id: str, *, unlink_file: bool = True) -> None:
    released = _release_owner_liveness_lock_handle_only(lease_id)
    if released is not None and unlink_file:
        lroot, lock_path = released
        if os.path.lexists(lock_path) and not _is_reparse_or_link(lock_path) and _is_confined(lroot, lock_path):
            try:
                _retry_transient_fs_op(lambda p=lock_path: os.remove(p))
            except OSError as clean_exc:
                _log.warning("owner_lock_file_not_removed", extra={"path": lock_path, "error": str(clean_exc)})


def _is_lock_contention_error(exc: OSError) -> bool:
    """Distinguishes true non-blocking OS lock contention from permission/ACL/I/O failures."""
    if os.name != "nt":  # pragma: no cover - POSIX path tested under WSL
        return isinstance(exc, BlockingIOError) or getattr(exc, "errno", None) in (
            errno.EAGAIN,
            errno.EWOULDBLOCK,
        )
    # On Windows, msvcrt.locking(..., LK_NBLCK) raises CRT PermissionError(13, 'Permission denied')
    # with winerror=None / EDEADLK(36) on lock contention, whereas ACL errors set winerror=5 or happen in open().
    return (
        type(exc) is PermissionError
        and getattr(exc, "winerror", None) is None
        and getattr(exc, "errno", None) in (errno.EACCES, errno.EAGAIN, getattr(errno, "EDEADLK", 36))
    )


def _probe_owner_lock_state_locked(
    root: str,
    norm_root: str,
    lease_id: str,
    *,
    unlink_if_free: bool = False,
) -> tuple[str, str | None]:
    """Authoritatively probes `<root>/.leases/<lease_id>.owner.lock` under `_acquire_lease_lock(root)`.

    Returns `(state, detail)` where `state` is one of:
      - `OWNER_STATE_ALIVE`: in-process handle active or OS non-blocking lock contended.
      - `OWNER_STATE_FREE`: OS lock was authoritatively acquired (and unlinked if `unlink_if_free=True`).
      - `OWNER_STATE_MISSING`: lock path does not exist (never treated as proof of a dead owner).
      - `OWNER_STATE_UNKNOWN`: permission error, I/O error, corrupt/non-regular file, or probe failure.
    Fail-closed: only `OWNER_STATE_FREE` proves no owner holds the lock and authorizes unlinking."""
    _assert_lease_lock_held(norm_root)
    rec = _OWNER_LOCK_HANDLES.get(lease_id)
    if rec is not None and rec[0] == norm_root and not getattr(rec[2], "closed", True):
        return OWNER_STATE_ALIVE, None

    lock_path = _owner_lock_path(root, lease_id)
    if not os.path.lexists(lock_path):
        return OWNER_STATE_MISSING, None
    if _is_reparse_or_link(lock_path) or not _is_confined(norm_root, lock_path):
        raise LeaseValidationError(
            f"Unsafe or symlinked lease owner lock file: {lease_id}.owner.lock",
            lease_file=f"{lease_id}.owner.lock",
            reason="lease_owner_lock_unsafe",
        )
    try:
        st = os.lstat(lock_path)
    except FileNotFoundError:
        return OWNER_STATE_MISSING, None
    except OSError as exc:
        return OWNER_STATE_UNKNOWN, f"owner_lock_stat_failed: {exc}"
    if not stat.S_ISREG(st.st_mode):
        return OWNER_STATE_UNKNOWN, f"owner_lock_corrupt_non_regular: {lease_id}.owner.lock"

    try:
        probe_fh = open(lock_path, "r+b")
    except FileNotFoundError:
        return OWNER_STATE_MISSING, None
    except PermissionError as exc:
        return OWNER_STATE_UNKNOWN, f"owner_lock_open_permission_denied: {exc}"
    except OSError as exc:
        return OWNER_STATE_UNKNOWN, f"owner_lock_open_io_error: {exc}"
    except Exception as exc:
        return OWNER_STATE_UNKNOWN, f"owner_lock_open_unexpected: {exc}"

    acquired_lock = False
    try:
        try:
            _lock_fd_nonblocking(probe_fh)
            acquired_lock = True
        except OSError as exc:
            if _is_lock_contention_error(exc):
                return OWNER_STATE_ALIVE, None
            return OWNER_STATE_UNKNOWN, f"owner_lock_probe_error: {exc}"
        except Exception as exc:
            return OWNER_STATE_UNKNOWN, f"owner_lock_probe_unexpected: {exc}"
        finally:
            if acquired_lock:
                _unlock_fd(probe_fh)
    finally:
        try:
            probe_fh.close()
        except OSError as exc:
            _log.debug("a lock file was not closed cleanly (%s)", type(exc).__name__)

    if unlink_if_free:
        if os.path.lexists(lock_path) and not _is_reparse_or_link(lock_path) and _is_confined(norm_root, lock_path):
            try:
                _retry_transient_fs_op(lambda p=lock_path: os.remove(p))
            except FileNotFoundError:
                return OWNER_STATE_MISSING, None
            except OSError as exc:
                return OWNER_STATE_UNKNOWN, f"owner_lock_unlink_failed: {exc}"
    return OWNER_STATE_FREE, None


def _is_lease_owner_alive_locked(root: str, norm_root: str, lease_id: str) -> bool:
    """Fail-closed boolean convenience wrapper around `_probe_owner_lock_state_locked()`.

    Returns `True` when owner is alive or probe state is `OWNER_STATE_UNKNOWN`; returns `False`
    only when OS lock was authoritatively acquired (`OWNER_STATE_FREE`) or explicitly `OWNER_STATE_MISSING`."""
    state, _detail = _probe_owner_lock_state_locked(root, norm_root, lease_id, unlink_if_free=False)
    return state in (OWNER_STATE_ALIVE, OWNER_STATE_UNKNOWN)


def _validate_ttl_seconds(ttl_seconds: float | None) -> float:
    raw = _DEFAULT_LEASE_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"Invalid lease ttl_seconds: {ttl_seconds!r}")
    val = float(raw)
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(f"Lease ttl_seconds must be positive and finite: {ttl_seconds!r}")
    return min(max(0.2, val), _MAX_LEASE_TTL_SECONDS)


def _is_transient_windows_fs_error(exc: OSError) -> bool:
    winerr = getattr(exc, "winerror", None)
    if winerr is not None:
        return winerr in _TRANSIENT_WINERRORS
    return getattr(exc, "errno", None) == errno.EBUSY


def _retry_transient_fs_op(op) -> None:
    for attempt in range(_FS_RETRY_MAX_ATTEMPTS):
        try:
            op()
            return
        except OSError as exc:
            if not _is_transient_windows_fs_error(exc) or attempt >= (_FS_RETRY_MAX_ATTEMPTS - 1):
                raise
            with _LOCK_METRICS_LOCK:
                global _FS_RETRIES
                _FS_RETRIES += 1
            delay = min(_FS_RETRY_MAX_SLEEP_SECONDS, _FS_RETRY_BASE_SLEEP_SECONDS * (2 ** attempt))
            time.sleep(delay)


def _write_lease_file_atomically(
    root: str,
    norm_root: str,
    lease_id: str,
    shas: set[str],
    expires_at: float,
) -> None:
    _reject_symlink_component(root, "artifacts root", allow_junction=True)
    ldir = _leases_dir(root)
    _reject_symlink_component(ldir, "leases directory")
    os.makedirs(ldir, exist_ok=True)
    _reject_symlink_component(ldir, "leases directory")
    if not _is_confined(norm_root, ldir):
        raise ValueError("Leases directory escapes artifacts root.")
    target = os.path.join(ldir, f"{lease_id}.json")
    _reject_symlink_component(target, "lease file")
    tmp_path = os.path.join(ldir, f".{lease_id}.tmp-{os.getpid()}-{uuid.uuid4().hex[:6]}")
    payload = json.dumps(
        {
            "shas": sorted(shas),
            "pid": os.getpid(),
            "expires_at": float(expires_at),
            "renewed_at": time.time(),
        }
    )
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError as clean_exc:
                _log.warning("lease_file_not_flushed_to_disk", extra={"path": target, "error": str(clean_exc)})
        _reject_symlink_component(ldir, "leases directory")
        _reject_symlink_component(target, "lease file")
        if not _is_confined(norm_root, ldir):
            raise ValueError("Leases directory escapes artifacts root.")
        _retry_transient_fs_op(lambda: os.replace(tmp_path, target))
    finally:
        try:
            if os.path.lexists(tmp_path):
                os.remove(tmp_path)
        except OSError as exc:
            _log.warning("a temporary file could not be removed (%s)", type(exc).__name__)


def _read_authoritative_lease_file(
    root: str,
    norm_root: str,
    lease_id: str,
    now: float,
) -> tuple[float, set[str]] | None:
    """Reads and validates `<root>/.leases/<lease_id>.json` under `_acquire_lease_lock(root)`.

    Returns `(expires_at, shas)` if present and valid, or `None` if the lease file does not exist.
    Raises `LeaseValidationError` on unsafe path or invalid/corrupt payload."""
    _assert_lease_lock_held(norm_root)
    ldir = _leases_dir(root)
    if not os.path.lexists(ldir):
        return None
    if _is_reparse_or_link(ldir) or not os.path.isdir(ldir) or not _is_confined(norm_root, ldir):
        raise LeaseValidationError(
            f"Unsafe or redirected artifact leases directory: {ldir!r}",
            lease_file=".leases",
            reason="lease_directory_unsafe",
        )
    fname = f"{lease_id}.json"
    target = os.path.join(ldir, fname)
    if not os.path.lexists(target):
        return None
    if _is_reparse_or_link(target) or not _is_confined(norm_root, target):
        raise LeaseValidationError(
            f"Unsafe or symlinked artifact lease file: {fname!r}",
            lease_file=fname,
            reason="lease_file_unsafe",
        )
    st = os.stat(target)
    with open(target, "r", encoding="utf-8") as fh:
        raw_text = fh.read()
    doc = json.loads(raw_text, parse_constant=_reject_json_constant)
    return _validate_lease_doc(doc, st.st_mtime, now)


def _clear_lease_memory_state(lease_id: str) -> None:
    _INFLIGHT_LEASES.pop(lease_id, None)
    with _LEASE_RENEWAL_THREADS_LOCK:
        _LEASE_RENEWAL_REGISTRY.pop(lease_id, None)


def _ensure_lease_heartbeat_thread() -> None:
    global _LEASE_RENEWAL_THREAD
    with _LEASE_RENEWAL_THREADS_LOCK:
        if _LEASE_RENEWAL_THREAD is not None and _LEASE_RENEWAL_THREAD.is_alive():
            return
        _LEASE_RENEWAL_STOP.clear()
        t = threading.Thread(target=_lease_heartbeat_loop, name="artifact-lease-renew", daemon=True)
        _LEASE_RENEWAL_THREAD = t
        t.start()


def _lease_heartbeat_loop() -> None:
    while not _LEASE_RENEWAL_STOP.is_set():
        now = time.monotonic()
        due: list[tuple[str, str | None, float]] = []
        next_wake = 5.0
        with _LEASE_RENEWAL_THREADS_LOCK:
            for lid in list(_LEASE_RENEWAL_REGISTRY.keys()):
                if lid not in _INFLIGHT_LEASES or lid not in _OWNER_LOCK_HANDLES:
                    _LEASE_RENEWAL_REGISTRY.pop(lid, None)
            for lid, (rdir, ttl_s, next_at) in list(_LEASE_RENEWAL_REGISTRY.items()):
                if now >= next_at:
                    due.append((lid, rdir, ttl_s))
                    _LEASE_RENEWAL_REGISTRY[lid] = (rdir, ttl_s, now + max(0.15, min(ttl_s / 3.0, 30.0)))
                else:
                    next_wake = min(next_wake, max(0.05, next_at - now))
            if due:
                min_ttl = min(item[2] for item in due)
                next_wake = min(next_wake, max(0.15, min(min_ttl / 3.0, 30.0)))
        for lid, rdir, ttl_s in due:
            with _LEASE_RENEWAL_THREADS_LOCK:
                if lid not in _LEASE_RENEWAL_REGISTRY:
                    continue
                if lid not in _INFLIGHT_LEASES or lid not in _OWNER_LOCK_HANDLES:
                    _LEASE_RENEWAL_REGISTRY.pop(lid, None)
                    continue
            try:
                ok = renew_artifact_lease(lid, rdir, ttl_seconds=ttl_s, _require_live_owner=True)
                if not ok:
                    with _LEASE_RENEWAL_THREADS_LOCK:
                        _LEASE_RENEWAL_REGISTRY.pop(lid, None)
            except Exception as exc:
                _log.warning("artifact_lease_heartbeat_error", extra={"lease_id": lid, "error": str(exc)})
        _LEASE_RENEWAL_WAKE.wait(timeout=next_wake)
        _LEASE_RENEWAL_WAKE.clear()


def acquire_artifact_lease(
    sha256s,
    artifacts_dir: str | None = None,
    *,
    ttl_seconds: float | None = None,
    allow_empty: bool = False,
    auto_renew: bool = False,
) -> str | None:
    """Registers valid SHA-256 digests as in-flight before `store_png_bytes()` and DB commit.

    Backstops concurrency across both threads (`_INFLIGHT_LEASES`) and OS processes
    (`<ARTIFACTS_DIR>/.leases/<lease_id>.json`) under `_acquire_lease_lock(root)`."""
    eff_ttl = _validate_ttl_seconds(ttl_seconds)
    valid_shas = {s for s in (sha256s or ()) if isinstance(s, str) and _SHA256_RE.fullmatch(s)}
    if not valid_shas and not allow_empty:
        return None
    root = _resolve_root(artifacts_dir)
    norm_root = _norm_real(root)
    lease_id = f"{os.getpid()}-{uuid.uuid4().hex}"

    with _acquire_lease_lock(root):
        _acquire_owner_liveness_lock_locked(root, norm_root, lease_id)
        try:
            expires_at = time.time() + eff_ttl
            _write_lease_file_atomically(root, norm_root, lease_id, valid_shas, expires_at)
            _INFLIGHT_LEASES[lease_id] = (norm_root, set(valid_shas), expires_at)
        except BaseException:
            _INFLIGHT_LEASES.pop(lease_id, None)
            _release_owner_liveness_lock_locked(lease_id, unlink_file=True)
            raise

    if auto_renew:
        with _LEASE_RENEWAL_THREADS_LOCK:
            _LEASE_RENEWAL_REGISTRY[lease_id] = (
                root,
                eff_ttl,
                time.monotonic() + max(0.15, min(eff_ttl / 3.0, 30.0)),
            )
            _LEASE_RENEWAL_WAKE.set()
        _ensure_lease_heartbeat_thread()

    return lease_id


def _resolve_existing_lease_root(lease_id: str, artifacts_dir: str | None) -> str | None:
    if artifacts_dir is not None:
        return _resolve_root(artifacts_dir)
    entry = _INFLIGHT_LEASES.get(lease_id)
    if entry is None:
        return None
    return entry[0]


@contextlib.contextmanager
def _lock_for_existing_lease(lease_id: str, artifacts_dir: str | None):
    with _LEASE_LOCK:
        root = _resolve_existing_lease_root(lease_id, artifacts_dir)
        if root is None:
            yield None, None
            return
        norm_root = _norm_real(root)
        if not os.path.lexists(_leases_dir(root)):
            yield root, None
            return
        with _acquire_lease_lock(root):
            yield root, norm_root


def extend_artifact_lease(
    lease_id: str | None,
    sha256s,
    artifacts_dir: str | None = None,
    *,
    ttl_seconds: float | None = None,
) -> bool:
    """Atomically reads the authoritative lease, validates it has not expired, adds `sha256s`,
    publishes to disk, and updates in-memory state under `_acquire_lease_lock(root)`."""
    if not lease_id:
        return False
    explicit_ttl = _validate_ttl_seconds(ttl_seconds) if ttl_seconds is not None else None
    add_shas = {s for s in (sha256s or ()) if isinstance(s, str) and _SHA256_RE.fullmatch(s)}

    fail_log: tuple[str, dict] | None = None
    with _lock_for_existing_lease(lease_id, artifacts_dir) as (root, norm_root):
        if root is None or norm_root is None:
            _clear_lease_memory_state(lease_id)
            return False

        now = time.time()
        disk_state = _read_authoritative_lease_file(root, norm_root, lease_id, now)
        if disk_state is None:
            _clear_lease_memory_state(lease_id)
            return False
        disk_exp, disk_shas = disk_state
        if disk_exp < now:
            # Expired authoritative lease must fail closed and clear heartbeat ownership.
            _clear_lease_memory_state(lease_id)
            fail_log = ("artifact_lease_extend_expired", {"lease_id": lease_id, "expires_at": disk_exp})
        else:
            mem_entry = _INFLIGHT_LEASES.get(lease_id)
            mem_shas = mem_entry[1] if (mem_entry is not None and mem_entry[0] == norm_root) else set()
            eff_shas = set(disk_shas) | set(mem_shas) | add_shas

            if explicit_ttl is not None:
                new_exp = now + explicit_ttl
            else:
                with _LEASE_RENEWAL_THREADS_LOCK:
                    reg = _LEASE_RENEWAL_REGISTRY.get(lease_id)
                eff_ttl = reg[1] if reg is not None else _DEFAULT_LEASE_TTL_SECONDS
                cur_exp = max(disk_exp, mem_entry[2] if (mem_entry is not None and mem_entry[0] == norm_root) else 0.0)
                new_exp = max(cur_exp, now + eff_ttl)

            _write_lease_file_atomically(root, norm_root, lease_id, eff_shas, new_exp)
            _INFLIGHT_LEASES[lease_id] = (norm_root, set(eff_shas), new_exp)
            return True

    if fail_log is not None:
        _log.warning(fail_log[0], extra=fail_log[1])
    return False


def renew_artifact_lease(
    lease_id: str | None,
    artifacts_dir: str | None = None,
    *,
    ttl_seconds: float | None = None,
    _require_live_owner: bool = False,
) -> bool:
    """Atomically reads the latest authoritative lease state, verifies it has not expired,
    extends `expires_at`, writes to disk, and updates `_INFLIGHT_LEASES` as one serialized
    operation across threads and processes.

    Returns False cleanly if released, already expired, corrupt, or disk publication fails."""
    if not lease_id:
        return False
    eff_ttl = _validate_ttl_seconds(ttl_seconds)
    t0 = time.perf_counter()
    fail_log: tuple[str, dict] | None = None
    succeeded = False

    with _lock_for_existing_lease(lease_id, artifacts_dir) as (root, norm_root):
        if root is None or norm_root is None:
            _clear_lease_memory_state(lease_id)
        elif _require_live_owner and (lease_id not in _INFLIGHT_LEASES or lease_id not in _OWNER_LOCK_HANDLES):
            _clear_lease_memory_state(lease_id)
        else:
            now = time.time()
            try:
                disk_state = _read_authoritative_lease_file(root, norm_root, lease_id, now)
            except Exception as exc:
                fail_log = ("artifact_lease_renew_failed", {"lease_id": lease_id, "error": str(exc)})
            else:
                if disk_state is None:
                    # Released (or expired-pruned) on disk: never recreate a released lease.
                    _clear_lease_memory_state(lease_id)
                else:
                    disk_exp, disk_shas = disk_state
                    if disk_exp < now:
                        # Already expired on disk: fail closed, clear heartbeat ownership, never revive.
                        _clear_lease_memory_state(lease_id)
                        fail_log = ("artifact_lease_renew_expired", {"lease_id": lease_id, "expires_at": disk_exp})
                    else:
                        mem_entry = _INFLIGHT_LEASES.get(lease_id)
                        mem_shas = mem_entry[1] if (mem_entry is not None and mem_entry[0] == norm_root) else set()
                        auth_shas = set(disk_shas) | set(mem_shas)
                        # Preserve monotonic expiry (never shorten a refreshed 30s commit runway).
                        new_exp = max(disk_exp, now + eff_ttl)
                        try:
                            _write_lease_file_atomically(root, norm_root, lease_id, auth_shas, new_exp)
                        except Exception as exc:
                            fail_log = ("artifact_lease_renew_failed", {"lease_id": lease_id, "error": str(exc)})
                        else:
                            _INFLIGHT_LEASES[lease_id] = (norm_root, set(auth_shas), new_exp)
                            succeeded = True

    _record_renew_latency((time.perf_counter() - t0) * 1000.0)
    if fail_log is not None:
        _log.warning(fail_log[0], extra=fail_log[1])
    return succeeded


def validate_and_refresh_lease_for_commit(
    lease_id: str | None,
    required_sha256s,
    artifacts_dir: str | None = None,
    *,
    min_commit_ttl_seconds: float = 30.0,
) -> None:
    """Validates compaction lease existence, non-expiry, disk/memory SHA consistency, and
    100% coverage of `required_sha256s` immediately prior to COMMIT (`F07`), guaranteeing
    sufficient unexpired TTL runway before releasing `_acquire_lease_lock(root)`."""
    if not lease_id:
        raise LeaseValidationError(
            "Missing active compaction lease before SQLite COMMIT.",
            reason="lease_missing",
        )
    root = _resolve_root(artifacts_dir)
    norm_root = _norm_real(root)
    req_shas = {s for s in (required_sha256s or ()) if isinstance(s, str) and _SHA256_RE.fullmatch(s)}

    with _acquire_lease_lock(root):
        now = time.time()
        mem_entry = _INFLIGHT_LEASES.get(lease_id)
        if mem_entry is None or mem_entry[0] != norm_root:
            _clear_lease_memory_state(lease_id)
            raise LeaseValidationError(
                f"Compaction lease {lease_id!r} missing from in-memory owner state before COMMIT.",
                lease_file=f"{lease_id}.json",
                reason="lease_missing_in_memory",
            )
        _, mem_shas, mem_exp = mem_entry
        if not math.isfinite(mem_exp) or mem_exp < now:
            _clear_lease_memory_state(lease_id)
            raise LeaseValidationError(
                f"Compaction lease {lease_id!r} expired in memory before COMMIT.",
                lease_file=f"{lease_id}.json",
                reason="lease_expired_in_memory",
            )

        try:
            disk_state = _read_authoritative_lease_file(root, norm_root, lease_id, now)
        except LeaseValidationError:
            raise
        except Exception as exc:
            raise LeaseValidationError(
                f"Failed to validate compaction lease file {lease_id}.json before COMMIT: {exc}",
                lease_file=f"{lease_id}.json",
                reason="lease_validation_io_error",
            ) from exc

        if disk_state is None:
            _clear_lease_memory_state(lease_id)
            raise LeaseValidationError(
                f"Compaction lease file missing on disk before COMMIT: {lease_id}.json",
                lease_file=f"{lease_id}.json",
                reason="lease_file_missing",
            )

        disk_exp, disk_shas = disk_state
        if disk_exp < now:
            _clear_lease_memory_state(lease_id)
            raise LeaseValidationError(
                f"Compaction lease expired on disk before COMMIT: {lease_id}.json",
                lease_file=f"{lease_id}.json",
                reason="lease_expired",
            )

        if disk_shas != mem_shas:
            raise LeaseValidationError(
                f"Compaction lease on-disk SHAs do not match in-memory owner state: {lease_id}.json",
                lease_file=f"{lease_id}.json",
                reason="lease_inconsistent_state",
            )

        missing = req_shas - disk_shas
        if missing:
            raise LeaseValidationError(
                f"Compaction lease {lease_id}.json missing {len(missing)} required transaction image reference(s).",
                lease_file=f"{lease_id}.json",
                reason="lease_missing_transaction_refs",
            )

        min_runway = min(_MAX_LEASE_TTL_SECONDS, max(1.0, float(min_commit_ttl_seconds)))
        if (disk_exp - now) < min_runway:
            commit_exp = max(disk_exp, now + min_runway)
            _write_lease_file_atomically(root, norm_root, lease_id, disk_shas, commit_exp)
            _INFLIGHT_LEASES[lease_id] = (norm_root, set(disk_shas), commit_exp)


def release_artifact_lease(lease_id: str | None, artifacts_dir: str | None = None) -> None:
    if not lease_id:
        return
    with _LEASE_RENEWAL_THREADS_LOCK:
        _LEASE_RENEWAL_REGISTRY.pop(lease_id, None)

    warn_exc: str | None = None
    try:
        with _LEASE_LOCK:
            entry = _INFLIGHT_LEASES.get(lease_id)
            owner_rec = _OWNER_LOCK_HANDLES.get(lease_id)
            entry_root = entry[0] if entry is not None else (owner_rec[0] if owner_rec is not None else None)
            if artifacts_dir is not None or entry_root is None:
                root = _resolve_root(artifacts_dir)
            else:
                root = entry_root

            if entry is None and owner_rec is None and not os.path.isdir(_leases_dir(root)):
                _clear_lease_memory_state(lease_id)
                return

            with _acquire_lease_lock(root):
                _clear_lease_memory_state(lease_id)
                ldir = _leases_dir(root)
                target = os.path.join(ldir, f"{lease_id}.json")
                json_removed = not os.path.lexists(target)
                try:
                    if not json_removed and not _is_reparse_or_link(target):
                        _retry_transient_fs_op(lambda: os.remove(target))
                        json_removed = not os.path.lexists(target)
                except OSError as exc:
                    warn_exc = str(exc)
                    json_removed = not os.path.lexists(target)
                # Always release OS handle to prevent leaks, but ONLY unlink `.owner.lock`
                # if `.json` was actually removed (`json_removed=True`), keeping `.owner.lock`
                # paired on disk so normal recovery never drops into OWNER_STATE_MISSING.
                _release_owner_liveness_lock_locked(lease_id, unlink_file=json_removed)
                if json_removed:
                    try:
                        owner_target = _owner_lock_path(root, lease_id)
                        if os.path.lexists(owner_target) and not _is_reparse_or_link(owner_target):
                            _retry_transient_fs_op(lambda: os.remove(owner_target))
                    except OSError as exc:
                        if warn_exc is None:
                            warn_exc = str(exc)
    finally:
        with _LEASE_LOCK:
            _clear_lease_memory_state(lease_id)
            _release_owner_liveness_lock_handle_only(lease_id)
        with _LOCK_METRICS_LOCK:
            _LONG_LIVED_WARN_STATE.pop(lease_id, None)

    if warn_exc is not None:
        _log.warning("artifact_lease_release_remove_failed", extra={"lease_id": lease_id, "error": warn_exc})


def force_cleanup_abandoned_lease_state(lease_id: str | None) -> None:
    """Best-effort in-process cleanup when `release_artifact_lease()` raises or aborts.

    Releases the owner OS lock handle and clears `_INFLIGHT_LEASES`, `_LEASE_RENEWAL_REGISTRY`,
    and `_LONG_LIVED_WARN_STATE` so abandoned heartbeats cannot renew forever, while keeping
    `.leases/<id>.json` and `.owner.lock` on disk until expiry/normal safe recovery."""
    if not lease_id:
        return
    try:
        with _LEASE_LOCK:
            _clear_lease_memory_state(lease_id)
            _release_owner_liveness_lock_handle_only(lease_id)
    except Exception:
        _clear_lease_memory_state(lease_id)
        _release_owner_liveness_lock_handle_only(lease_id)
    with _LOCK_METRICS_LOCK:
        _LONG_LIVED_WARN_STATE.pop(lease_id, None)


def recover_abandoned_lease(
    lease_id: str,
    artifacts_dir: str | None = None,
    *,
    confirm_owner_dead: bool = False,
) -> dict[str, object]:
    """Explicit operator recovery for an abandoned lease whose `.owner.lock` is missing or free.

    Requires `confirm_owner_dead=True` so unowned/missing-lock leases on POSIX or interrupted
    cleanups cannot be cleared while the owning process may still hold an unlinked fd."""
    if not lease_id or not isinstance(lease_id, str):
        raise ValueError("lease_id must be a non-empty string.")
    if not confirm_owner_dead:
        raise ValueError(
            "Refusing abandoned lease recovery without confirm_owner_dead=True after operator PID verification."
        )
    root = _resolve_root(artifacts_dir)
    norm_root = _norm_real(root)
    removed_json = False
    removed_owner_lock = False
    with _acquire_lease_lock(root):
        state, detail = _probe_owner_lock_state_locked(root, norm_root, lease_id, unlink_if_free=False)
        if state == OWNER_STATE_ALIVE:
            raise RuntimeError(
                f"Refusing recovery for lease {lease_id!r}: owner OS lock is still actively held."
            )
        if state == OWNER_STATE_UNKNOWN:
            raise RuntimeError(
                f"Refusing recovery for lease {lease_id!r}: owner lock probe returned UNKNOWN ({detail})."
            )
        _clear_lease_memory_state(lease_id)
        with _LOCK_METRICS_LOCK:
            _LONG_LIVED_WARN_STATE.pop(lease_id, None)
        ldir = _leases_dir(root)
        target = os.path.join(ldir, f"{lease_id}.json")
        if os.path.lexists(target) and not _is_reparse_or_link(target) and _is_confined(norm_root, target):
            _retry_transient_fs_op(lambda: os.remove(target))
            removed_json = True
        if state == OWNER_STATE_FREE:
            c_state, c_detail = _probe_owner_lock_state_locked(root, norm_root, lease_id, unlink_if_free=True)
            if c_state == OWNER_STATE_FREE:
                removed_owner_lock = True
                with _LOCK_METRICS_LOCK:
                    global _OWNER_LOCKS_CLEANED
                    _OWNER_LOCKS_CLEANED += 1
            elif c_state in (OWNER_STATE_ALIVE, OWNER_STATE_UNKNOWN):
                raise RuntimeError(f"Failed owner lock cleanup during lease recovery: {c_state} ({c_detail})")
    return {
        "lease_id": lease_id,
        "owner_state_before": state,
        "removed_json": removed_json,
        "removed_owner_lock": removed_owner_lock,
    }


def _reject_json_constant(const_str: str):
    raise ValueError(f"Invalid non-finite JSON constant in lease file: {const_str!r}")


def _validate_lease_doc(doc: object, file_mtime: float, now: float) -> tuple[float, set[str]]:
    if not isinstance(doc, dict):
        raise ValueError("Lease payload must be a JSON object.")
    raw_exp = doc.get("expires_at")
    if isinstance(raw_exp, bool) or not isinstance(raw_exp, (int, float)):
        raise ValueError("Lease expires_at must be a finite number.")
    exp = float(raw_exp)
    if not math.isfinite(exp) or exp <= 0.0:
        raise ValueError(f"Lease expires_at must be positive and finite: {raw_exp!r}")
    max_allowed = max(file_mtime, now) + _MAX_LEASE_TTL_SECONDS + 300.0
    if exp > max_allowed:
        raise ValueError(f"Lease expires_at exceeds maximum allowed horizon ({exp} > {max_allowed}).")
    raw_shas = doc.get("shas")
    if raw_shas is None:
        shas: set[str] = set()
    elif isinstance(raw_shas, list):
        shas = {s for s in raw_shas if isinstance(s, str) and _SHA256_RE.fullmatch(s)}
    else:
        raise ValueError("Lease shas must be a list of SHA-256 hex strings.")
    return exp, shas


def _quarantine_invalid_lease_file(
    ldir: str,
    norm_root: str,
    fpath: str,
    fname: str,
    now: float,
    reason: str,
) -> None:
    """Moves stale corrupt/invalid lease files out of `.leases/` to `.leases/.quarantine/`
    with an audit log trail so retention is never blocked indefinitely."""
    qdir = os.path.join(ldir, ".quarantine")
    _reject_symlink_component(qdir, "lease quarantine directory")
    os.makedirs(qdir, exist_ok=True)
    _reject_symlink_component(qdir, "lease quarantine directory")
    if not _is_confined(norm_root, qdir):
        raise ValueError("Lease quarantine directory escapes artifacts root.")
    dest = os.path.join(qdir, f"{fname}.quarantined-{int(now)}-{uuid.uuid4().hex[:6]}")
    _retry_transient_fs_op(lambda: os.replace(fpath, dest))
    _log.warning(
        "artifact_stale_invalid_lease_quarantined",
        extra={"lease_file": fname, "quarantine_path": dest, "reason": reason},
    )


def _scan_inflight_lease_refs(
    norm_root: str,
    now: float,
    *,
    prune_expired: bool = False,
    expired_disk_lids: set[str] | None = None,
) -> set[str]:
    refs: set[str] = set()
    expired_keys: list[str] = []
    disk_exp_set = expired_disk_lids or set()
    for lid, (lroot, shas, exp) in _INFLIGHT_LEASES.items():
        if lroot == norm_root:
            owner_rec = _OWNER_LOCK_HANDLES.get(lid)
            owner_alive_local = (
                owner_rec is not None
                and owner_rec[0] == norm_root
                and not getattr(owner_rec[2], "closed", True)
            )
            if owner_alive_local or (lid not in disk_exp_set and math.isfinite(exp) and exp >= now):
                refs.update(shas)
            elif prune_expired:
                expired_keys.append(lid)
    if prune_expired:
        for lid in expired_keys:
            _clear_lease_memory_state(lid)
    return refs


def _record_expired_live_pin(
    lease_id: str,
    overdue_seconds: float,
    stats_out: dict | None,
) -> None:
    global _OWNER_LIVENESS_SKIPS, _LONG_LIVED_OWNER_PINS, _MAX_EXPIRED_LIVE_PIN_SECONDS
    global _LONG_LIVED_WARNINGS_EMITTED, _LONG_LIVED_WARNINGS_SUPPRESSED
    warn_threshold = get_settings().artifact_long_lived_lease_warning_seconds
    is_long_lived = overdue_seconds >= warn_threshold and (warn_threshold > 0.0 or overdue_seconds > 0.0)
    tier = (
        int(math.floor(math.log2(max(1.0, overdue_seconds / warn_threshold))))
        if (is_long_lived and warn_threshold > 0.0)
        else 0
    )
    now_mono = time.monotonic()
    should_emit_log = False
    with _LOCK_METRICS_LOCK:
        _OWNER_LIVENESS_SKIPS += 1
        if overdue_seconds > _MAX_EXPIRED_LIVE_PIN_SECONDS:
            _MAX_EXPIRED_LIVE_PIN_SECONDS = overdue_seconds
        if is_long_lived:
            _LONG_LIVED_OWNER_PINS += 1
            prev = _LONG_LIVED_WARN_STATE.get(lease_id)
            if (
                prev is None
                or tier > prev[1]
                or prev[2] != warn_threshold
                or (now_mono - prev[0]) >= _LONG_LIVED_WARN_COOLDOWN_SECONDS
            ):
                should_emit_log = True
                _LONG_LIVED_WARN_STATE[lease_id] = (now_mono, tier, warn_threshold)
                _LONG_LIVED_WARNINGS_EMITTED += 1
            else:
                _LONG_LIVED_WARNINGS_SUPPRESSED += 1
    if stats_out is not None:
        stats_out["owner_liveness_skips"] = int(stats_out.get("owner_liveness_skips", 0)) + 1
        if overdue_seconds > float(stats_out.get("max_expired_live_pin_seconds", 0.0)):
            stats_out["max_expired_live_pin_seconds"] = round(overdue_seconds, 3)
        if is_long_lived:
            stats_out["long_lived_owner_pins"] = int(stats_out.get("long_lived_owner_pins", 0)) + 1
            stats_out.setdefault("warnings", []).append(
                f"Long-lived expired owner lease {lease_id} active (+{round(overdue_seconds, 1)}s past TTL); "
                "blobs preserved while owner OS lock remains held."
            )
    if should_emit_log:
        _log.warning(
            "artifact_long_lived_owner_lease_pin",
            extra={
                "lease_id": lease_id,
                "overdue_seconds": round(overdue_seconds, 3),
                "warning_threshold_seconds": warn_threshold,
                "escalation_tier": tier,
            },
        )


def _record_owner_probe_error(
    lease_id: str,
    detail: str | None,
    stats_out: dict | None,
) -> None:
    global _OWNER_LOCK_PROBE_ERRORS
    with _LOCK_METRICS_LOCK:
        _OWNER_LOCK_PROBE_ERRORS += 1
    msg = f"Owner lock probe error for {lease_id}: {detail or 'unknown'} (failing closed; lease and blobs preserved)"
    if stats_out is not None:
        stats_out["owner_lock_probe_errors"] = int(stats_out.get("owner_lock_probe_errors", 0)) + 1
        stats_out.setdefault("warnings", []).append(msg)
    _log.warning("artifact_owner_lock_probe_failed", extra={"lease_id": lease_id, "detail": detail})


def _record_owner_missing_lock(
    lease_id: str,
    stats_out: dict | None,
) -> None:
    global _OWNER_LOCK_PROBE_ERRORS
    with _LOCK_METRICS_LOCK:
        _OWNER_LOCK_PROBE_ERRORS += 1
    msg = (
        f"Missing owner lock file for expired lease {lease_id} "
        "(failing closed; lease and blobs preserved pending explicit recovery)"
    )
    if stats_out is not None:
        stats_out["owner_lock_probe_errors"] = int(stats_out.get("owner_lock_probe_errors", 0)) + 1
        stats_out["missing_owner_locks"] = int(stats_out.get("missing_owner_locks", 0)) + 1
        stats_out.setdefault("warnings", []).append(msg)
    _log.warning("artifact_owner_lock_missing", extra={"lease_id": lease_id})


def _collect_lease_refs(root: str, now: float, *, prune_expired: bool = False) -> set[str]:
    global _OWNER_LOCKS_CLEANED
    norm_root = _norm_real(root)
    stats_out: dict | None = getattr(_LEASE_SCAN_CTX, "stats", None)

    def _scan_dir_under_lock() -> set[str]:
        global _OWNER_LOCKS_CLEANED
        _assert_lease_lock_held(norm_root)
        refs: set[str] = set()
        expired_disk_lids: set[str] = set()
        seen_json_lids: set[str] = set()
        active_expired_live_lids: set[str] = set()
        owner_lock_fnames: list[str] = []
        ldir = _leases_dir(root)
        if os.path.lexists(ldir):
            if _is_reparse_or_link(ldir) or not os.path.isdir(ldir) or not _is_confined(norm_root, ldir):
                raise LeaseValidationError(
                    f"Unsafe or redirected artifact leases directory: {ldir!r}",
                    lease_file=".leases",
                    reason="lease_directory_unsafe",
                )
            for fname in os.listdir(ldir):
                if fname.endswith(".owner.lock") and not fname.startswith("."):
                    owner_lock_fnames.append(fname)
                    continue
                if fname.startswith(".") or not fname.endswith(".json"):
                    continue
                fpath = os.path.join(ldir, fname)
                if _is_reparse_or_link(fpath) or not _is_confined(norm_root, fpath):
                    raise LeaseValidationError(
                        f"Unsafe or symlinked artifact lease file: {fname!r}",
                        lease_file=fname,
                        reason="lease_file_unsafe",
                    )
                lid = fname[:-5]
                seen_json_lids.add(lid)
                try:
                    st = os.stat(fpath)
                    with open(fpath, "r", encoding="utf-8") as fh:
                        raw_text = fh.read()
                    doc = json.loads(raw_text, parse_constant=_reject_json_constant)
                    exp, shas = _validate_lease_doc(doc, st.st_mtime, now)
                    if exp >= now:
                        refs.update(shas)
                    else:
                        owner_state, owner_detail = _probe_owner_lock_state_locked(
                            root, norm_root, lid, unlink_if_free=False
                        )
                        if owner_state == OWNER_STATE_ALIVE:
                            refs.update(shas)
                            active_expired_live_lids.add(lid)
                            _record_expired_live_pin(lid, max(0.0, now - exp), stats_out)
                        elif owner_state == OWNER_STATE_UNKNOWN:
                            # Fail closed: unknown OS lock probe state preserves lease + lock + blobs.
                            refs.update(shas)
                            _record_owner_probe_error(lid, owner_detail, stats_out)
                        elif owner_state == OWNER_STATE_FREE:
                            expired_disk_lids.add(lid)
                            if prune_expired:
                                _clear_lease_memory_state(lid)
                                with _LOCK_METRICS_LOCK:
                                    _LONG_LIVED_WARN_STATE.pop(lid, None)
                                try:
                                    _retry_transient_fs_op(lambda p=fpath: os.remove(p))
                                except OSError as clean_exc:
                                    _log.warning("expired_lease_file_not_removed", extra={"path": fpath, "error": str(clean_exc)})
                                # Re-acquire & verify OS lock before unlinking `.owner.lock` (C11).
                                cleanup_state, cleanup_detail = _probe_owner_lock_state_locked(
                                    root, norm_root, lid, unlink_if_free=True
                                )
                                if cleanup_state == OWNER_STATE_FREE:
                                    with _LOCK_METRICS_LOCK:
                                        _OWNER_LOCKS_CLEANED += 1
                                    if stats_out is not None:
                                        stats_out["owner_locks_cleaned"] = int(stats_out.get("owner_locks_cleaned", 0)) + 1
                                elif cleanup_state == OWNER_STATE_UNKNOWN:
                                    _record_owner_probe_error(lid, cleanup_detail, stats_out)
                        else:
                            # OWNER_STATE_MISSING: a missing lock pathname is NOT proof of a dead owner
                            # (e.g. unlinked POSIX path while live fd still holds flock). Fail closed!
                            refs.update(shas)
                            _record_owner_missing_lock(lid, stats_out)
                except FileNotFoundError:
                    continue
                except LeaseValidationError:
                    raise
                except Exception as exc:
                    err_reason = "invalid_lease_file"
                    try:
                        st = os.stat(fpath)
                        if prune_expired and (now - st.st_mtime) > _MALFORMED_LEASE_QUARANTINE_SECONDS:
                            q_state, q_detail = _probe_owner_lock_state_locked(
                                root, norm_root, lid, unlink_if_free=False
                            )
                            if q_state == OWNER_STATE_UNKNOWN:
                                _record_owner_probe_error(lid, q_detail, stats_out)
                            elif q_state in (OWNER_STATE_FREE, OWNER_STATE_MISSING):
                                _quarantine_invalid_lease_file(ldir, norm_root, fpath, fname, now, str(exc))
                                if q_state == OWNER_STATE_FREE:
                                    c_state, _ = _probe_owner_lock_state_locked(
                                        root, norm_root, lid, unlink_if_free=True
                                    )
                                    if c_state == OWNER_STATE_FREE:
                                        with _LOCK_METRICS_LOCK:
                                            _OWNER_LOCKS_CLEANED += 1
                                        if stats_out is not None:
                                            stats_out["owner_locks_cleaned"] = int(stats_out.get("owner_locks_cleaned", 0)) + 1
                                continue
                    except FileNotFoundError:
                        continue
                    except LeaseValidationError:
                        raise
                    except Exception as exc:
                        _log.warning("an old lock file could not be cleaned up (%s)", type(exc).__name__)
                    raise LeaseValidationError(
                        f"Unreadable or invalid artifact lease file {fname}: {exc}",
                        lease_file=fname,
                        reason=err_reason,
                    ) from exc

            # C11: Clean orphaned dead `.owner.lock` files ONLY after authoritative OS lock acquisition.
            if prune_expired:
                for olfname in owner_lock_fnames:
                    lid = olfname[: -len(".owner.lock")]
                    if lid in seen_json_lids:
                        continue
                    olpath = os.path.join(ldir, olfname)
                    if not os.path.lexists(olpath):
                        continue
                    if _is_reparse_or_link(olpath) or not _is_confined(norm_root, olpath):
                        raise LeaseValidationError(
                            f"Unsafe or symlinked lease owner lock file: {olfname!r}",
                            lease_file=olfname,
                            reason="lease_owner_lock_unsafe",
                        )
                    orphan_state, orphan_detail = _probe_owner_lock_state_locked(
                        root, norm_root, lid, unlink_if_free=True
                    )
                    if orphan_state == OWNER_STATE_FREE:
                        with _LOCK_METRICS_LOCK:
                            _OWNER_LOCKS_CLEANED += 1
                        if stats_out is not None:
                            stats_out["owner_locks_cleaned"] = int(stats_out.get("owner_locks_cleaned", 0)) + 1
                    elif orphan_state == OWNER_STATE_ALIVE:
                        if stats_out is not None:
                            stats_out["owner_liveness_skips"] = int(stats_out.get("owner_liveness_skips", 0)) + 1
                    elif orphan_state == OWNER_STATE_UNKNOWN:
                        _record_owner_probe_error(lid, orphan_detail, stats_out)

        with _LOCK_METRICS_LOCK:
            stale_warn_lids = [k for k in _LONG_LIVED_WARN_STATE if k not in active_expired_live_lids]
            for k in stale_warn_lids:
                _LONG_LIVED_WARN_STATE.pop(k, None)

        refs.update(
            _scan_inflight_lease_refs(
                norm_root,
                now,
                prune_expired=prune_expired,
                expired_disk_lids=expired_disk_lids,
            )
        )
        return refs

    if not os.path.isdir(root):
        with _LEASE_LOCK:
            return _scan_inflight_lease_refs(norm_root, now, prune_expired=prune_expired)
    with _acquire_lease_lock(root):
        return _scan_dir_under_lock()


def imagery_url(investigation_id: str, kind: str) -> str:
    if kind not in IMAGERY_KINDS:
        raise ValueError(f"Unsupported imagery kind: {kind!r}")
    return f"/api/spill/{investigation_id}/imagery/{kind}"


def _verify_png_bytes(data: bytes) -> bool:
    """Strictly validates PNG magic, chunk framing + CRC-32, exact IEND termination,
    complete zlib IDAT decompression against IHDR dimensions (RB-12), and Pillow decode."""
    if not isinstance(data, (bytes, bytearray)):
        return False
    raw = bytes(data)
    if len(raw) < 33 or not raw.startswith(_PNG_MAGIC):
        return False

    pos = len(_PNG_MAGIC)
    saw_iend = False
    ihdr: tuple[int, int, int, int, int] | None = None
    idat_parts: list[bytes] = []

    while pos + 12 <= len(raw):
        length, ctype = struct.unpack(">I4s", raw[pos:pos + 8])
        chunk_end = pos + 12 + length
        if chunk_end > len(raw):
            return False
        chunk_crc = struct.unpack(">I", raw[pos + 8 + length:chunk_end])[0]
        if (zlib.crc32(raw[pos + 4:pos + 8 + length]) & 0xFFFFFFFF) != chunk_crc:
            return False
        payload = raw[pos + 8:pos + 8 + length]
        pos = chunk_end
        if ctype == b"IHDR":
            if length != 13 or ihdr is not None:
                return False
            w, h, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(">IIBBBBB", payload)
            if w <= 0 or h <= 0 or w * h > _MAX_VERIFY_PIXEL_COUNT:
                return False
            ihdr = (w, h, bit_depth, color_type, interlace)
        elif ctype == b"IDAT":
            if ihdr is None:
                return False
            idat_parts.append(payload)
        elif ctype == b"IEND":
            if length != 0:
                return False
            saw_iend = True
            break

    if not saw_iend or pos != len(raw) or ihdr is None or not idat_parts:
        return False

    w, h, bit_depth, color_type, interlace = ihdr
    channels = _PNG_CHANNELS.get(color_type)
    if channels is None:
        return False
    if interlace == 0:
        row_bytes = (w * channels * bit_depth + 7) // 8
        expected_raw_len = h * (1 + row_bytes)
        try:
            decomp = zlib.decompressobj()
            decoded_scanlines = decomp.decompress(b"".join(idat_parts), expected_raw_len + 1)
            if not decomp.eof or len(decoded_scanlines) != expected_raw_len:
                return False
        except zlib.error:
            return False
    else:
        max_interlaced_len = min(_MAX_VERIFY_PIXEL_COUNT * 8 + h * 7 + 7, 256 * 1024 * 1024)
        try:
            decomp = zlib.decompressobj()
            decoded_scanlines = decomp.decompress(b"".join(idat_parts), max_interlaced_len + 1)
            if not decomp.eof or not decoded_scanlines:
                return False
        except zlib.error:
            return False

    try:
        with Image.open(io.BytesIO(raw)) as img:
            if img.format != "PNG":
                return False
            img.load()
        return True
    except Exception:
        return False


def decode_png_data_uri(value: str) -> bytes | None:
    """Decodes a `data:image/png;base64,...` string into verified PNG bytes, or None."""
    if not isinstance(value, str) or not value.startswith(_DATA_URI_PREFIX):
        return None
    b64_part = value[len(_DATA_URI_PREFIX):]
    if not b64_part:
        return None
    try:
        raw = base64.b64decode(b64_part, validate=True)
    except (binascii.Error, ValueError):
        return None
    if not _verify_png_bytes(raw):
        return None
    return raw


def _file_matches_sha256_and_png(path: str, expected_sha256: str) -> bool:
    if _is_reparse_or_link(path) or not os.path.isfile(path):
        return False
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
        return raw.startswith(_PNG_MAGIC) and hashlib.sha256(raw).hexdigest() == expected_sha256
    except OSError:
        return False


def _file_header_valid(path: str) -> bool:
    if _is_reparse_or_link(path) or not os.path.isfile(path):
        return False
    try:
        st = os.stat(path)
        if st.st_size <= len(_PNG_MAGIC):
            return False
        with open(path, "rb") as fh:
            return fh.read(len(_PNG_MAGIC)) == _PNG_MAGIC
    except OSError:
        return False


def store_png_bytes(
    data: bytes,
    artifacts_dir: str | None = None,
    *,
    prune: bool = False,
    pinned_sha256s: set[str] | None = None,
) -> dict:
    """Atomically stores raw verified PNG bytes under content-addressed shard directories.

    Validates path & reparse-point confinement INSIDE `_acquire_artifact_lock()` immediately
    before `os.replace()` (RB-03 / IR-11) so concurrent shard tampering cannot escape root."""
    if not isinstance(data, (bytes, bytearray)) or not _verify_png_bytes(bytes(data)):
        raise ValueError("Artifact payload must be valid PNG bytes.")
    raw = bytes(data)
    digest = hashlib.sha256(raw).hexdigest()
    root = _resolve_root(artifacts_dir)
    norm_root = _norm_real(root)

    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            with _acquire_artifact_lock(root):
                blobs_dir = os.path.join(root, "blobs")
                shard_dir = os.path.join(blobs_dir, digest[:2])
                _reject_symlink_component(blobs_dir, "blobs directory")
                _reject_symlink_component(shard_dir, "shard directory")
                os.makedirs(shard_dir, exist_ok=True)
                target = _blob_path(digest, root)

                if _file_matches_sha256_and_png(target, digest):
                    try:
                        os.utime(target, None)
                    except OSError as exc:
                        _log.debug("the file time was not updated (%s)", type(exc).__name__)
                else:
                    tmp_path = os.path.join(shard_dir, f".{digest}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
                    try:
                        with open(tmp_path, "wb") as fh:
                            fh.write(raw)
                            fh.flush()
                            try:
                                os.fsync(fh.fileno())
                            except OSError as clean_exc:
                                _log.warning("artifact_not_flushed_to_disk", extra={"path": target, "error": str(clean_exc)})
                        # Re-verify confinement immediately prior to os.replace (IR-11)
                        _reject_symlink_component(blobs_dir, "blobs directory")
                        _reject_symlink_component(shard_dir, "shard directory")
                        _reject_symlink_component(target, "blob target")
                        if not _is_confined(norm_root, shard_dir):
                            raise ValueError("Resolved artifact path escapes artifacts root.")
                        try:
                            os.replace(tmp_path, target)
                        except (PermissionError, FileExistsError):
                            if not _file_matches_sha256_and_png(target, digest):
                                raise
                        if os.name != "nt":  # pragma: no cover - POSIX directory fsync
                            try:
                                dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
                                dir_fd = os.open(shard_dir, dir_flags)
                                try:
                                    os.fsync(dir_fd)
                                finally:
                                    os.close(dir_fd)
                            except OSError as exc:
                                _log.debug("the folder could not be synced to disk (%s)", type(exc).__name__)
                    finally:
                        try:
                            if os.path.exists(tmp_path):
                                os.remove(tmp_path)
                        except OSError as exc:
                            _log.warning("a temporary file could not be removed (%s)", type(exc).__name__)
            last_exc = None
            break
        except TimeoutError as exc:
            last_exc = exc
            with _LOCK_METRICS_LOCK:
                global _LOCK_RETRIES
                _LOCK_RETRIES += 1
            if attempt < 2:
                time.sleep(0.05 * (attempt + 1))
                continue
            raise
    if last_exc is not None:
        raise last_exc

    invalidate_artifact_health_cache()

    if prune:
        pinned = set(pinned_sha256s or set())
        pinned.add(digest)
        try:
            prune_artifacts(root, pinned_sha256s=pinned)
        except Exception as exc:  # pragma: no cover - defensive cleanup
            _log.warning("artifact_prune_failed", extra={"error": str(exc)})

    return {"sha256": digest, "bytes": len(raw), "content_type": "image/png"}


def load_png_bytes(sha256_hex: str, artifacts_dir: str | None = None) -> bytes | None:
    """Loads verified PNG bytes by content SHA-256 digest without acquiring `.retention.lock`."""
    try:
        path = _blob_path(sha256_hex, artifacts_dir)
    except ValueError as exc:
        _log.warning("artifact_path_validation_failed", extra={"error": str(exc)})
        invalidate_artifact_health_cache()
        return None
    if _is_reparse_or_link(path) or not os.path.isfile(path):
        invalidate_artifact_health_cache()
        return None
    try:
        if os.name != "nt" and hasattr(os, "O_NOFOLLOW"):  # pragma: no cover - POSIX O_NOFOLLOW
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as fh:
                data = fh.read()
        else:
            with open(path, "rb") as fh:
                data = fh.read()
        if not data.startswith(_PNG_MAGIC):
            invalidate_artifact_health_cache()
            return None
        if hashlib.sha256(data).hexdigest() != sha256_hex:
            _log.warning("artifact_sha256_mismatch_on_load", extra={"sha256": sha256_hex})
            invalidate_artifact_health_cache()
            return None
    except OSError:
        invalidate_artifact_health_cache()
        return None
    try:
        os.utime(path, None)
    except OSError as exc:
        _log.debug("the file time was not updated (%s)", type(exc).__name__)
    return data


def _extract_refs_from_sat(sat: dict | None, out: set[str]) -> None:
    if not isinstance(sat, dict):
        return
    refs = sat.get("imagery_artifacts")
    if not isinstance(refs, dict):
        return
    for entry in refs.values():
        if isinstance(entry, dict):
            sha = entry.get("sha256")
            if isinstance(sha, str) and _SHA256_RE.fullmatch(sha):
                out.add(sha)


def _db_change_signature() -> tuple:
    settings = get_settings()
    if not settings.database_enabled:
        return ("disabled",)
    fallback_seq = 0
    seq_degraded = False
    persisted_token: int | tuple | None = None
    try:
        from app.persistence import db as _db
        seq = _db.get_db_write_seq()
        if hasattr(_db, "get_db_write_seq_state"):
            _, fallback_seq, seq_degraded = _db.get_db_write_seq_state()
        if hasattr(_db, "get_persisted_db_write_seq"):
            p_seq, p_ok = _db.get_persisted_db_write_seq()
            persisted_token = p_seq if p_ok else ("seq_err", time.perf_counter_ns())
    except Exception:
        _db = None  # type: ignore[assignment]
        seq = -1
        fallback_seq = -1
        seq_degraded = True
        persisted_token = ("seq_err", time.perf_counter_ns())
    if settings.database_url and (
        settings.database_url.startswith("postgres://") or settings.database_url.startswith("postgresql://")
    ):
        # CP-01.6D (N6) LIMITATION: Multi-worker PostgreSQL artifact store coordination remains
        # unverified against a live PostgreSQL server in this environment.
        return ("postgres", seq, fallback_seq, seq_degraded, persisted_token)
    db_path = settings.database_path
    if not db_path or db_path == ":memory:":
        return ("memory", seq, fallback_seq, seq_degraded, time.perf_counter_ns())
    try:
        st_db = os.stat(db_path)
        db_tup = (st_db.st_mtime_ns, st_db.st_size)
    except OSError:
        db_tup = (0, 0)
    wal_path = db_path + "-wal"
    try:
        st_wal = os.stat(wal_path)
        wal_tup = (st_wal.st_mtime_ns, st_wal.st_size)
    except OSError:
        wal_tup = (0, 0)
    return ("sqlite", seq, fallback_seq, seq_degraded, persisted_token, db_tup, wal_tup)


def _new_lease_scan_stats() -> dict:
    return {
        "owner_liveness_skips": 0,
        "owner_locks_cleaned": 0,
        "owner_lock_probe_errors": 0,
        "long_lived_owner_pins": 0,
        "max_expired_live_pin_seconds": 0.0,
        "warnings": [],
    }


def _collect_lease_refs_with_stats(root: str, now: float, *, prune_expired: bool = False) -> tuple[set[str], dict]:
    stats = _new_lease_scan_stats()
    prev = getattr(_LEASE_SCAN_CTX, "stats", None)
    _LEASE_SCAN_CTX.stats = stats
    try:
        lease_refs = _collect_lease_refs(root, now, prune_expired=prune_expired)
    finally:
        _LEASE_SCAN_CTX.stats = prev
    return lease_refs, stats


def _collect_authoritative_references(
    root: str,
    now: float,
    *,
    referenced_sha256s: set[str] | None = None,
    pinned_sha256s: set[str] | None = None,
    prune_expired_leases: bool = False,
) -> tuple[set[str], set[str], dict, bool, str | None, str | None, str | None]:
    """Collects live SHA-256 refs split into `(committed_refs, lease_refs)` plus scan stats.

    `committed_refs` includes persisted DB refs, `_STORE`, explicit `referenced_sha256s`,
    and explicit `pinned_sha256s`. `lease_refs` captures active/pinned in-flight leases so
    pre-storage lease refs remain protected from pruning without triggering false missing-blob errors.
    Never called while `_ARTIFACT_LOCK` / `.retention.lock` is held (RB-02)."""
    committed_refs: set[str] = {
        s for s in (pinned_sha256s or set()) if isinstance(s, str) and _SHA256_RE.fullmatch(s)
    }
    lease_refs: set[str] = set()
    lease_stats = _new_lease_scan_stats()

    try:
        lease_refs, lease_stats = _collect_lease_refs_with_stats(
            root, now, prune_expired=prune_expired_leases
        )
    except Exception as exc:
        lease_file = getattr(exc, "lease_file", None)
        reason = getattr(exc, "reason", None) or "lease_reference_lookup_failed"
        _log.error("artifact_lease_lookup_failed", extra={"error": str(exc), "lease_file": lease_file})
        return committed_refs, lease_refs, lease_stats, False, reason, None, lease_file

    if referenced_sha256s is not None:
        for s in referenced_sha256s:
            if isinstance(s, str) and _SHA256_RE.fullmatch(s):
                committed_refs.add(s)
        return committed_refs, lease_refs, lease_stats, True, None, None, None

    try:
        from app.investigation.orchestrator import _STORE
        for inv in _STORE.values():
            _extract_refs_from_sat(getattr(inv, "satellite", None), committed_refs)
    except Exception as exc:
        _log.error("in_memory_reference_lookup_failed", extra={"error": str(exc)})
        return committed_refs, lease_refs, lease_stats, False, "in_memory_reference_lookup_failed", None, None

    settings = get_settings()
    if settings.database_enabled:
        try:
            from app.persistence import db as _db
            db_refs, _ = _db.collect_persisted_artifact_refs()
            committed_refs.update(db_refs)
            return committed_refs, lease_refs, lease_stats, True, None, None, None
        except Exception as exc:
            _log.error("artifact_reference_lookup_failed", extra={"error": str(exc)})
            return (
                committed_refs,
                lease_refs,
                lease_stats,
                False,
                getattr(exc, "category", None) or "database_reference_lookup_failed",
                getattr(exc, "offending_id", None),
                None,
            )

    db_path = settings.database_path
    if (
        not settings.database_url
        and db_path
        and db_path != ":memory:"
        and os.path.isfile(db_path)
        and os.path.getsize(db_path) > 0
    ):
        return committed_refs, lease_refs, lease_stats, False, "database_disabled_with_existing_db", None, None

    return committed_refs, lease_refs, lease_stats, True, None, None, None


def _base_status_payload(*, max_mb: int, max_age_days: int, deep_verify: bool) -> dict:
    settings = get_settings()
    ephemeral_remote = settings.artifacts_ephemeral_with_remote_db
    return {
        "status": "OK",
        "durable": not ephemeral_remote,
        "retention_blocked": False,
        "offending_investigation_id": None,
        "offending_lease_file": None,
        "ephemeral_warning": (
            "DATABASE_URL is set without an explicit durable ARTIFACTS_DIR; external artifacts use container-local storage unless kept inline."
            if ephemeral_remote
            else None
        ),
        "artifacts_dir_configured": settings.artifacts_dir_explicit,
        "integrity_mode": "deep_sha256" if deep_verify else "metadata_cached",
        "removed": 0,
        "freed_bytes": 0,
        "skipped_referenced": 0,
        "skipped_grace_period": 0,
        "referenced_count": 0,
        "referenced_bytes": 0,
        "unreferenced_count": 0,
        "unreferenced_bytes": 0,
        "corrupt_count": 0,
        "missing_referenced_count": 0,
        "pending_lease_refs": 0,
        "lease_protected_count": 0,
        "owner_liveness_skips": 0,
        "owner_lock_probe_errors": 0,
        "long_lived_owner_pins": 0,
        "max_expired_live_pin_seconds": 0.0,
        "long_lived_lease_warning_seconds": settings.artifact_long_lived_lease_warning_seconds,
        "warnings": [],
        "audit_ms": 0.0,
        "total_bytes": 0,
        "max_mb": max_mb,
        "max_age_days": max_age_days,
        "errors": 0,
        "reason": None,
    }


def _safe_unlink_victim(norm_root: str, fpath: str, blobs_root: str) -> None:
    """Confines and atomically unlinks `fpath` without following symlinks/junctions."""
    dirpath = os.path.dirname(fpath)
    fname = os.path.basename(fpath)
    if (
        _is_reparse_or_link(blobs_root)
        or _is_reparse_or_link(dirpath)
        or _is_reparse_or_link(fpath)
        or not _is_confined(norm_root, dirpath)
    ):
        raise ValueError(f"Refusing unsafe unlink outside artifacts root: {fpath!r}")
    if os.name != "nt" and hasattr(os, "O_NOFOLLOW"):  # pragma: no cover - POSIX dir_fd unlink
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW
        dir_fd = os.open(dirpath, dir_flags)
        try:
            os.unlink(fname, dir_fd=dir_fd)
        finally:
            os.close(dir_fd)
    else:
        os.remove(fpath)


def _scan_and_optionally_prune(
    artifacts_dir: str | None = None,
    *,
    max_mb: int | None = None,
    max_age_days: int | None = None,
    grace_seconds: int | None = None,
    referenced_sha256s: set[str] | None = None,
    pinned_sha256s: set[str] | None = None,
    allow_delete: bool,
    deep_verify: bool = True,
) -> dict:
    settings = get_settings()
    limit_mb = settings.artifact_retention_max_mb if max_mb is None else max(0, int(max_mb))
    limit_days = settings.artifact_retention_max_age_days if max_age_days is None else max(0, int(max_age_days))
    grace_s = settings.artifact_orphan_grace_seconds if grace_seconds is None else max(0, int(grace_seconds))
    result = _base_status_payload(max_mb=limit_mb, max_age_days=limit_days, deep_verify=deep_verify)

    root = _resolve_root(artifacts_dir)
    _reject_symlink_component(root, "artifacts root", allow_junction=True)
    norm_root = _norm_real(root)
    blobs_root = os.path.join(root, "blobs")

    max_age_s = limit_days * 86400 if limit_days > 0 else None
    max_bytes = limit_mb * 1024 * 1024 if limit_mb > 0 else None

    with _acquire_maint_lock():
        # Split-lock RB-02 protocol (retry outside .retention.lock on DB delta):
        #   - Phase 1 (NO .retention.lock held): read DB change signature, collect DB/_STORE/lease
        #     references (and conservatively quarantine expired-stale invalid lease files if allow_delete),
        #     walk blobs_root, and plan candidate victims.
        #   - Phase 2 (brief .retention.lock held): refresh fast in-memory/on-disk leases & _STORE,
        #     verify `post_db_sig == pre_db_sig`. If DB changed between phases while victims exist,
        #     NEVER run a full DB scan under `.retention.lock` — release immediately and retry Phase 1
        #     outside the global lock! Only if retries exhaust cleanly, defer deletion safely (`removed=0`).
        for phase_attempt in range(3):
            t_scan_start = time.perf_counter()
            result = _base_status_payload(max_mb=limit_mb, max_age_days=limit_days, deep_verify=deep_verify)
            now = time.time()
            pre_db_sig = _db_change_signature() if allow_delete else None
            committed_refs, lease_refs, lease_stats, refs_ok, fail_reason, offending_id, offending_lease = _collect_authoritative_references(
                root,
                now,
                referenced_sha256s=referenced_sha256s,
                pinned_sha256s=pinned_sha256s,
                prune_expired_leases=bool(allow_delete),
            )
            refs = committed_refs | lease_refs
            result["referenced_count"] = len(refs)
            result["lease_protected_count"] = len(lease_refs)
            result["owner_liveness_skips"] = int(lease_stats.get("owner_liveness_skips", 0))
            result["owner_lock_probe_errors"] = int(lease_stats.get("owner_lock_probe_errors", 0))
            result["long_lived_owner_pins"] = int(lease_stats.get("long_lived_owner_pins", 0))
            result["max_expired_live_pin_seconds"] = float(lease_stats.get("max_expired_live_pin_seconds", 0.0))
            scan_warnings: list[str] = list(lease_stats.get("warnings") or [])

            if not refs_ok:
                result["status"] = "ABORTED_REFERENCE_LOOKUP_FAILED"
                result["retention_blocked"] = True
                result["offending_investigation_id"] = offending_id
                result["offending_lease_file"] = offending_lease
                result["reason"] = fail_reason
                result["errors"] = 1
                result["warnings"] = scan_warnings
                result["audit_ms"] = round((time.perf_counter() - t_scan_start) * 1000.0, 3)
                _record_status(result)
                return result

            if _is_reparse_or_link(blobs_root) or (os.path.exists(blobs_root) and not _is_confined(norm_root, blobs_root)):
                result["status"] = "DEGRADED_INTEGRITY"
                result["reason"] = "blobs_root_is_symlink_or_junction"
                result["corrupt_count"] = 1
                result["missing_referenced_count"] = len(committed_refs)
                result["pending_lease_refs"] = len(lease_refs - committed_refs)
                result["warnings"] = scan_warnings
                result["audit_ms"] = round((time.perf_counter() - t_scan_start) * 1000.0, 3)
                _record_status(result)
                return result

            if not os.path.isdir(blobs_root):
                pending_only = len(lease_refs - committed_refs)
                result["missing_referenced_count"] = len(committed_refs)
                result["pending_lease_refs"] = pending_only
                if committed_refs:
                    result["status"] = "DEGRADED_INTEGRITY"
                    result["reason"] = "referenced_artifacts_missing"
                elif result["owner_lock_probe_errors"] > 0:
                    result["errors"] += result["owner_lock_probe_errors"]
                    result["status"] = "DEGRADED_CLEANUP_ERRORS"
                    result["reason"] = "owner_lock_probe_failed"
                result["warnings"] = scan_warnings
                result["audit_ms"] = round((time.perf_counter() - t_scan_start) * 1000.0, 3)
                _record_status(result)
                return result

            seen_valid_refs: set[str] = set()
            referenced_bytes = 0
            unreferenced_entries: list[tuple[float, int, str, str]] = []
            corrupt_files = 0
            corrupt_bytes = 0
            stale_temps: list[str] = []

            for dirpath, dirnames, filenames in os.walk(blobs_root, followlinks=False):
                if _is_reparse_or_link(dirpath) or not _is_confined(norm_root, dirpath):
                    dirnames[:] = []
                    corrupt_files += 1
                    continue
                for dname in list(dirnames):
                    dpath = os.path.join(dirpath, dname)
                    if _is_reparse_or_link(dpath) or not _is_confined(norm_root, dpath):
                        dirnames.remove(dname)
                        corrupt_files += 1
                for fname in filenames:
                    fpath = os.path.join(dirpath, fname)
                    if _is_reparse_or_link(fpath) or not _is_confined(norm_root, fpath):
                        corrupt_files += 1
                        continue
                    if ".tmp-" in fname:
                        if allow_delete:
                            try:
                                st = os.stat(fpath)
                                if (now - st.st_mtime) > 300:
                                    stale_temps.append(fpath)
                            except OSError as exc:
                                _log.debug("a temporary file disappeared during the scan (%s)", type(exc).__name__)
                        continue
                    if not fname.endswith(".png"):
                        continue
                    sha = fname[:-4]
                    try:
                        st = os.stat(fpath)
                    except OSError:
                        continue

                    is_valid = (
                        bool(_SHA256_RE.fullmatch(sha))
                        and (_file_matches_sha256_and_png(fpath, sha) if deep_verify else _file_header_valid(fpath))
                    )
                    if not is_valid:
                        corrupt_files += 1
                        corrupt_bytes += st.st_size
                        if sha in refs:
                            result["skipped_referenced"] += 1
                        continue

                    if sha in refs:
                        seen_valid_refs.add(sha)
                        referenced_bytes += st.st_size
                        result["skipped_referenced"] += 1
                    else:
                        unreferenced_entries.append((st.st_mtime, st.st_size, sha, fpath))

            missing_refs = len(committed_refs - seen_valid_refs)
            pending_lease_only = len((lease_refs - committed_refs) - seen_valid_refs)
            remaining_unref: list[tuple[float, int, str, str]] = []

            # Plan candidate age & size victims without holding store lock
            age_victims: list[tuple[float, int, str, str]] = []
            after_age: list[tuple[float, int, str, str]] = []
            if allow_delete and unreferenced_entries:
                for mtime, size, sha, fpath in unreferenced_entries:
                    age = now - mtime
                    if age < grace_s:
                        result["skipped_grace_period"] += 1
                        after_age.append((mtime, size, sha, fpath))
                        continue
                    if max_age_s is not None and age > max_age_s:
                        age_victims.append((mtime, size, sha, fpath))
                    else:
                        after_age.append((mtime, size, sha, fpath))

                size_victims: list[tuple[float, int, str, str]] = []
                if max_bytes is not None:
                    cur_total = referenced_bytes + corrupt_bytes + sum(item[1] for item in after_age)
                    if cur_total > max_bytes:
                        after_age.sort(key=lambda item: item[0])
                        for mtime, size, sha, fpath in after_age:
                            if cur_total <= max_bytes or (now - mtime) < grace_s:
                                remaining_unref.append((mtime, size, sha, fpath))
                                continue
                            cur_total -= size
                            size_victims.append((mtime, size, sha, fpath))
                    else:
                        remaining_unref = after_age
                else:
                    remaining_unref = after_age

                victims = age_victims + size_victims
            else:
                victims = []
                remaining_unref = unreferenced_entries

            # Phase 2 (microsecond critical section): NEVER performs a full DB scan under `.retention.lock`.
            retry_phase1 = False
            deferred_concurrent_db = False
            if allow_delete and (victims or stale_temps):
                with _acquire_artifact_lock(root):
                    now_lock = time.time()
                    for tmp_f in stale_temps:
                        try:
                            _safe_unlink_victim(norm_root, tmp_f, blobs_root)
                        except OSError as clean_exc:
                            _log.warning("stale_temp_file_not_removed", extra={"path": tmp_f, "error": str(clean_exc)})

                    if victims:
                        if _db_change_signature() != pre_db_sig:
                            if phase_attempt < 2:
                                retry_phase1 = True
                            else:
                                deferred_concurrent_db = True
                                for _mtime, size, sha, fpath in victims:
                                    result["skipped_referenced"] += 1
                                    remaining_unref.append((_mtime, size, sha, fpath))
                        else:
                            # Refresh authoritative leases & _STORE FIRST, then re-verify DB signature
                            # strictly AFTER the lease scan (F03): closes commit+release race inside Phase 2.
                            live_refs = set(refs)
                            phase2_lease_stats = _new_lease_scan_stats()
                            try:
                                prev_ctx = getattr(_LEASE_SCAN_CTX, "stats", None)
                                _LEASE_SCAN_CTX.stats = phase2_lease_stats
                                try:
                                    live_refs.update(_collect_lease_refs(root, now_lock, prune_expired=True))
                                finally:
                                    _LEASE_SCAN_CTX.stats = prev_ctx
                            except Exception as exc:
                                result["status"] = "ABORTED_REFERENCE_LOOKUP_FAILED"
                                result["retention_blocked"] = True
                                result["offending_lease_file"] = getattr(exc, "lease_file", None)
                                result["reason"] = getattr(exc, "reason", None) or "lease_reference_lookup_failed"
                                result["errors"] = 1
                                result["warnings"] = scan_warnings
                                result["audit_ms"] = round((time.perf_counter() - t_scan_start) * 1000.0, 3)
                                _record_status(result)
                                return result
                            if int(phase2_lease_stats.get("owner_lock_probe_errors", 0)) > 0:
                                result["owner_lock_probe_errors"] += int(phase2_lease_stats["owner_lock_probe_errors"])
                                for w in phase2_lease_stats.get("warnings") or []:
                                    if w not in scan_warnings:
                                        scan_warnings.append(w)
                            if int(phase2_lease_stats.get("long_lived_owner_pins", 0)) > 0:
                                result["long_lived_owner_pins"] = max(
                                    result["long_lived_owner_pins"],
                                    int(phase2_lease_stats["long_lived_owner_pins"]),
                                )
                                for w in phase2_lease_stats.get("warnings") or []:
                                    if w not in scan_warnings:
                                        scan_warnings.append(w)
                            result["owner_liveness_skips"] = max(
                                result["owner_liveness_skips"],
                                int(phase2_lease_stats.get("owner_liveness_skips", 0)),
                            )
                            result["max_expired_live_pin_seconds"] = max(
                                float(result["max_expired_live_pin_seconds"]),
                                float(phase2_lease_stats.get("max_expired_live_pin_seconds", 0.0)),
                            )
                            if referenced_sha256s is None:
                                try:
                                    from app.investigation.orchestrator import _STORE
                                    for inv in _STORE.values():
                                        _extract_refs_from_sat(getattr(inv, "satellite", None), live_refs)
                                except Exception:
                                    result["status"] = "ABORTED_REFERENCE_LOOKUP_FAILED"
                                    result["retention_blocked"] = True
                                    result["reason"] = "in_memory_reference_lookup_failed"
                                    result["errors"] = 1
                                    _record_status(result)
                                    return result

                            if _db_change_signature() != pre_db_sig:
                                if phase_attempt < 2:
                                    retry_phase1 = True
                                else:
                                    deferred_concurrent_db = True
                                    for _mtime, size, sha, fpath in victims:
                                        result["skipped_referenced"] += 1
                                        remaining_unref.append((_mtime, size, sha, fpath))
                            else:
                                for _mtime, size, sha, fpath in victims:
                                    if sha in live_refs:
                                        result["skipped_referenced"] += 1
                                        remaining_unref.append((_mtime, size, sha, fpath))
                                        continue
                                    try:
                                        st_now = os.stat(fpath)
                                        if (now_lock - st_now.st_mtime) < grace_s:
                                            result["skipped_grace_period"] += 1
                                            remaining_unref.append((st_now.st_mtime, st_now.st_size, sha, fpath))
                                            continue
                                        _safe_unlink_victim(norm_root, fpath, blobs_root)
                                        result["removed"] += 1
                                        result["freed_bytes"] += size
                                    except FileNotFoundError:
                                        continue
                                    except ValueError:
                                        corrupt_files += 1
                                        result["errors"] += 1
                                    except OSError:
                                        result["errors"] += 1
                                        remaining_unref.append((_mtime, size, sha, fpath))

            if retry_phase1:
                continue

            unref_bytes = sum(item[1] for item in remaining_unref)
            total_bytes = referenced_bytes + corrupt_bytes + unref_bytes

            result["referenced_bytes"] = referenced_bytes
            result["unreferenced_count"] = len(remaining_unref)
            result["unreferenced_bytes"] = unref_bytes
            result["corrupt_count"] = corrupt_files
            result["missing_referenced_count"] = missing_refs
            result["pending_lease_refs"] = pending_lease_only
            result["warnings"] = scan_warnings
            result["audit_ms"] = round((time.perf_counter() - t_scan_start) * 1000.0, 3)
            result["total_bytes"] = total_bytes

            if result["owner_lock_probe_errors"] > 0:
                result["errors"] += int(result["owner_lock_probe_errors"])

            if missing_refs > 0 or corrupt_files > 0:
                result["status"] = "DEGRADED_INTEGRITY"
                result["reason"] = "missing_or_corrupt_artifacts_detected"
            elif deferred_concurrent_db:
                result["reason"] = "concurrent_db_writes_deferred"
                if (
                    isinstance(pre_db_sig, tuple)
                    and len(pre_db_sig) >= 5
                    and isinstance(pre_db_sig[4], tuple)
                    and pre_db_sig[4][0] == "seq_err"
                ):
                    msg = "Cross-process persisted write sequence unavailable (`persistence_meta`); deferring artifact pruning."
                    if msg not in scan_warnings:
                        scan_warnings.append(msg)
            elif max_bytes is not None and total_bytes > max_bytes:
                result["status"] = "OVER_CAPACITY_REFERENCED"
                result["reason"] = "configured_retention_cap_exceeded_by_referenced_artifacts"
                _log.warning(
                    "artifact_retention_over_capacity",
                    extra={
                        "referenced_bytes": referenced_bytes,
                        "total_bytes": total_bytes,
                        "max_bytes": max_bytes,
                        "skipped_referenced": result["skipped_referenced"],
                    },
                )
            elif result["owner_lock_probe_errors"] > 0:
                result["status"] = "DEGRADED_CLEANUP_ERRORS"
                result["reason"] = "owner_lock_probe_failed"
            elif result["errors"] > 0:
                result["status"] = "DEGRADED_CLEANUP_ERRORS"
                result["reason"] = "artifact_unlink_errors"
            break

    _record_status(result)
    if result["removed"] > 0:
        _log.info(
            "artifact_retention_pruned",
            extra={
                "removed": result["removed"],
                "freed_bytes": result["freed_bytes"],
                "skipped_referenced": result["skipped_referenced"],
                "status": result["status"],
            },
        )
    return result


def _record_status(status_dict: dict) -> None:
    global _LAST_RETENTION_STATUS
    with _STATUS_LOCK:
        _LAST_RETENTION_STATUS = dict(status_dict)


def prune_artifacts(
    artifacts_dir: str | None = None,
    *,
    max_mb: int | None = None,
    max_age_days: int | None = None,
    grace_seconds: int | None = None,
    referenced_sha256s: set[str] | None = None,
    pinned_sha256s: set[str] | None = None,
    deep_verify: bool = False,
    coalesce: bool = False,
) -> dict:
    """Reference-aware garbage collection for unreferenced orphaned SAR artifacts.

    Defaults to `deep_verify=False` (RB-02) so routine cleanup avoids hashing the whole store;
    explicit full scrubbing runs via `audit_artifacts(deep=True)`."""
    global _LAST_COALESCED_PRUNE_TS
    if coalesce:
        now_m = time.monotonic()
        if not _PRUNE_COALESCE_LOCK.acquire(blocking=False):
            return {
                **_base_status_payload(
                    max_mb=get_settings().artifact_retention_max_mb if max_mb is None else max(0, int(max_mb)),
                    max_age_days=get_settings().artifact_retention_max_age_days if max_age_days is None else max(0, int(max_age_days)),
                    deep_verify=deep_verify,
                ),
                "status": "SKIPPED_COALESCED",
                "reason": "prune_already_in_progress",
            }
        try:
            if (now_m - _LAST_COALESCED_PRUNE_TS) < _PRUNE_COALESCE_SECONDS:
                return {
                    **_base_status_payload(
                        max_mb=get_settings().artifact_retention_max_mb if max_mb is None else max(0, int(max_mb)),
                        max_age_days=get_settings().artifact_retention_max_age_days if max_age_days is None else max(0, int(max_age_days)),
                        deep_verify=deep_verify,
                    ),
                    "status": "SKIPPED_COALESCED",
                    "reason": "recent_prune_cooldown",
                }
            _LAST_COALESCED_PRUNE_TS = now_m
            res = _scan_and_optionally_prune(
                artifacts_dir,
                max_mb=max_mb,
                max_age_days=max_age_days,
                grace_seconds=grace_seconds,
                referenced_sha256s=referenced_sha256s,
                pinned_sha256s=pinned_sha256s,
                allow_delete=True,
                deep_verify=deep_verify,
            )
            invalidate_artifact_health_cache()
            return res
        finally:
            _PRUNE_COALESCE_LOCK.release()

    try:
        return _scan_and_optionally_prune(
            artifacts_dir,
            max_mb=max_mb,
            max_age_days=max_age_days,
            grace_seconds=grace_seconds,
            referenced_sha256s=referenced_sha256s,
            pinned_sha256s=pinned_sha256s,
            allow_delete=True,
            deep_verify=deep_verify,
        )
    finally:
        invalidate_artifact_health_cache()


def audit_artifacts(
    artifacts_dir: str | None = None,
    *,
    max_mb: int | None = None,
    max_age_days: int | None = None,
    referenced_sha256s: set[str] | None = None,
    deep: bool = True,
) -> dict:
    """Non-destructive integrity & capacity audit across stored and referenced artifacts."""
    return _scan_and_optionally_prune(
        artifacts_dir,
        max_mb=max_mb,
        max_age_days=max_age_days,
        referenced_sha256s=referenced_sha256s,
        allow_delete=False,
        deep_verify=deep,
    )


def get_artifact_health_summary(*, force_refresh: bool = False) -> dict:
    """Bounded, single-flight, generation-guarded health summary for `/ready` & `/api/command-center` (IR-06)."""
    settings = get_settings()
    if settings.artifacts_ephemeral_with_remote_db and not settings.allow_ephemeral_artifacts_with_database_url:
        # The images are part of the investigation's own row, so they last exactly as long as the database does
        # (test_persistence_postgres.py reads them back in a new process). Nothing is on the container's disk.
        return {
            "status": "STORED_IN_DATABASE",
            "durable": settings.database_enabled,
            "decoupling_active": False,
            "retention_blocked": False,
            "integrity_mode": "inline_png",
        }
    try:
        root = _resolve_root()
        cache_key = (
            _norm_real(root),
            settings.database_path,
            settings.database_url,
            settings.database_enabled,
            settings.artifact_retention_max_mb,
            settings.artifact_retention_max_age_days,
            settings.artifact_orphan_grace_seconds,
            settings.artifact_long_lived_lease_warning_seconds,
        )
    except Exception as exc:
        _log.warning("artifact_health_summary_failed", extra={"error": str(exc)})
        return {
            "status": "UNAVAILABLE",
            "durable": False,
            "decoupling_active": settings.should_decouple_artifacts,
            "retention_blocked": False,
            "integrity_mode": "unavailable",
            "warning": "Artifact health check failed.",
        }

    while True:
        wait_event: threading.Event | None = None
        is_leader = False
        start_gen = 0

        with _HEALTH_CACHE_LOCK:
            now = time.monotonic()
            if not force_refresh:
                cached = _HEALTH_CACHE.get(cache_key)
                if cached is not None and (now - cached[0]) < _HEALTH_CACHE_TTL_SECONDS:
                    return dict(cached[2])
            if cache_key in _HEALTH_INFLIGHT:
                wait_event = _HEALTH_INFLIGHT[cache_key]
            else:
                wait_event = threading.Event()
                _HEALTH_INFLIGHT[cache_key] = wait_event
                is_leader = True
                start_gen = _HEALTH_GEN

        if not is_leader:
            wait_event.wait(timeout=15.0)
            force_refresh = False
            continue

        try:
            audit = audit_artifacts(deep=False)
            summary = {
                "status": audit["status"],
                "durable": audit["durable"],
                "decoupling_active": settings.should_decouple_artifacts,
                "retention_blocked": audit["retention_blocked"],
                "offending_investigation_id": audit.get("offending_investigation_id"),
                "offending_lease_file": audit.get("offending_lease_file"),
                "integrity_mode": audit["integrity_mode"],
                "over_capacity": audit["status"] == "OVER_CAPACITY_REFERENCED",
                "referenced_count": audit["referenced_count"],
                "referenced_bytes": audit["referenced_bytes"],
                "unreferenced_count": audit["unreferenced_count"],
                "total_bytes": audit["total_bytes"],
                "max_mb": audit["max_mb"],
                "corrupt_count": audit["corrupt_count"],
                "missing_referenced_count": audit["missing_referenced_count"],
                "pending_lease_refs": audit.get("pending_lease_refs", 0),
                "lease_protected_count": audit.get("lease_protected_count", 0),
                "owner_liveness_skips": audit.get("owner_liveness_skips", 0),
                "owner_lock_probe_errors": audit.get("owner_lock_probe_errors", 0),
                "long_lived_owner_pins": audit.get("long_lived_owner_pins", 0),
                "max_expired_live_pin_seconds": audit.get("max_expired_live_pin_seconds", 0.0),
                "long_lived_lease_warning_seconds": audit.get(
                    "long_lived_lease_warning_seconds", settings.artifact_long_lived_lease_warning_seconds
                ),
                "warnings": list(audit.get("warnings") or []),
                "audit_ms": audit.get("audit_ms", 0.0),
                "warning": (
                    audit.get("ephemeral_warning")
                    or audit.get("reason")
                    or ("long_lived_owner_lease_active" if audit.get("long_lived_owner_pins", 0) > 0 else None)
                    or ("owner_lock_probe_failed" if audit.get("owner_lock_probe_errors", 0) > 0 else None)
                ),
            }
            if audit["status"] != "UNAVAILABLE":
                with _HEALTH_CACHE_LOCK:
                    if _HEALTH_GEN == start_gen:
                        _HEALTH_CACHE[cache_key] = (time.monotonic(), start_gen, dict(summary))
            return summary
        except Exception as exc:
            _log.warning("artifact_health_summary_failed", extra={"error": str(exc)})
            return {
                "status": "UNAVAILABLE",
                "durable": False,
                "decoupling_active": settings.should_decouple_artifacts,
                "retention_blocked": False,
                "integrity_mode": "unavailable",
                "warning": "Artifact health check failed.",
            }
        finally:
            with _HEALTH_CACHE_LOCK:
                ev = _HEALTH_INFLIGHT.pop(cache_key, None)
                if ev is not None:
                    ev.set()


def _verify_existing_decoupled_refs(
    sat: dict,
    artifacts_dir: str | None,
    *,
    overwritten_kinds: set[str],
) -> None:
    """Verifies every pre-existing `imagery_artifacts` entry that is not being overwritten by
    verified inline bytes: valid SHA-256 format, blob exists on disk, SHA-256 matches, valid PNG."""
    existing_refs = sat.get("imagery_artifacts")
    if existing_refs is None:
        return
    if not isinstance(existing_refs, dict):
        raise ValueError("Invalid satellite.imagery_artifacts structure: expected dict.")
    for kind, entry in existing_refs.items():
        if kind in overwritten_kinds:
            continue
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid imagery_artifacts entry for kind={kind!r}.")
        sha = entry.get("sha256")
        if not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha):
            raise ValueError(f"Invalid SHA-256 digest in imagery_artifacts[{kind!r}].")
        blob = load_png_bytes(sha, artifacts_dir)
        if blob is None or not _verify_png_bytes(blob):
            raise RuntimeError(
                f"Existing decoupled artifact for kind={kind!r} ({sha}) is missing, invalid, or corrupt."
            )


def decouple_investigation_imagery(
    data: dict,
    inv_id: str | None = None,
    artifacts_dir: str | None = None,
    *,
    prune: bool = False,
    out_pinned_shas: set[str] | None = None,
    hold_lease: bool = False,
    lease_id: str | None = None,
    verify_existing: bool = False,
) -> tuple[dict, bool]:
    """Replaces inline `data:image/png;base64,...` strings inside `satellite`
    with `/api/spill/{id}/imagery/{kind}` pointers and content-addressed SHA-256 refs.

    Acquires (or extends caller's `lease_id`) an auto-renewed in-flight lease BEFORE
    storing or verifying blobs (`RB-01` / `F-01`). When `hold_lease=True`, caller releases
    `_cp013_lease_id` strictly after DB commit/rollback. When `verify_existing=True`, any
    pre-existing decoupled `imagery_artifacts` references not replaced by inline PNGs are
    validated on disk (existence + SHA-256 match + PNG decode) under the active lease."""
    if not isinstance(data, dict):
        return data, False
    sat = data.get("satellite")
    if not isinstance(sat, dict):
        return data, False

    eff_id = inv_id or data.get("id")
    if not eff_id or not isinstance(eff_id, str):
        return data, False

    existing_protected: set[str] = set()
    _extract_refs_from_sat(sat, existing_protected)

    decoded_items: list[tuple[str, str, bytes, str]] = []
    for kind, field_name in IMAGERY_KINDS.items():
        val = sat.get(field_name)
        raw = decode_png_data_uri(val) if isinstance(val, str) else None
        if raw is not None:
            sha = hashlib.sha256(raw).hexdigest()
            decoded_items.append((kind, field_name, raw, sha))

    overwritten_kinds = {kind for kind, _f, _raw, _s in decoded_items}
    if not decoded_items:
        if out_pinned_shas is not None and existing_protected:
            out_pinned_shas.update(existing_protected)
        if verify_existing and sat.get("imagery_artifacts") is not None:
            if not isinstance(sat.get("imagery_artifacts"), dict):
                raise ValueError("Invalid satellite.imagery_artifacts structure: expected dict.")
            for kind, entry in sat["imagery_artifacts"].items():
                if not isinstance(entry, dict) or not isinstance(entry.get("sha256"), str) or not _SHA256_RE.fullmatch(entry["sha256"]):
                    raise ValueError(f"Invalid imagery_artifacts entry for kind={kind!r}.")

        if lease_id and existing_protected:
            if not extend_artifact_lease(lease_id, existing_protected, artifacts_dir):
                raise RuntimeError(
                    f"Compaction/caller artifact lease {lease_id!r} could not be extended; failing closed."
                )
            if verify_existing:
                _verify_existing_decoupled_refs(sat, artifacts_dir, overwritten_kinds=overwritten_kinds)
        elif hold_lease and lease_id is None and existing_protected:
            existing_lease_id = acquire_artifact_lease(existing_protected, artifacts_dir, auto_renew=True)
            if verify_existing:
                try:
                    _verify_existing_decoupled_refs(sat, artifacts_dir, overwritten_kinds=overwritten_kinds)
                except Exception:
                    release_artifact_lease(existing_lease_id, artifacts_dir)
                    raise
            if existing_lease_id is not None:
                out = copy.copy(data)
                out["_cp013_lease_id"] = existing_lease_id
                return out, False
        elif verify_existing and sat.get("imagery_artifacts") is not None:
            _verify_existing_decoupled_refs(sat, artifacts_dir, overwritten_kinds=overwritten_kinds)
        return data, False

    pinned = {sha for _k, _f, _raw, sha in decoded_items}
    all_protected = pinned | existing_protected
    caller_owned_lease = lease_id is not None
    active_lease_id = lease_id
    if caller_owned_lease:
        if not extend_artifact_lease(active_lease_id, all_protected, artifacts_dir):
            raise RuntimeError(
                f"Compaction/caller artifact lease {active_lease_id!r} could not be extended; failing closed."
            )
    else:
        active_lease_id = acquire_artifact_lease(all_protected, artifacts_dir, auto_renew=bool(hold_lease))

    existing_refs = sat.get("imagery_artifacts")
    new_refs = dict(existing_refs) if isinstance(existing_refs, dict) else {}
    pending_updates: dict[str, str] = {}

    try:
        if verify_existing:
            _verify_existing_decoupled_refs(sat, artifacts_dir, overwritten_kinds=overwritten_kinds)
        for kind, field_name, raw, _sha in decoded_items:
            meta = store_png_bytes(raw, artifacts_dir, prune=False)
            url = imagery_url(eff_id, kind)
            pending_updates[field_name] = url
            new_refs[kind] = {
                "sha256": meta["sha256"],
                "bytes": meta["bytes"],
                "url": url,
            }
    except Exception:
        if not caller_owned_lease:
            release_artifact_lease(active_lease_id, artifacts_dir)
        raise

    if not hold_lease and not caller_owned_lease:
        release_artifact_lease(active_lease_id, artifacts_dir)

    if out_pinned_shas is not None:
        out_pinned_shas.update(all_protected)

    if prune:
        try:
            prune_artifacts(artifacts_dir, pinned_sha256s=all_protected)
        except Exception as exc:  # pragma: no cover - best-effort cleanup
            _log.warning("artifact_prune_failed", extra={"error": str(exc)})

    out = copy.copy(data)
    new_sat = dict(sat)
    new_sat.update(pending_updates)
    new_sat["imagery_artifacts"] = new_refs
    out["satellite"] = new_sat
    if hold_lease and active_lease_id is not None:
        out["_cp013_lease_id"] = active_lease_id
    return out, True


def resolve_investigation_imagery_bytes(
    inv_or_dict,
    kind: str,
    artifacts_dir: str | None = None,
) -> bytes | None:
    """Resolves verified PNG bytes for an investigation (`original`, `processed`, or `overlay`)."""
    field_name = IMAGERY_KINDS.get(kind)
    if field_name is None:
        return None
    if isinstance(inv_or_dict, dict):
        sat = inv_or_dict.get("satellite") or {}
    else:
        sat = getattr(inv_or_dict, "satellite", None) or {}
    if not isinstance(sat, dict):
        return None

    refs = sat.get("imagery_artifacts")
    if isinstance(refs, dict):
        entry = refs.get(kind)
        if isinstance(entry, dict) and isinstance(entry.get("sha256"), str):
            blob = load_png_bytes(entry["sha256"], artifacts_dir)
            if blob is not None:
                return blob

    inline_val = sat.get(field_name)
    if isinstance(inline_val, str):
        decoded = decode_png_data_uri(inline_val)
        if decoded is not None:
            return decoded

    return None
