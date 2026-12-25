"""
Investigation orchestrator - the seam that wires together every pipeline
stage described in Section 4 of the SIH brief:

  SAR imagery -> preprocessing -> detection -> segmentation ->
  characterisation -> environment conditions -> hindcast -> origin ->
  forecast -> AIS load -> spatial/temporal filter -> trajectory
  reconstruction -> behaviour analysis -> attribution scoring -> ranking

This is intentionally the ONLY module that "knows about" every other
module; each pipeline stage module (satellite/, drift/, ais/, scoring/)
has no dependency on this orchestrator, so they can be tested and reused
independently (see backend/tests/).
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

import numpy as np

from app.satellite.synthetic import generate_synthetic_sar_scene
from app.satellite.image_time import time_from_name
from app.satellite.real_image import load_real_scene
from app.satellite.preprocessing import lee_filter, normalize, simple_sea_mask
from app.satellite.detection import detect_oil_slick, normalize_verdict_label
from app.satellite.characterization import characterize_slick
from app.satellite.age import estimate_age
from app.satellite.visualization import (
    render_grayscale,
    render_detection_overlay,
    render_grayscale_bytes,
    render_detection_overlay_bytes,
)
from app.environment.adapters import resolve_environment_conditions
from app.drift.model import run_drift
from app.ais.pipeline import clean_records, spatial_filter, temporal_filter, reconstruct_trajectories, summarize_exclusions
from app.ais.adapters import GenericCSVAISAdapter, read_ship_file
from app.ais.live_provider import resolve_ais_records
from app.demo.scenario import build_demo_ais_fleet
from app.scoring.attribution import rank_candidates, DEFAULT_WEIGHTS, SEARCH_RADIUS_KM_DEFAULT, TIME_WINDOW_HOURS_DEFAULT
from datetime import timedelta
from app.config import get_settings
from app.logging_config import get_logger, StageTimer
from app.persistence import db as _db
from app.persistence import artifacts as _artifacts
from app.persistence import jobs as _jobs

_log = get_logger("orchestrator")

import threading
from collections import OrderedDict

# Fixed observation time for the deterministic demo scenario. Kept as a
# constant (not "now") so the whole pipeline - including the synthetic
# environment field - is exactly reproducible run to run.
TIME_UNKNOWN_NOTE = (
    "It is not known when the image was taken, so weather, drift and age are not given. "
    "Upload it again and enter the date and time (UTC) when the image was taken."
)
DEMO_OBSERVATION_TIME = datetime(2026, 8, 28, 6, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)


class _BoundedInvestigationStore(OrderedDict):
    """Thread-safe LRU in-memory store for investigations to prevent unbounded memory
    growth on memory-constrained production platforms (e.g. 512MB RAM containers).
    Older entries are safely evicted from memory because they are durably persisted
    in the database and rehydrated on-demand via get_investigation()."""

    def __init__(self, max_entries: int = 100):
        super().__init__()
        self.max_entries = max_entries
        self._lock = threading.RLock()

    def __setitem__(self, key, value):
        evicted: list[str] = []
        with self._lock:
            super().__setitem__(key, value)
            self.move_to_end(key)
            while len(self) > self.max_entries:
                ev_k, _ = self.popitem(last=False)
                evicted.append(ev_k)
        if evicted:
            _cleanup_evicted_registry_entries(evicted)

    def pop(self, key, *args):
        with self._lock:
            has_key = OrderedDict.__contains__(self, key)
            res = super().pop(key, *args)
        if has_key:
            _cleanup_evicted_registry_entries([key])
        return res

    def __getitem__(self, key):
        with self._lock:
            val = super().__getitem__(key)
            self.move_to_end(key)
            return val

    def get(self, key, default=None):
        with self._lock:
            if key in self:
                self.move_to_end(key)
                return super().__getitem__(key)
            return default

    def values(self):
        with self._lock:
            return list(super().values())

    def items(self):
        with self._lock:
            return list(super().items())

    def clear(self):
        with self._lock:
            super().clear()
        with _INV_UPDATE_LOCKS_GUARD:
            _INV_VERSIONS.clear()


class _LockSlot:
    __slots__ = ("lock", "refs")

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.refs = 0


_INV_UPDATE_LOCKS_GUARD = threading.Lock()
_INV_UPDATE_LOCKS: dict[str, _LockSlot] = {}
_INV_VERSIONS: dict[str, int] = {}
_STORE: _BoundedInvestigationStore = _BoundedInvestigationStore(max_entries=100)


def _cleanup_evicted_registry_entries(keys: list[str]) -> None:
    if not keys:
        return
    with _STORE._lock:
        with _INV_UPDATE_LOCKS_GUARD:
            for k in keys:
                if OrderedDict.__contains__(_STORE, k):
                    continue
                slot = _INV_UPDATE_LOCKS.get(k)
                if slot is None or slot.refs <= 0:
                    _INV_VERSIONS.pop(k, None)
                    if slot is not None and slot.refs <= 0:
                        _INV_UPDATE_LOCKS.pop(k, None)


@contextmanager
def _acquire_investigation_update_lock(inv_id: str):
    """Per-investigation lock with refcounted cleanup so idle/evicted IDs never
    accumulate indefinitely and active/waiting threads never experience split locks."""
    with _INV_UPDATE_LOCKS_GUARD:
        slot = _INV_UPDATE_LOCKS.get(inv_id)
        if slot is None:
            slot = _LockSlot()
            _INV_UPDATE_LOCKS[inv_id] = slot
        slot.refs += 1
    try:
        with slot.lock:
            yield
    finally:
        should_prune_version = False
        with _INV_UPDATE_LOCKS_GUARD:
            slot.refs -= 1
            if slot.refs <= 0:
                if _INV_UPDATE_LOCKS.get(inv_id) is slot:
                    _INV_UPDATE_LOCKS.pop(inv_id, None)
                should_prune_version = True
        if should_prune_version:
            _cleanup_evicted_registry_entries([inv_id])


def _publish_investigation_atomic(
    inv_id: str,
    candidate,
    new_ver: int,
    *,
    require_monotonic: bool = True,
):
    """Atomically publishes `candidate` into `_STORE` and `_INV_VERSIONS` using fixed lock order
    (`_STORE._lock` -> `_INV_UPDATE_LOCKS_GUARD`), rejecting stale monotonic downgrades."""
    evicted: list[str] = []
    target_ver = int(new_ver or 0)
    with _STORE._lock:
        with _INV_UPDATE_LOCKS_GUARD:
            existing = OrderedDict.get(_STORE, inv_id)
            existing_ver = int(getattr(existing, "_version", 0) or 0) if existing is not None else -1
            reg_ver = _INV_VERSIONS.get(inv_id, 0)
            if require_monotonic:
                if existing is not None and existing_ver >= target_ver:
                    if existing_ver > reg_ver:
                        _INV_VERSIONS[inv_id] = existing_ver
                    return existing
                if reg_ver > target_ver:
                    return existing
            if hasattr(candidate, "_version"):
                candidate._version = target_ver
            _INV_VERSIONS[inv_id] = max(reg_ver, target_ver) if require_monotonic else target_ver
            OrderedDict.__setitem__(_STORE, inv_id, candidate)
            _STORE.move_to_end(inv_id)
            while len(_STORE) > _STORE.max_entries:
                ev_k, _ = _STORE.popitem(last=False)
                evicted.append(ev_k)
    if evicted:
        _cleanup_evicted_registry_entries(evicted)
    return candidate


def _extract_committed_meta(saved_flag: bool, inv_id: str) -> tuple[bool, dict | None]:
    """Reads `_db.get_last_save_result()` defensively and reports whether DB COMMIT succeeded."""
    meta: dict | None = None
    try:
        raw_meta = _db.get_last_save_result() if hasattr(_db, "get_last_save_result") else None
        if isinstance(raw_meta, dict) and raw_meta.get("investigation_id") in (None, inv_id):
            meta = raw_meta
    except Exception:
        meta = None
    is_committed = bool(saved_flag) or (isinstance(meta, dict) and meta.get("committed") is True)
    return is_committed, meta


def _publish_persisted_with_recovery(
    inv_id: str,
    candidate,
    target_ver: int,
) -> tuple[object, list[str], bool]:
    """Publishes a DB-committed investigation into `_STORE` monotonically.

    When initial publication raises an ordinary `Exception`, attempts best-effort
    reconciliation from authoritative committed DB state and preserves monotonic
    `_INV_VERSIONS` tracking. Returns `(published_candidate, warnings, cache_ok)`."""
    warnings: list[str] = []
    target_v = max(1, int(target_ver or 0))
    if hasattr(candidate, "_version"):
        candidate._version = max(int(getattr(candidate, "_version", 0) or 0), target_v)
    try:
        published = _publish_investigation_atomic(inv_id, candidate, target_v, require_monotonic=True)
        return (published if published is not None else candidate), warnings, True
    except Exception as pub_exc:
        warnings.append(f"post_commit_cache_publication_failed: {pub_exc}")
        try:
            _log.warning(
                "post_commit_cache_publication_failed",
                extra={"investigation_id": inv_id, "target_version": target_v, "error": str(pub_exc)},
            )
        except Exception:
            pass

    reconciled_cand = candidate
    reconciled_ver = target_v
    try:
        loaded = _db.load_investigation(inv_id)
        if isinstance(loaded, dict):
            reconciled_cand = _rehydrated_from_dict(loaded)
            if hasattr(reconciled_cand, "persisted"):
                reconciled_cand.persisted = True
            reconciled_ver = max(
                reconciled_ver,
                int(getattr(reconciled_cand, "_version", 0) or loaded.get("_version") or 0),
            )
    except Exception as load_exc:
        warnings.append(f"post_commit_db_reconciliation_load_failed: {load_exc}")
        try:
            _log.warning(
                "post_commit_db_reconciliation_load_failed",
                extra={"investigation_id": inv_id, "error": str(load_exc)},
            )
        except Exception:
            pass

    try:
        published = _publish_investigation_atomic(
            inv_id, reconciled_cand, reconciled_ver, require_monotonic=True
        )
        eff_pub = published if published is not None else reconciled_cand
        if hasattr(eff_pub, "persisted"):
            eff_pub.persisted = True
        try:
            _log.warning(
                "post_commit_cache_reconciled_from_db",
                extra={"investigation_id": inv_id, "reconciled_version": reconciled_ver},
            )
        except Exception:
            pass
        return eff_pub, warnings, True
    except Exception as rec_exc:
        warnings.append(f"post_commit_cache_reconciliation_incomplete: {rec_exc}")
        try:
            _log.error(
                "post_commit_cache_reconciliation_incomplete",
                extra={
                    "investigation_id": inv_id,
                    "target_version": reconciled_ver,
                    "error": str(rec_exc),
                },
            )
        except Exception:
            pass
        try:
            with _STORE._lock:
                with _INV_UPDATE_LOCKS_GUARD:
                    prev_reg = _INV_VERSIONS.get(inv_id, 0)
                    if reconciled_ver > prev_reg:
                        _INV_VERSIONS[inv_id] = reconciled_ver
        except Exception:
            pass
        return reconciled_cand, warnings, False


def get_registry_stats() -> dict[str, int]:
    """Observability helper reporting bounded sizes of `_STORE`, `_INV_UPDATE_LOCKS`, and `_INV_VERSIONS`."""
    with _STORE._lock:
        store_count = len(_STORE)
    with _INV_UPDATE_LOCKS_GUARD:
        lock_count = len(_INV_UPDATE_LOCKS)
        version_count = len(_INV_VERSIONS)
    return {
        "store_count": store_count,
        "update_lock_count": lock_count,
        "version_registry_count": version_count,
    }


def _sanitize_for_json(val):
    if isinstance(val, dict):
        return {k: _sanitize_for_json(v) for k, v in val.items()}
    elif isinstance(val, (list, tuple)):
        return [_sanitize_for_json(v) for v in val]
    elif isinstance(val, float):
        if math.isnan(val) or not math.isfinite(val):
            return 0.0
        return val
    return val


@dataclass
class Investigation:
    id: str
    created_at: str
    mode: str  # "demo" | "custom_ais"
    data_sources: dict
    satellite: dict
    environment: dict
    drift: dict
    ais_summary: dict
    candidates: list
    progress_log: list = field(default_factory=list)
    # Reproducibility (see README.md "Reproducibility" section): the exact
    # configuration this run actually used, so a re-run with the same
    # inputs and the same config_used values is expected to produce the
    # same result. Populated by run_investigation(); defaults to an empty
    # dict only for any (test-only) construction path that omits it.
    config_used: dict = field(default_factory=dict)
    # Total wall-clock processing time for the whole pipeline, in
    # milliseconds. Individual stage durations are in each progress_log
    # entry's "duration_ms" field.
    processing_time_ms: float | None = None
    # Section 7 (auth): the username that created this investigation, or
    # "anonymous" when AUTH_ENABLED=false (the default) - see app/auth.py.
    # Not included in to_dict() (ownership is an access-control concern, not
    # investigation content) but used by main.py's _require() to enforce
    # per-owner access when auth is enabled.
    owner: str = "anonymous"
    persisted: bool = False
    decisions: list = field(default_factory=list)  # recorded by people, newest first
    _version: int = field(default=0, init=False, repr=False, compare=False)

    def to_dict(self):
        raw = {
            "id": self.id,
            "created_at": self.created_at,
            "mode": self.mode,
            "data_sources": self.data_sources,
            "satellite": self.satellite,
            "environment": self.environment,
            "drift": self.drift,
            "ais_summary": self.ais_summary,
            "candidates": [c.to_dict() for c in self.candidates],
            "progress_log": self.progress_log,
            "config_used": self.config_used,
            "processing_time_ms": self.processing_time_ms,
            "persisted": self.persisted,
            "decisions": self.decisions,
        }
        return _finalize_investigation_dict(self, raw)


def _finalize_investigation_dict(obj, raw: dict) -> dict:
    if getattr(obj, "cache_reconciliation_incomplete", False):
        raw["cache_reconciliation_incomplete"] = True
        raw["persistence_warning"] = (
            "Investigation committed to database, but in-memory cache reconciliation was incomplete."
        )
    return _sanitize_for_json(raw)


def _drift_result_to_dict(dr) -> dict:
    def pt(p):
        if p is None:
            return None
        return {"t_offset_hours": p.t_offset_hours, "timestamp": p.timestamp, "lat": p.lat, "lon": p.lon,
                "uncertainty_km": p.uncertainty_km, "label": p.label}
    return {
        "observed": pt(dr.observed),
        "backward_track": [pt(p) for p in dr.backward_track],
        "forward_track": [pt(p) for p in dr.forward_track],
        "probable_origin": pt(dr.probable_origin),
        "origin_confidence": dr.origin_confidence,
        "environment_source": dr.environment_source,
        "wind_drift_factor": dr.wind_drift_factor,
        "wind_deflection_deg": dr.wind_deflection_deg,
        "drift_status": getattr(dr, "drift_status", "COMPLETED"),
        "notes": dr.notes,
    }


_HOST_PATH_RE = re.compile(
    r"""(?:[A-Za-z]:\\[^\s'"\]\)]+|/(?:var|home|Users|app|opt|etc|tmp|mnt|srv|root|usr)/[^\s'"\]\)]*)"""
)


def _sanitize_fallback_reason(text: str | None) -> str | None:
    if not isinstance(text, str):
        return text
    return _HOST_PATH_RE.sub("[redacted-path]", text)


def _check_execution_deadline(
    deadline: float | None,
    cancel_event: threading.Event | None,
    timeout_s: float,
    stage: str,
) -> None:
    ctrl = _jobs.get_active_execution_control() if hasattr(_jobs, "get_active_execution_control") else None
    if ctrl is not None and ctrl.phase in ("committing", "committed"):
        return
    if cancel_event is not None and cancel_event.is_set():
        # Distinguish timeout vs user cancellation if deadline passed
        if deadline is not None and time.monotonic() >= deadline:
            raise _jobs.ProcessingTimeoutError(
                f"Processing exceeded {timeout_s:.1f}s limit during '{stage}'."
            )
        raise _jobs.InvestigationCancelledError(
            f"Processing cancelled cooperatively before/after '{stage}'."
        )
    if deadline is not None and time.monotonic() >= deadline:
        raise _jobs.ProcessingTimeoutError(
            f"Processing exceeded {timeout_s:.1f}s limit during '{stage}'."
        )


def _resolve_detector_used(det, detector_provenance: str) -> str:
    if detector_provenance == "CLASSICAL_DARK_SPOT_ML_FALLBACK":
        return "classical_dark_spot_ml_fallback"
    d_name = getattr(det, "detector_name", "classical_dark_spot") or "classical_dark_spot"
    if d_name.startswith("classical"):
        return "classical_dark_spot"
    m_info = getattr(det, "model_provenance_info", None) or {}
    runtime = str(m_info.get("inference_runtime") or "").lower()
    if "onnx" in runtime or "_onnx_" in str(getattr(det, "method", "")):
        return "ml_onnx_cpu"
    return "ml_pytorch"


def _clear_unanalysed(det, analysed_mask) -> None:
    """No detection may lie in, or right beside, a part of the scene that has no data."""
    if analysed_mask is not None and det.mask.shape == analysed_mask.shape:
        det.mask &= analysed_mask


def _evaluate_ml_outcome(ml_det, engine, threshold: float) -> str | None:
    """Shared strict/fallback evaluation rules for both `detector=auto` and `detector=ml`."""
    if not getattr(engine, "available", False):
        errs = "; ".join(_sanitize_fallback_reason(e) or "" for e in (getattr(engine, "load_errors", None) or []))
        return f"ML engine unavailable in this environment ({errs})."
    if (
        getattr(ml_det, "method", None) in ("ml_prototype_inference_error", "ml_prototype_invalid_output")
        or not getattr(ml_det, "success", False)
    ):
        return (
            "ML inference raised a runtime exception, or produced an invalid/malformed "
            "output (unsupported input, unexpected tensor shape, NaN/Inf confidence, "
            "empty/invalid model output) - see detection_notes for safe diagnostics."
        )
    sc = getattr(ml_det, "scene_classification", None)
    mask = getattr(ml_det, "mask", None)
    # "No slick" is a valid answer on a clean scene; an Oil/Uncertain verdict without a region is not.
    no_slick_verdict = isinstance(sc, dict) and sc.get("oil_status") in ("NO_OIL", "LOOKALIKE")
    if mask is None or (mask.sum() == 0 and not no_slick_verdict):
        return "ML segmenter produced an empty/invalid mask (no region above its detection threshold)."
    if not math.isfinite(getattr(ml_det, "confidence", float("nan"))):
        return f"ML confidence value was not finite ({ml_det.confidence!r}) - treated as an invalid result rather than trusted."
    if sc is None and ml_det.confidence < threshold:
        return (
            f"ML confidence ({ml_det.confidence:.2f}) is below the configured, heuristic "
            f"fallback threshold ({threshold:.2f} - see README_ML_STATUS.md)."
        )
    return None


def run_investigation(
    mode: str = "demo",
    ais_csv_path: str | None = None,
    search_radius_km: float = SEARCH_RADIUS_KM_DEFAULT,
    time_window_hours: float = TIME_WINDOW_HOURS_DEFAULT,
    weights: dict | None = None,
    image_path: str | None = None,
    detector: str = "classical",
    center_lat: float = 19.05,
    center_lon: float = 71.20,
    observed_time_override: datetime | None = None,
    owner: str = "anonymous",
    input_file_sha256: str | None = None,
    progress_callback: Callable[[str], None] | None = None,
    allow_fallback: bool | None = None,
    timeout_seconds: float | None = None,
    cancel_event: threading.Event | None = None,
    original_filename: str | None = None,
    channel_order: str | None = None,
) -> Investigation:
    """
    mode: "demo" (synthetic offline scenario) | "custom_ais" (demo scene +
    uploaded AIS CSV) | "real_satellite" (uploaded GeoTIFF/PNG SAR image;
    image_path required; ais_csv_path is optional and used only when that file
    covers the place and time of the slick's estimated origin).

    detector: "classical" (default, always available) | "ml" (only
    meaningful for a dual-polarization real_satellite upload - see
    app/ml/detector.py and app/ml/README_ML_STATUS.md for why this is
    labelled a prototype, synthetic-trained detector, not a validated one).

    input_file_sha256: sha256 of the uploaded SAR image, computed by the
    caller (app/main.py) while streaming it to disk. Recorded verbatim in
    config_used for reproducibility (Phase 21/22) - this function never
    computes or re-derives it, so a caller that omits it (any mode besides
    real_satellite, or a direct/test call) simply gets None here rather
    than a silently wrong hash of the wrong thing.

    observed_time_override: when the image was taken, as entered by the user. Without it, a real image's
    time comes from its metadata or its name (original_filename, since image_path is a temporary name).
    """
    settings = get_settings()
    guard_deadline, guard_cancel = _jobs.get_execution_guard()
    eff_cancel = cancel_event or guard_cancel
    eff_timeout_s = (
        float(timeout_seconds)
        if timeout_seconds is not None
        else float(settings.processing_timeout_seconds or 0.0)
    )
    if timeout_seconds is not None and timeout_seconds > 0:
        eff_deadline = time.monotonic() + eff_timeout_s
    elif guard_deadline is not None:
        eff_deadline = guard_deadline
    elif eff_timeout_s > 0:
        eff_deadline = time.monotonic() + eff_timeout_s
    else:
        eff_deadline = None

    progress = []
    total_timer = StageTimer()
    _stage_timer = StageTimer()

    def log(step, stage: str | None = None, outcome: str = "ok", details: dict | None = None):
        nonlocal _stage_timer
        duration = _stage_timer.elapsed_ms()
        clean_stage = stage or step.lower().replace(" ", "_").replace("-", "_").replace("(", "").replace(")", "").strip("_")
        _check_execution_deadline(eff_deadline, eff_cancel, eff_timeout_s, clean_stage)
        entry = {
            "step": step,
            "stage": clean_stage,
            "duration_ms": duration,
            "ts": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            "outcome": outcome,
        }
        if details:
            entry["details"] = details
        progress.append(entry)
        if progress_callback:
            try:
                progress_callback(clean_stage)
            except Exception:
                pass
        _log.info(
            "pipeline_stage_completed",
            extra={
                "investigation_id": inv_id,
                "step": step,
                "stage": clean_stage,
                "duration_ms": duration,
                "outcome": outcome,
                **(details or {}),
            },
        )
        _stage_timer = StageTimer()

    inv_id = str(uuid.uuid4())
    for _ in range(5):
        with _STORE._lock:
            in_store = OrderedDict.__contains__(_STORE, inv_id)
        if not in_store:
            break
        inv_id = str(uuid.uuid4())
    _log.info(
        "investigation_started",
        extra={"investigation_id": inv_id, "mode": mode, "detector": detector},
    )

    # ---- 1. Satellite scene -------------------------------------------------
    geolocation_is_assumed = False
    geolocation_source = "synthetic_demo_scene"
    geotiff_metadata_info = None
    detector_provenance = "CLASSICAL_DARK_SPOT"
    scene_source = "SYNTHETIC_DEMO"
    dataset_reference = "Zenodo Sentinel-1 SAR Oil Spill Dataset (reference) -> SYNTHETIC_DEMO"
    ml_notes: list = []
    ml_model_info = None  # Part E/G/H: structured model-provenance metadata, only populated when
    # the ML path was actually attempted (see app/ml/detector.py::MLDetectorEngine.get_model_info) -
    # stays None for the classical-only / synthetic-demo paths, which have no "model" to report on.

    if mode == "real_satellite":
        if not image_path:
            raise ValueError("real_satellite mode requires image_path")
        scene = load_real_scene(image_path, center_lat=center_lat, center_lon=center_lon, channel_order=channel_order)
        file_time = scene.acquired_at or time_from_name(original_filename or os.path.basename(image_path))
        if observed_time_override and observed_time_override.tzinfo:
            observed_time_override = observed_time_override.astimezone(timezone.utc).replace(tzinfo=None)
        observed_time = observed_time_override or file_time
        observed_time_source = "entered_by_user" if observed_time_override else "file" if file_time else None
        if observed_time_override and file_time and abs(observed_time - file_time) > timedelta(minutes=10):
            ml_notes.append(
                f"The entered image time ({observed_time:%Y-%m-%d %H:%M} UTC) differs from the one in the file "
                f"({file_time:%Y-%m-%d %H:%M} UTC). The entered time was used."
            )
        channel_note = ""
        if scene.is_dual_pol:
            channel_note = f", channel order {'read from the file' if scene.file_channel_order else 'entered by the user'}"
            if channel_order and scene.file_channel_order and channel_order != scene.file_channel_order:
                ml_notes.append(
                    f"The entered channel order ({channel_order}) differs from the one in the file "
                    f"({scene.file_channel_order}). The one in the file was used."
                )
        image, gt = scene.image, scene.geotransform
        geolocation_is_assumed = scene.geolocation_is_assumed
        geolocation_source = scene.geolocation_source
        geotiff_metadata_info = scene.geotiff_metadata
        scene_source = "USER_UPLOADED_REAL_IMAGE"
        if geolocation_is_assumed:
            location_note = (
                "Scene location and pixel size are unknown (only ASSUMED), so area in km², coordinates, "
                "drift and age are not given. "
                + ((geotiff_metadata_info or {}).get("reason") or "This image format carries no map position.")
            )
        else:
            location_note = (
                "Scene location was read from the file's own embedded GeoTIFF geo-referencing tags "
                "(real, not assumed) - see app/satellite/geotiff_metadata.py."
            )
        dataset_reference = (
            f"User-uploaded SAR-like image ({os.path.basename(image_path)}, "
            f"{'dual-pol VV/VH' if scene.is_dual_pol else 'single-band'}{channel_note}). {location_note}"
        )
        log("Real satellite scene loaded")
    else:
        observed_time = observed_time_override or DEMO_OBSERVATION_TIME
        observed_time_source = "demo_scenario"
        image, gt = generate_synthetic_sar_scene()
        log("Satellite scene loaded")

    # ---- 2. Preprocessing -------------------------------------------------
    despeckled = lee_filter(image, window=7)
    norm = normalize(despeckled)
    sea_mask = simple_sea_mask(norm)
    analysed_mask = scene.analysed_mask if mode == "real_satellite" else None
    if analysed_mask is not None:
        sea_mask &= analysed_mask
    log("SAR preprocessing completed")

    # ---- 3. Detection + segmentation --------------------------------------
    #
    # ML -> Classical fallback policy (see MODEL_CARD.md / README_ML_STATUS.md
    # "ML confidence & fallback" section for the full rationale):
    #
    #   detector="classical"            -> classical detector, always.
    #   detector="ml", non-dual-pol     -> classical detector (ML genuinely
    #                                      cannot run without 2 real channels).
    #   detector="ml", dual-pol input   -> attempt ML inference; automatically
    #                                      re-run the classical detector instead
    #                                      if the ML engine is unavailable, its
    #                                      output mask is invalid (or empty
    #                                      without a No-Oil/Lookalike verdict), or its
    #                                      own confidence is below
    #                                      ML_FALLBACK_CONFIDENCE_THRESHOLD.
    #                                      The response always says which
    #                                      detector actually produced the
    #                                      final result - never silently, and
    #                                      never presented as if the ML model
    #                                      had produced it.
    eff_allow_fallback = (detector != "ml") if allow_fallback is None else bool(allow_fallback)
    is_flat_scene = getattr(scene, "is_flat_scene", False) if mode == "real_satellite" else False
    raw_dynamic_range = getattr(scene, "raw_dynamic_range", None) if mode == "real_satellite" else None
    fallback_used = False
    fallback_reason = None

    if detector == "auto":
        if mode == "real_satellite" and scene.is_dual_pol:
            from app.ml.detector import get_ml_engine, ML_FALLBACK_CONFIDENCE_THRESHOLD
            engine = get_ml_engine()
            if engine.available:
                try:
                    ml_det = engine.detect(scene.vv, scene.vh, width_km=getattr(scene, "width_km", None))
                    _clear_unanalysed(ml_det, analysed_mask)
                except Exception as e:
                    from app.satellite.detection import DetectionResult
                    ml_det = DetectionResult(
                        mask=np.zeros_like(scene.vv, dtype=bool),
                        candidate_masks=[],
                        confidence=0.0,
                        method="ml_prototype_inference_error",
                        success=False,
                        notes=[f"ML engine exception ({type(e).__name__})"],
                    )
                eval_fallback_reason = _evaluate_ml_outcome(ml_det, engine, ML_FALLBACK_CONFIDENCE_THRESHOLD)
                if eval_fallback_reason is None:
                    det = ml_det
                    detector_provenance = ml_det.provenance
                    ml_model_info = ml_det.model_provenance_info
                else:
                    if not eff_allow_fallback:
                        raise RuntimeError(f"ML detection failed: {_sanitize_fallback_reason(eval_fallback_reason)}")
                    ml_model_info = ml_det.model_provenance_info
                    det = detect_oil_slick(norm, sea_mask, is_flat_scene=is_flat_scene, raw_dynamic_range=raw_dynamic_range)
                    det.method = "classical_dark_spot_ml_fallback"
                    detector_provenance = "CLASSICAL_DARK_SPOT_ML_FALLBACK"
                    fallback_used = True
                    fallback_reason = _sanitize_fallback_reason(eval_fallback_reason)
                    if det.scene_classification:
                        det.scene_classification["detector_name"] = "Classical Detector (ML Fallback)"
                    ml_notes.append(f"{getattr(engine, 'provenance', 'ML_UNAVAILABLE')}: Auto mode fell back to Classical SAR detector ({fallback_reason}).")
            else:
                safe_errs = "; ".join(_sanitize_fallback_reason(e) or "" for e in engine.load_errors)
                if not eff_allow_fallback:
                    raise RuntimeError(
                        f"ML detector is unavailable in this environment ({safe_errs}). "
                        "Select 'Classical' or 'Auto' detector mode."
                    )
                det = detect_oil_slick(norm, sea_mask, is_flat_scene=is_flat_scene, raw_dynamic_range=raw_dynamic_range)
                det.method = "classical_dark_spot_ml_fallback"
                detector_provenance = "CLASSICAL_DARK_SPOT_ML_FALLBACK"
                fallback_used = True
                fallback_reason = f"ML engine unavailable in this environment ({safe_errs})."
                if det.scene_classification:
                    det.scene_classification["detector_name"] = "Classical Detector (ML Fallback)"
                ml_notes.append(f"{getattr(engine, 'provenance', 'ML_UNAVAILABLE')}: Auto mode fell back to Classical SAR detector ({fallback_reason}).")
        else:
            if not eff_allow_fallback:
                raise ValueError(
                    "ML detector requires a dual-polarization (VV+VH) SAR image (2 channels: VV, VH). "
                    "The uploaded image is single-band."
                )
            det = detect_oil_slick(norm, sea_mask, is_flat_scene=is_flat_scene, raw_dynamic_range=raw_dynamic_range)
            detector_provenance = "CLASSICAL_DARK_SPOT"
            ml_notes.append(
                "Auto mode selected Classical SAR Detector: the image is single-band (1 channel). "
                "The deep learning ML models require dual-polarization (VV+VH) SAR imagery."
            )
    elif detector == "ml":
        if mode == "real_satellite":
            if not scene.is_dual_pol:
                if not eff_allow_fallback:
                    raise ValueError(
                        "ML detector requires a dual-polarization (VV+VH) SAR image (2 channels: VV, VH). "
                        "The uploaded image is single-band. Select 'Auto' or 'Classical' detector mode."
                    )
                det = detect_oil_slick(norm, sea_mask, is_flat_scene=is_flat_scene, raw_dynamic_range=raw_dynamic_range)
                det.method = "classical_dark_spot_ml_fallback"
                detector_provenance = "CLASSICAL_DARK_SPOT_ML_FALLBACK"
                fallback_used = True
                fallback_reason = "Uploaded image is not dual-polarization (VV+VH) - the ML models require a genuine 2-channel input."
                if det.scene_classification:
                    det.scene_classification["detector_name"] = "Classical Detector (ML Fallback)"
                ml_notes.append(
                    "ML detector was requested but the uploaded image is not dual-polarization "
                    "(VV+VH) - the ML models require a genuine 2-channel input. Classical SAR "
                    "Detection / Fallback was run instead; this is NOT an ML result."
                )
            else:
                from app.ml.detector import get_ml_engine, ML_FALLBACK_CONFIDENCE_THRESHOLD
                engine = get_ml_engine()
                if not engine.available and not eff_allow_fallback:
                    safe_errs = "; ".join(_sanitize_fallback_reason(e) or "" for e in engine.load_errors)
                    raise RuntimeError(
                        f"ML detector is unavailable in this environment ({safe_errs}). "
                        "Select 'Classical' or 'Auto' detector mode."
                    )
                try:
                    ml_det = engine.detect(scene.vv, scene.vh, width_km=getattr(scene, "width_km", None))
                    _clear_unanalysed(ml_det, analysed_mask)
                except Exception as e:
                    if not eff_allow_fallback:
                        raise RuntimeError(f"ML engine raised an unexpected exception: {type(e).__name__}: {_sanitize_fallback_reason(str(e))}")
                    from app.satellite.detection import DetectionResult
                    try:
                        fallback_mask = np.zeros_like(scene.vv, dtype=bool)
                    except Exception:
                        fallback_mask = np.zeros((0, 0), dtype=bool)
                    ml_det = DetectionResult(
                        mask=fallback_mask,
                        candidate_masks=[],
                        confidence=0.0,
                        method="ml_prototype_inference_error",
                        notes=[
                            f"{getattr(engine, 'provenance', 'ML_UNAVAILABLE')}: the ML engine raised an unexpected "
                            f"exception outside its own safety wrapper ({type(e).__name__}). "
                            "Treated as a failed ML result, never a crash."
                        ],
                    )

                ml_model_info = ml_det.model_provenance_info
                eval_fallback_reason = _evaluate_ml_outcome(ml_det, engine, ML_FALLBACK_CONFIDENCE_THRESHOLD)

                if eval_fallback_reason is not None:
                    if not eff_allow_fallback:
                        raise RuntimeError(f"ML detection failed: {_sanitize_fallback_reason(eval_fallback_reason)}")
                    det = detect_oil_slick(norm, sea_mask, is_flat_scene=is_flat_scene, raw_dynamic_range=raw_dynamic_range)
                    det.method = "classical_dark_spot_ml_fallback"
                    detector_provenance = "CLASSICAL_DARK_SPOT_ML_FALLBACK"
                    fallback_used = True
                    fallback_reason = _sanitize_fallback_reason(eval_fallback_reason)
                    if det.scene_classification:
                        det.scene_classification["detector_name"] = "Classical Detector (ML Fallback)"
                    ml_notes.append(
                        f"{getattr(engine, 'provenance', 'ML_UNAVAILABLE')}: " + eval_fallback_reason + " Classical SAR "
                        "Detection / Fallback was run instead and is what actually produced this "
                        "result. This fallback does NOT indicate the ML model worked - it indicates "
                        "the ML path did not produce a usable result and the classical baseline was "
                        "used in its place."
                    )
                    ml_notes.extend(ml_det.notes)
                else:
                    det = ml_det
                    detector_provenance = ml_det.provenance
                    if ml_det.scene_classification and ml_det.scene_classification.get("oil_status") != "LIKELY_OIL":
                        status = ml_det.scene_classification["oil_status"]
                        label = ml_det.scene_classification["label"]
                        conf_pct = ml_det.scene_classification["confidence"] * 100
                        if status == "NO_OIL":
                            ml_notes.append(
                                f"ML scene classifier predicts No-Oil (model score {conf_pct:.1f}%). Even if a "
                                "segmentation mask is shown below, this scene is NOT classified as containing "
                                "oil - do not present this as a confirmed or likely spill."
                            )
                        elif status == "LOOKALIKE":
                            ml_notes.append(
                                f"ML scene classifier predicts Lookalike (model score {conf_pct:.1f}%) - a SAR dark "
                                "region resembling oil but attributable to another cause (e.g. low-wind area, ship "
                                "wake, natural slick, rain). Even if a segmentation mask is shown below, this "
                                "is NOT a confirmed or likely oil detection - it is an uncertain SAR anomaly."
                            )
                        else:
                            ml_notes.append(
                                f"ML classifier score ({conf_pct:.1f}%, predicted {label}) is below the "
                                "configured fallback threshold for treating any class prediction as reliable - "
                                "insufficient confidence to classify this scene as oil, no-oil, or lookalike."
                            )
        else:
            if not allow_fallback:
                raise ValueError("ML detector requires a dual-polarization (VV+VH) SAR image. The synthetic demo scene is single-band. Select 'Auto' or 'Classical' detector mode.")
            det = detect_oil_slick(norm, sea_mask, is_flat_scene=is_flat_scene, raw_dynamic_range=raw_dynamic_range)
            det.method = "classical_dark_spot_ml_fallback"
            detector_provenance = "CLASSICAL_DARK_SPOT_ML_FALLBACK"
            fallback_used = True
            fallback_reason = "Synthetic demo scene is single-band (ML requires dual-pol VV+VH)."
            if det.scene_classification:
                det.scene_classification["detector_name"] = "Classical Detector (ML Fallback)"
            ml_notes.append(
                "ML detector was requested on synthetic demo scene which is not dual-polarization "
                "(VV+VH). Classical SAR Detection / Fallback was run instead."
            )
    else:
        det = detect_oil_slick(norm, sea_mask, is_flat_scene=is_flat_scene, raw_dynamic_range=raw_dynamic_range)
        detector_provenance = "CLASSICAL_DARK_SPOT"
    if analysed_mask is not None:
        _clear_unanalysed(det, analysed_mask)
        # The detectors saw filler here; people must see that there is no data.
        image = np.where(analysed_mask, image, 0)
        norm = np.where(analysed_mask, norm, 0)
        det.notes.insert(0, f"{100 * (1 - analysed_mask.mean()):.0f}% of the scene has no data and was not analysed (shown in black).")
    from app.investigation.policy import CLASSICAL_REVIEW_NOTE, send_classical_oil_to_review
    if send_classical_oil_to_review(mode, detector_provenance, det.scene_classification):
        det.notes.insert(0, CLASSICAL_REVIEW_NOTE)
    log("Oil slick detected" if det.mask.sum() > 0 else "No oil slick detected")
    _log.info(
        "detection_completed",
        extra={
            "investigation_id": inv_id,
            "detector_provenance": detector_provenance,
            "fallback_occurred": fallback_used,
            "detection_confidence": det.confidence,
        },
    )

    # ---- 4. Characterisation ------------------------------------------------
    geometry = characterize_slick(det.mask, det.confidence, gt)
    location_unknown = geometry is not None and geolocation_is_assumed
    if location_unknown:
        geometry = geometry.without_location()
        det.notes.append(location_note)
    elif geometry is not None and (geotiff_metadata_info or {}).get("crs_kind") == "projected":
        det.notes.append("On the map, the satellite picture is drawn upright and is slightly off towards its corners. The slick outline is in its true place.")
    time_unknown = geometry is not None and observed_time is None
    if time_unknown:
        det.notes.append(TIME_UNKNOWN_NOTE)
    unknown = "location" if location_unknown else "image time" if time_unknown else None
    log("Slick geometry calculated")
    env = None
    env_error_message = None

    if geometry is None or unknown:
        # SCIENTIFIC HONESTY GUARD (spec Sections 10/21/37): if no slick was
        # detected, there is no location/time to hindcast from and no origin
        # to anchor an AIS search around. Rather than fabricate a phantom
        # origin (which would produce a meaningless drift track and an AIS
        # candidate list correlated with nothing real), we stop the chain
        # here and return a clearly-labelled "no detection" result. This
        # mirrors what a real investigator would do: no slick, no case to
        # open yet.
        log(f"{f'{unknown.capitalize()} unknown' if unknown else 'No slick detected'} - hindcast and AIS attribution skipped")
        env = None
        age = None
        drift_dict = {
            "observed": None, "backward_track": [], "forward_track": [],
            "probable_origin": None, "origin_confidence": None,
            "environment_source": None, "wind_drift_factor": None,
            "wind_deflection_deg": None,
            "notes": [
                note for note, applies in ((location_note, location_unknown), (TIME_UNKNOWN_NOTE, time_unknown)) if applies
            ] if unknown else [
                "No oil slick was detected in this scene; hindcast/forecast requires a detected slick location and time, so it was not computed."
            ],
        }
        if location_unknown:
            drift_dict["drift_status"] = "LOCATION_UNKNOWN"
        elif time_unknown:  # its place is still known, and the map is drawn around it
            drift_dict["drift_status"] = "TIME_UNKNOWN"
            drift_dict["observed"] = {
                "t_offset_hours": 0.0, "timestamp": None, "lat": round(geometry.centroid_lat, 5),
                "lon": round(geometry.centroid_lon, 5), "uncertainty_km": 1.0, "label": "Observed",
            }
        from app.investigation.policy import NO_AIS_REASON, evaluate_attribution_eligibility
        policy_eval = evaluate_attribution_eligibility(
            scene_classification=det.scene_classification,
            mask=det.mask,
            observed_time=observed_time,
            min_mask_area_px=settings.min_attribution_mask_px,
            ais_records=[],
            ais_available=mode != "real_satellite",
            no_ais_reason=f"Your ship file was not compared, because the scene's {unknown} is unknown." if ais_csv_path and unknown else NO_AIS_REASON,
        )
        if location_unknown:
            policy_eval.evidence_provenance["observed_location_verified"] = False
        attribution_gated = not policy_eval.eligible
        attribution_status = policy_eval.status
        attribution_decision_reason = policy_eval.reason
        ais_summary = {
            "total_raw_records": 0, "cleaned_records": 0, "within_spatial_filter": 0,
            "within_final_filter": 0, "unique_vessels_in_window": 0,
            "search_radius_km": search_radius_km, "time_window_hours": time_window_hours,
            "window_start": None, "window_end": None, "ais_source": "NOT_RUN",
            "reference_dataset": (
                "AIS analysis was not run because "
                + (f"the scene's {unknown} is unknown." if unknown else "no oil slick was detected to anchor a search location/time around.")
            ),
            "excluded_vessels": [],
            "attribution_status": attribution_status,
            "attribution_gated": attribution_gated,
            "attribution_decision_reason": attribution_decision_reason,
            "evidence_provenance": policy_eval.evidence_provenance,
        }
        candidates = []
        log(f"Investigation ready ({unknown} unknown)" if unknown else "Investigation ready (no detection)")
    else:
        # ---- 5. Environment conditions at slick location/time -----------------
        env = None
        env_error_message = None
        try:
            env = resolve_environment_conditions(
                geometry.centroid_lat,
                geometry.centroid_lon,
                observed_time,
                allow_synthetic=(mode != "real_satellite"),
                mode=mode,
            )
            log("Environmental conditions loaded")
        except Exception as e:
            env_error_message = str(e)
            _log.warning("environment_resolution_failed", extra={"error": env_error_message, "mode": mode})
            if mode != "real_satellite":
                from app.environment.adapters import SyntheticEnvironmentAdapter
                env = SyntheticEnvironmentAdapter().fetch(
                    geometry.centroid_lat, geometry.centroid_lon, observed_time, fallback_reason=env_error_message
                )
                log("Environmental conditions loaded (synthetic fallback)")
            else:
                log("Environmental data unavailable (synthetic substitution refused in real_satellite mode)")

        # ---- 6. Age estimate ----------------------------------------------------
        try:
            age = estimate_age(geometry.aspect_ratio, geometry.area_km2, env.wind_speed_ms) if (env and env.wind_speed_ms is not None) else None
        except Exception:
            age = None

        # ---- 7. Hindcast + forecast ----------------------------------------------
        if env is not None:
            try:
                drift = run_drift(
                    geometry.centroid_lat, geometry.centroid_lon, observed_time,
                    backward_hours=settings.drift_backward_hours,
                    forward_hours=settings.drift_forward_hours,
                    allow_synthetic=(mode != "real_satellite"),
                    mode=mode,
                )
                log("Hindcast completed")
                log("Spill origin estimated")
                log("Forecast generated")

                origin_lat, origin_lon = drift.probable_origin.lat, drift.probable_origin.lon
                origin_time = datetime.fromisoformat(drift.probable_origin.timestamp)
                drift_dict = _drift_result_to_dict(drift)
            except Exception as e:
                _log.warning("drift_simulation_failed", extra={"error": str(e)})
                origin_lat, origin_lon = geometry.centroid_lat, geometry.centroid_lon
                origin_time = observed_time
                drift_dict = {
                    "observed": {"t_offset_hours": 0.0, "timestamp": observed_time.isoformat(), "lat": round(origin_lat, 5), "lon": round(origin_lon, 5), "uncertainty_km": 1.0, "label": "Observed"},
                    "backward_track": [],
                    "forward_track": [],
                    "probable_origin": None,
                    "origin_confidence": "none",
                    "environment_source": "UNAVAILABLE",
                    "wind_drift_factor": 0.03,
                    "wind_deflection_deg": 15.0,
                    "drift_status": "UNAVAILABLE",
                    "notes": [f"Drift simulation could not be completed: {e}"],
                }
        else:
            # Operational honesty guard: Real satellite mode refuses silent synthetic drift
            origin_lat, origin_lon = geometry.centroid_lat, geometry.centroid_lon
            origin_time = observed_time
            drift_dict = {
                "observed": {
                    "t_offset_hours": 0.0,
                    "timestamp": observed_time.isoformat(),
                    "lat": round(origin_lat, 5),
                    "lon": round(origin_lon, 5),
                    "uncertainty_km": 1.0,
                    "label": "Observed",
                },
                "backward_track": [],
                "forward_track": [],
                "probable_origin": None,
                "origin_confidence": "none",
                "environment_source": "UNAVAILABLE",
                "wind_drift_factor": 0.03,
                "wind_deflection_deg": 15.0,
                "drift_status": "UNAVAILABLE",
                "notes": [
                    f"Drift reconstruction unavailable: real metocean data (wind/ocean current) could not be retrieved ({env_error_message}). "
                    "Per scientific safety mandate, synthetic demonstration fields are not substituted in real_satellite mode."
                ],
            }
            log("Drift reconstruction skipped (real environmental data unavailable)")

        # ---- 8. AIS load --------------------------------------------------------
        from app.investigation.policy import (
            NO_AIS_REASON, evaluate_attribution_eligibility, has_ais_for_scene, is_real_ais_on_demo_scene,
        )
        window_start = origin_time - timedelta(hours=time_window_hours)
        window_end = origin_time + timedelta(hours=time_window_hours)
        no_ais_reason = NO_AIS_REASON
        ship_file = None
        if mode == "custom_ais" and ais_csv_path:
            adapter = GenericCSVAISAdapter()
            raw_records = adapter.read(ais_csv_path)
            ais_source_tag = "USER_UPLOADED_CSV"
            ais_reference_dataset = (
                "User-uploaded AIS CSV (MarineCadastre-compatible or generically-headered "
                "export), normalized via GenericCSVAISAdapter (see DATA_PIPELINE.md)."
            )
        elif mode == "live_ais":
            # Section 3: attempts a configured live AIS provider first,
            # falling back to the synthetic demo fleet (never silently -
            # ais_reference_dataset always states which one actually
            # happened and, on fallback, why) - see app/ais/live_provider.py.
            synthetic_fleet = build_demo_ais_fleet(origin_lat, origin_lon, origin_time)
            window_start_probe = origin_time - timedelta(hours=time_window_hours)
            window_end_probe = origin_time + timedelta(hours=time_window_hours)
            raw_records, ais_source_tag, ais_reference_dataset = resolve_ais_records(
                origin_lat, origin_lon, search_radius_km, window_start_probe, window_end_probe,
                fallback_records=synthetic_fleet,
                fallback_source_tag="SYNTHETIC_DEMO",
                fallback_reference=(
                    "MarineCadastre AIS (https://marinecadastre.gov/accessais/) - canonical field "
                    "schema only; the ships are a simulated demo fleet (see DATA_PIPELINE.md)."
                ),
            )
        elif mode == "real_satellite":
            raw_records = []
            ais_source_tag = "NOT_RUN"
            ais_reference_dataset = NO_AIS_REASON
            if ais_csv_path and drift_dict["probable_origin"] is None:
                no_ais_reason = (
                    "Your ship file was not compared, because the slick's origin could not be estimated without weather data."
                )
            elif ais_csv_path:
                ship_file = read_ship_file(ais_csv_path, origin_lat, origin_lon, search_radius_km, window_start, window_end)
                no_ais_reason = ship_file.not_covered
                if ship_file.records:
                    raw_records = ship_file.records
                    ais_source_tag = "USER_UPLOADED_CSV"
                    ais_reference_dataset = "Your ship file, uploaded with this image. Ships that are not in the file are not compared."
        else:
            raw_records = build_demo_ais_fleet(origin_lat, origin_lon, origin_time)
            ais_source_tag = "SYNTHETIC_DEMO"
            ais_reference_dataset = (
                "MarineCadastre AIS (https://marinecadastre.gov/accessais/) - canonical field "
                "schema only; the ships are a simulated demo fleet (see DATA_PIPELINE.md)."
            )

        # ---- Attribution Gating (Centralized Policy: app/investigation/policy.py) ----
        policy_eval = evaluate_attribution_eligibility(
            scene_classification=det.scene_classification,
            mask=det.mask,
            observed_time=observed_time,
            min_mask_area_px=settings.min_attribution_mask_px,
            ais_records=raw_records,
            ais_available=has_ais_for_scene(mode, ais_source_tag),
            real_ais_on_demo_scene=is_real_ais_on_demo_scene(mode, ais_source_tag),
            no_ais_reason=no_ais_reason,
        )
        attribution_gated = not policy_eval.eligible
        attribution_status = policy_eval.status
        attribution_decision_reason = policy_eval.reason
        if mode == "real_satellite" and ais_csv_path and attribution_gated:
            # The case must not hold any ship from the file, whichever gate withheld the comparison.
            raw_records, ship_file, ais_source_tag = [], None, "NOT_RUN"
            ais_reference_dataset = no_ais_reason or f"Your ship file was not compared. {attribution_decision_reason}"
        ships_compared = ais_source_tag != "NOT_RUN"
        log("AIS traffic reconstructed" if ships_compared else "AIS analysis skipped (no real AIS data for this scene)")

        total_raw = len(raw_records)
        cleaned = clean_records(raw_records)
        duplicates = total_raw - len(cleaned)
        if ship_file:  # it holds only the nearby part of the file
            total_raw = ship_file.total

        # ---- 9. Spatial + temporal filtering -------------------------------------
        spatial = spatial_filter(cleaned, origin_lat, origin_lon, search_radius_km)
        filtered = temporal_filter(spatial, window_start, window_end)
        if ships_compared:
            log("Irrelevant vessels filtered")

        # ---- 10. Trajectory reconstruction ---------------------------------------
        # detection_lat/lon = the raw satellite-observed slick location
        # (geometry.centroid_*), distinct from origin_lat/lon (the
        # hindcast-estimated origin) - see SIH requirement D.
        trajectories = reconstruct_trajectories(
            filtered, origin_lat, origin_lon,
            detection_lat=geometry.centroid_lat, detection_lon=geometry.centroid_lon,
        )
        if ships_compared:
            log("Vessel behaviour analysed")

        # ---- 10a. Explain nearby-but-excluded vessels -----------------------------
        excluded_vessels = summarize_exclusions(
            cleaned, {t.mmsi for t in trajectories},
            origin_lat, origin_lon, search_radius_km, window_start, window_end,
        )
        if attribution_gated:
            candidates = []
            log(f"Attribution safety gate applied: {attribution_status}")
            _log.info(
                "attribution_safety_gate_applied",
                extra={
                    "investigation_id": inv_id,
                    "attribution_status": attribution_status,
                    "oil_status": policy_eval.oil_status,
                    "mask_area_px": policy_eval.mask_pixels,
                },
            )
        else:
            # ---- 11. Attribution scoring + ranking -----------------------------------
            candidates = rank_candidates(
                trajectories, origin_lat, origin_lon, origin_time,
                search_radius_km=search_radius_km, time_window_hours=time_window_hours,
                weights=weights or DEFAULT_WEIGHTS,
                detection_time=observed_time,
            )
            log("Candidate scoring completed")
            log("Vessel ranking generated")

        log("Investigation ready")
        _log.info(
            "ais_attribution_completed",
            extra={
                "investigation_id": inv_id,
                "ais_records": total_raw,
                "candidate_vessels": len(candidates),
                "attribution_status": attribution_status,
            },
        )

        ais_summary = {
            "total_raw_records": total_raw,
            "cleaned_records": total_raw - duplicates,
            "within_spatial_filter": ship_file.in_place - duplicates if ship_file else len(spatial),
            "within_final_filter": len(filtered),
            "unique_vessels_in_window": len(trajectories),
            "search_radius_km": search_radius_km,
            "time_window_hours": time_window_hours,
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "ais_source": ais_source_tag,
            "reference_dataset": ais_reference_dataset,
            "excluded_vessels": excluded_vessels,
            "attribution_status": attribution_status,
            "attribution_gated": attribution_gated,
            "attribution_decision_reason": attribution_decision_reason,
            "evidence_provenance": policy_eval.evidence_provenance,
        }

    h, w = image.shape
    # shortcut: the map can only draw the picture upright, so a UTM scene's backdrop (not the slick outline)
    # is slightly off towards its corners; warp the picture if that ever matters.
    (nw, ne), (sw, se) = [[gt.pixel_to_latlon(row, col) for col in (0, w)] for row in (0, h)]
    scene_bounds = {
        "north": (nw[0] + ne[0]) / 2, "west": (nw[1] + sw[1]) / 2,
        "south": (sw[0] + se[0]) / 2, "east": (ne[1] + se[1]) / 2,
    } if not geolocation_is_assumed else None

    orig_png = render_grayscale_bytes(image)
    proc_png = render_grayscale_bytes(norm)
    ovl_png = render_detection_overlay_bytes(norm, det.mask)

    imagery_artifacts: dict | None = None
    pinned_shas: set[str] = set()
    inflight_lease_id: str | None = None

    def _safe_release_inflight_lease(lid: str | None) -> None:
        if not lid:
            return
        try:
            _artifacts.release_artifact_lease(lid)
        except Exception as rel_exc:
            try:
                if hasattr(_artifacts, "force_cleanup_abandoned_lease_state"):
                    _artifacts.force_cleanup_abandoned_lease_state(lid)
                else:
                    _artifacts._release_owner_liveness_lock_handle_only(lid)
            except Exception:
                pass
            try:
                _log.warning(
                    "post_investigation_lease_release_failed",
                    extra={"investigation_id": inv_id, "lease_id": lid, "error": str(rel_exc)},
                )
            except Exception:
                pass

    try:
        if settings.should_decouple_artifacts:
            try:
                import hashlib as _hl
                pre_shas = {
                    _hl.sha256(orig_png).hexdigest(),
                    _hl.sha256(proc_png).hexdigest(),
                    _hl.sha256(ovl_png).hexdigest(),
                }
                inflight_lease_id = _artifacts.acquire_artifact_lease(pre_shas, auto_renew=True)
                meta_orig = _artifacts.store_png_bytes(orig_png)
                pinned_shas.add(meta_orig["sha256"])
                meta_proc = _artifacts.store_png_bytes(proc_png)
                pinned_shas.add(meta_proc["sha256"])
                meta_ovl = _artifacts.store_png_bytes(ovl_png)
                pinned_shas.add(meta_ovl["sha256"])

                orig_ref = _artifacts.imagery_url(inv_id, "original")
                proc_ref = _artifacts.imagery_url(inv_id, "processed")
                ovl_ref = _artifacts.imagery_url(inv_id, "overlay")
                imagery_artifacts = {
                    "original": {**meta_orig, "url": orig_ref},
                    "processed": {**meta_proc, "url": proc_ref},
                    "overlay": {**meta_ovl, "url": ovl_ref},
                }
            except Exception as exc:
                held_inf = inflight_lease_id
                inflight_lease_id = None
                _safe_release_inflight_lease(held_inf)
                pinned_shas.clear()
                _log.warning(
                    "imagery_artifact_store_failed",
                    extra={"investigation_id": inv_id, "error": str(exc)},
                )
                imagery_artifacts = None

        if imagery_artifacts is None:
            import base64
            orig_ref = "data:image/png;base64," + base64.b64encode(orig_png).decode("ascii")
            proc_ref = "data:image/png;base64," + base64.b64encode(proc_png).decode("ascii")
            ovl_ref = "data:image/png;base64," + base64.b64encode(ovl_png).decode("ascii")

        canonical_verdict = normalize_verdict_label(
            (det.scene_classification or {}).get("label") if isinstance(det.scene_classification, dict) else None
        )
        eff_conf_kind = (
            "heuristic_score"
            if detector_provenance.startswith("CLASSICAL")
            else getattr(det, "confidence_kind", "probability")
        )
        satellite_payload = {
            "geometry": geometry.to_dict() if geometry else None,
            "scene_bounds": scene_bounds,
            "confidence": det.confidence,
            "confidence_kind": eff_conf_kind,
            "age_estimate": age.__dict__ if age else None,
            "detection_notes": det.notes + ml_notes,
            "original_image": orig_ref,
            "processed_image": proc_ref,
            "detection_overlay": ovl_ref,
            "method": det.method,
            "source": scene_source,
            "detector_mode": detector,
            "detector_used": _resolve_detector_used(det, detector_provenance),
            "detector_provenance": detector_provenance,
            "detector_version": det.detector_version,
            "actual_detector": getattr(det, "detector_name", "classical_dark_spot"),
            "canonical_verdict": canonical_verdict,
            "fallback_used": fallback_used,
            "fallback_reason": _sanitize_fallback_reason(fallback_reason),
            "geolocation_is_assumed": geolocation_is_assumed,
            "geolocation_source": geolocation_source,
            "geotiff_metadata": geotiff_metadata_info,
            "observed_time": observed_time.isoformat() if observed_time else None,  # UTC
            "observed_time_source": observed_time_source,
            "dataset_reference": dataset_reference,
            "model_provenance_info": ml_model_info,
            "scene_classification": det.scene_classification,
            "attribution_status": ais_summary.get("attribution_status", "NOT_RUN"),
        }
        if imagery_artifacts is not None:
            satellite_payload["imagery_artifacts"] = imagery_artifacts
        satellite_payload["attribution_gating"] = {
            "gated": ais_summary.get("attribution_gated", False),
            "status": ais_summary.get("attribution_status", "NOT_RUN"),
            "reason": ais_summary.get("attribution_decision_reason", ""),
            "oil_status": det.scene_classification.get("oil_status") if det.scene_classification else None,
            "mask_area_px": geometry.area_px if geometry else 0,
            "evidence_provenance": ais_summary.get("evidence_provenance"),
        }

        if geometry is None or unknown:
            environment_payload = None
        elif env:
            environment_payload = {
                "wind_speed_ms": env.wind_speed_ms,
                "wind_dir_deg": env.wind_dir_deg,
                "current_speed_ms": env.current_speed_ms,
                "current_dir_deg": env.current_dir_deg,
                "wave_height_m": env.wave_height_m,
                "source": env.source,
                "retrieved_at": env.retrieved_at,
                "fallback_reason": env.fallback_reason,
                "wind_provider": getattr(env, "wind_provider", None),
                "current_provider": getattr(env, "current_provider", None),
                "wave_provider": getattr(env, "wave_provider", None),
                "data_valid_time": getattr(env, "data_valid_time", None),
                "data_age_hours": getattr(env, "data_age_hours", None),
                "is_fallback": getattr(env, "is_fallback", False),
                "coverage_status": getattr(env, "coverage_status", "FULL_METOCEAN"),
                "notes": getattr(env, "notes", []),
            }
        else:
            environment_payload = {
                "wind_speed_ms": None,
                "wind_dir_deg": None,
                "current_speed_ms": None,
                "current_dir_deg": None,
                "wave_height_m": None,
                "source": "UNAVAILABLE",
                "retrieved_at": datetime.now(timezone.utc).isoformat(),
                "fallback_reason": env_error_message or "Environmental data unavailable",
                "wind_provider": "UNAVAILABLE",
                "current_provider": "UNAVAILABLE",
                "wave_provider": "UNAVAILABLE",
                "data_valid_time": None,
                "data_age_hours": None,
                "is_fallback": False,
                "coverage_status": "UNAVAILABLE",
                "notes": [
                    f"Operational real_satellite mode refused synthetic environmental data: {env_error_message}"
                ],
            }

        data_sources = {
            "satellite": dataset_reference,
            "ais": f"MarineCadastre AIS (reference schema) -> {ais_summary['ais_source']}",
            "environment": (
                "NOT_RUN" if geometry is None or unknown
                else (
                    (env.source + (f" - {env.fallback_reason}" if env.fallback_reason else ""))
                    if env else f"UNAVAILABLE - {env_error_message or 'Live metocean feed unreachable'}"
                )
            ),
            # Explicit, exhaustive map of every `detector_provenance` value this
            # orchestrator can produce (see the three/four-way assignment above:
            # "CLASSICAL_DARK_SPOT" default, "CLASSICAL_DARK_SPOT_ML_FALLBACK",
            # or whatever app/ml/detector.py's engine reports on success -
            # "ML_PROTOTYPE_SYNTHETIC_TRAINED" or "ML_REAL_ZENODO_TRAINED").
            # Deliberately no `.get(..., <ambiguous default>)` fallback: an
            # unrecognized provenance value is a bug in this module, not
            # something to silently paper over with a generic label, so it
            # raises immediately instead of shipping a mislabelled result.
            "detection_method": {
                "CLASSICAL_DARK_SPOT": (
                    "Classical SAR Detection (hybrid dark-spot thresholding + morphology + "
                    "texture-based false-positive filtering; heuristic score, not the "
                    "chance that it is right)"
                ),
                "ML_PROTOTYPE_SYNTHETIC_TRAINED": (
                    "ML prototype (PyTorch CNN + U-Net, synthetic-trained - see app/ml/README_ML_STATUS.md; "
                    "model score is not the chance that it is right; not a validated detector)"
                ),
                "ML_REAL_ZENODO_TRAINED": (
                    "ML model (PyTorch SpillUNet, trained on the real Zenodo Sentinel-1 SAR Oil Spill "
                    "Dataset - see docs/DATASET_SETUP.md and the evaluation report for held-out "
                    "test-set metrics before treating this as validated for a new deployment context)"
                ),
                "CLASSICAL_DARK_SPOT_ML_FALLBACK": (
                    "Classical SAR Detection / Fallback (ML was requested but did not produce a usable "
                    "result - see detection_notes for why)"
                ),
            }[detector_provenance],
            "drift_method": (
                (
                    "Physics-based simplified advection (wind leeway only; ocean current unavailable)"
                    if drift_dict.get("drift_status") == "DEGRADED_PARTIAL_WIND"
                    else "Physics-based simplified advection (current + wind leeway)"
                )
                if (drift_dict.get("drift_status") not in (None, "UNAVAILABLE") and drift_dict.get("probable_origin"))
                else f"NOT_RUN ({unknown} unknown)" if unknown
                else "NOT_RUN (environmental data unavailable)"
            ),
            "attribution_method": "Weighted spatio-temporal explainable scoring",
        }

        total_ms = total_timer.elapsed_ms()

        # ---- Reproducibility: the exact configuration this run used ---------------
        # A re-run of the same mode/inputs with these same values is expected to
        # reproduce the same result (the synthetic demo is fully deterministic -
        # see DEMO_OBSERVATION_TIME above and README.md's "Reproducibility"
        # section for what "same" means for the real-upload/custom-AIS modes,
        # which depend on the caller's own input file).
        config_used = {
            "mode": mode,
            "detector_requested": detector,
            "search_radius_km": search_radius_km,
            "time_window_hours": time_window_hours,
            "attribution_weights": weights or DEFAULT_WEIGHTS,
            "ml_confidence_threshold": settings.ml_confidence_threshold,
            "drift_backward_hours": list(settings.drift_backward_hours),
            "drift_forward_hours": list(settings.drift_forward_hours),
            "app_version": settings.app_version,
            "detector_version": satellite_payload["detector_version"],
            "input_file_sha256": input_file_sha256,
        }

        inv = Investigation(
            id=inv_id,
            created_at=datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            mode=mode,
            data_sources=data_sources,
            satellite=satellite_payload,
            environment=environment_payload,
            drift=drift_dict,
            ais_summary=ais_summary,
            candidates=candidates,
            progress_log=progress,
            config_used=config_used,
            processing_time_ms=total_ms,
            owner=owner,
        )
        def _rebind_investigation_id(target_inv, new_id: str) -> None:
            target_inv.id = new_id
            sat = getattr(target_inv, "satellite", None)
            if isinstance(sat, dict):
                arts = sat.get("imagery_artifacts")
                if isinstance(arts, dict):
                    for kind_name, field_name in _artifacts.IMAGERY_KINDS.items():
                        entry = arts.get(kind_name)
                        if isinstance(entry, dict):
                            fresh_url = _artifacts.imagery_url(new_id, kind_name)
                            entry["url"] = fresh_url
                            if isinstance(sat.get(field_name), str) and not sat[field_name].startswith("data:"):
                                sat[field_name] = fresh_url

        max_collision_retries = 5
        saved = False
        collision_exhausted = False
        last_res = None
        for attempt in range(max_collision_retries + 1):
            with _acquire_investigation_update_lock(inv_id):
                with _STORE._lock:
                    store_collision = OrderedDict.__contains__(_STORE, inv_id)
                if store_collision:
                    if attempt < max_collision_retries:
                        inv_id = str(uuid.uuid4())
                        _rebind_investigation_id(inv, inv_id)
                        continue
                    collision_exhausted = True
                    break

                if not get_settings().database_enabled:
                    inv.persisted = False
                    _publish_investigation_atomic(inv_id, inv, 0, require_monotonic=False)
                    saved = False
                    break

                if _jobs.get_active_execution_control() is not None:
                    _jobs.enter_commit_phase(inv_id)
                else:
                    _check_execution_deadline(eff_deadline, eff_cancel, eff_timeout_s, "before_save")

                try:
                    if hasattr(_db, "reset_last_save_result"):
                        _db.reset_last_save_result()
                except Exception:
                    pass

                committed_in_db = False
                try:
                    if hasattr(_db, "expected_save_version"):
                        with _db.expected_save_version(0, insert_only=True):
                            saved = bool(_db.save_investigation(inv))
                    else:
                        saved = bool(_db.save_investigation(inv))
                    committed_in_db, last_res = _extract_committed_meta(saved, inv_id)
                    if saved:
                        inv.persisted = True
                        new_ver = (last_res or {}).get("new_version") if isinstance(last_res, dict) else None
                        eff_ver = new_ver if (isinstance(new_ver, int) and new_ver > 0) else max(1, int(getattr(inv, "_version", 0) or 0))
                        published_inv, pub_warnings, rec_ok = _publish_persisted_with_recovery(inv_id, inv, eff_ver)
                        if pub_warnings:
                            setattr(published_inv, "cache_reconciliation_incomplete", not rec_ok)
                            setattr(published_inv, "post_commit_warnings", list(pub_warnings))
                        _jobs.record_commit_result(inv_id, pub_warnings)
                        inv = published_inv
                        break
                except Exception:
                    is_committed, esc_meta = _extract_committed_meta(saved or committed_in_db, inv_id)
                    if not is_committed:
                        raise
                    saved = True
                    inv.persisted = True
                    esc_ver = (esc_meta or {}).get("new_version") if isinstance(esc_meta, dict) else None
                    eff_ver = esc_ver if (isinstance(esc_ver, int) and esc_ver > 0) else max(1, int(getattr(inv, "_version", 0) or 0))
                    published_inv, pub_warnings, rec_ok = _publish_persisted_with_recovery(inv_id, inv, eff_ver)
                    setattr(published_inv, "cache_reconciliation_incomplete", not rec_ok)
                    if pub_warnings:
                        setattr(published_inv, "post_commit_warnings", list(pub_warnings))
                    _jobs.record_commit_result(inv_id, pub_warnings)
                    inv = published_inv
                    break
                except BaseException:
                    is_committed, esc_meta = _extract_committed_meta(saved or committed_in_db, inv_id)
                    if is_committed:
                        inv.persisted = True
                        esc_ver = (esc_meta or {}).get("new_version") if isinstance(esc_meta, dict) else None
                        eff_ver = esc_ver if (isinstance(esc_ver, int) and esc_ver > 0) else max(1, int(getattr(inv, "_version", 0) or 0))
                        try:
                            _publish_investigation_atomic(inv_id, inv, eff_ver, require_monotonic=True)
                        except Exception:
                            pass
                    raise

                if isinstance(last_res, dict) and last_res.get("status") == "CONFLICT":
                    _log.warning(
                        "investigation_id_collision_retry",
                        extra={"collided_id": inv_id, "attempt": attempt + 1},
                    )
                    if attempt < max_collision_retries:
                        inv_id = str(uuid.uuid4())
                        _rebind_investigation_id(inv, inv_id)
                        continue
                    collision_exhausted = True
                    break
                break

        if collision_exhausted:
            raise _db.PersistenceError(
                f"Investigation creation collided repeatedly for {inv_id}; retries exhausted."
            )

        if get_settings().database_enabled and not saved:
            inv.persisted = False
            _log.error("investigation_persistence_failed", extra={"investigation_id": inv_id})
            if get_settings().database_mandatory:
                raise _db.PersistenceError(f"Mandatory database persistence failed for investigation {inv_id}")
            # Optional DB persistence failed and `_STORE` did not retain `inv`:
            # restore inline base64 PNG URIs so the returned Investigation never
            # points at `/api/spill/{id}/imagery/{kind}` URLs that immediately 404.
            if imagery_artifacts is not None:
                import base64
                inv.satellite.pop("imagery_artifacts", None)
                inv.satellite["original_image"] = "data:image/png;base64," + base64.b64encode(orig_png).decode("ascii")
                inv.satellite["processed_image"] = "data:image/png;base64," + base64.b64encode(proc_png).decode("ascii")
                inv.satellite["detection_overlay"] = "data:image/png;base64," + base64.b64encode(ovl_png).decode("ascii")
                pinned_shas.clear()
    finally:
        if inflight_lease_id is not None:
            held_inf = inflight_lease_id
            inflight_lease_id = None
            _safe_release_inflight_lease(held_inf)
    if imagery_artifacts is not None:
        try:
            _artifacts.prune_artifacts(
                pinned_sha256s=pinned_shas if pinned_shas else None,
                deep_verify=False,
                coalesce=True,
            )
        except Exception as exc:  # pragma: no cover - defensive cleanup
            _log.warning("post_investigation_artifact_prune_failed", extra={"error": str(exc)})
    _log.info(
        "investigation_completed",
        extra={
            "investigation_id": inv_id,
            "detector_provenance": detector_provenance,
            "processing_time_ms": total_ms,
            "candidate_vessels": len(candidates),
        },
    )
    return inv


class _CandidateView:
    """Read-only wrapper so a candidate rehydrated from the database (a
    plain JSON dict) supports the same two access patterns the codebase
    uses for a live in-memory `RankedCandidate` - attribute access
    (`c.mmsi`, used by main.py::get_vessel) and `.to_dict()` (used
    everywhere else) - without needing a second candidate class or changing
    any existing route."""

    __slots__ = ("_d",)

    def __init__(self, d: dict):
        object.__setattr__(self, "_d", d)

    def __getattr__(self, name):
        try:
            return self._d[name]
        except KeyError:
            raise AttributeError(name)

    def to_dict(self) -> dict:
        return self._d

    def __deepcopy__(self, memo) -> "_CandidateView":
        return _CandidateView(copy.deepcopy(self._d, memo))


@dataclass
class RehydratedInvestigation:
    """An Investigation reconstructed from the database after a restart
    (see get_investigation() below). Deliberately duck-type-compatible with
    `Investigation` for every attribute/method main.py's routes actually
    use (`.satellite`, `.drift`, `.ais_summary`, `.candidates`, `.mode`,
    `.to_dict()`) so no route needs to special-case "was this investigation
    ever in the in-memory store"."""

    id: str
    created_at: str
    mode: str
    data_sources: dict
    satellite: dict
    environment: dict
    drift: dict
    ais_summary: dict
    candidates: list
    progress_log: list
    config_used: dict
    processing_time_ms: float | None
    owner: str = "anonymous"
    persisted: bool = True
    decisions: list = field(default_factory=list)
    _version: int = field(default=0, init=False, repr=False, compare=False)

    def to_dict(self) -> dict:
        raw = {
            "id": self.id, "created_at": self.created_at, "mode": self.mode,
            "data_sources": self.data_sources, "satellite": self.satellite,
            "environment": self.environment, "drift": self.drift,
            "ais_summary": self.ais_summary,
            "candidates": [c.to_dict() for c in self.candidates],
            "progress_log": self.progress_log, "config_used": self.config_used,
            "processing_time_ms": self.processing_time_ms,
            "persisted": self.persisted,
            "decisions": self.decisions,
        }
        return _finalize_investigation_dict(self, raw)


def _investigation_state_digest(inv) -> str:
    payload = {
        "candidates": [c.to_dict() for c in (getattr(inv, "candidates", None) or [])],
        "ais_summary": getattr(inv, "ais_summary", None) or {},
        "satellite_status": (getattr(inv, "satellite", None) or {}).get("attribution_status"),
        "satellite_gating": (getattr(inv, "satellite", None) or {}).get("attribution_gating"),
    }
    raw = json.dumps(_sanitize_for_json(payload), sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def clone_investigation(inv):
    """Creates a detached deep-copied candidate investigation so mutations never alter `_STORE`."""
    cls = type(inv)
    if cls in (Investigation, RehydratedInvestigation):
        cloned = cls(
            id=inv.id,
            created_at=inv.created_at,
            mode=inv.mode,
            data_sources=copy.deepcopy(inv.data_sources),
            satellite=copy.deepcopy(inv.satellite),
            environment=copy.deepcopy(inv.environment),
            drift=copy.deepcopy(inv.drift),
            ais_summary=copy.deepcopy(inv.ais_summary),
            candidates=copy.deepcopy(inv.candidates),
            progress_log=copy.deepcopy(inv.progress_log),
            config_used=copy.deepcopy(inv.config_used),
            processing_time_ms=inv.processing_time_ms,
            owner=getattr(inv, "owner", "anonymous"),
            persisted=getattr(inv, "persisted", False),
            decisions=copy.deepcopy(inv.decisions),
        )
        cloned._version = getattr(inv, "_version", 0)
        return cloned
    return copy.deepcopy(inv)


def validate_investigation_candidate(candidate) -> None:
    """Validates candidate shape and serializability before attempting persistence or publication."""
    if candidate is None or not getattr(candidate, "id", None):
        raise ValueError("Investigation candidate is missing a valid id.")
    if not isinstance(getattr(candidate, "ais_summary", None), dict):
        raise ValueError("Investigation candidate ais_summary must be a dictionary.")
    cands = getattr(candidate, "candidates", None)
    if not isinstance(cands, list):
        raise ValueError("Investigation candidate candidates must be a list.")
    for item in cands:
        if not hasattr(item, "to_dict"):
            raise ValueError("Investigation candidate entry does not support to_dict().")
    payload = candidate.to_dict()
    if not isinstance(payload, dict) or payload.get("id") != candidate.id:
        raise ValueError("Investigation candidate serialization produced an invalid payload.")
    json.dumps(payload, default=str)


def _clear_placeholder_zeros(env: dict | None) -> None:
    """Older versions stored 0.0 for currents and waves they did not have. `wave_provider` marks newer cases."""
    if not env or "wave_provider" in env:
        return
    current_provider = env.get("current_provider")
    wind_only = current_provider == "UNAVAILABLE" or env.get("coverage_status") == "PARTIAL_WIND_ONLY"
    if wind_only or (env.get("current_speed_ms") == 0 and current_provider is None):
        env.update(current_speed_ms=None, current_dir_deg=None,
                   current_provider="UNAVAILABLE" if wind_only else "NOT_RECORDED")
    if env.get("wave_height_m") == 0:
        env.update(wave_height_m=None, wave_provider="UNAVAILABLE" if wind_only else "NOT_RECORDED")


def _rehydrated_from_dict(data: dict) -> RehydratedInvestigation:
    from app.investigation.policy import apply_current_policy
    apply_current_policy(data)
    _clear_placeholder_zeros(data["environment"])
    obj = RehydratedInvestigation(
        id=data["id"],
        created_at=data["created_at"],
        mode=data["mode"],
        data_sources=data["data_sources"],
        satellite=data["satellite"],
        environment=data["environment"],
        drift=data["drift"],
        ais_summary=data["ais_summary"],
        candidates=[_CandidateView(c) for c in (data.get("candidates") or [])],
        progress_log=data.get("progress_log") or [],
        config_used=data.get("config_used") or {},
        processing_time_ms=data.get("processing_time_ms"),
        owner=data.get("_owner") or "anonymous",
        persisted=True,
        decisions=data.get("decisions") or [],
    )
    obj._version = int(data.get("_version", 0) or 0)
    return obj


def checkout_investigation_for_update(inv) -> tuple[object, dict]:
    """Captures an optimistic-concurrency snapshot (preferring authoritative DB version
    when persisted) and returns `(detached_candidate, token)`."""
    inv_id = inv.id
    with _acquire_investigation_update_lock(inv_id):
        current = _STORE.get(inv_id) or inv
        settings = get_settings()
        eff_ver = getattr(current, "_version", 0)
        if settings.database_enabled and hasattr(_db, "get_investigation_db_version"):
            try:
                db_ver = _db.get_investigation_db_version(inv_id)
            except Exception:
                db_ver = None
            if db_ver is not None:
                allow_unpersisted_resync = (
                    db_ver < eff_ver and not getattr(current, "persisted", True)
                )
                if db_ver > eff_ver or allow_unpersisted_resync:
                    fresh_data = _db.load_investigation(inv_id)
                    if fresh_data is not None:
                        fresh_obj = _rehydrated_from_dict(fresh_data)
                        current = _publish_investigation_atomic(
                            inv_id,
                            fresh_obj,
                            fresh_obj._version,
                            require_monotonic=not allow_unpersisted_resync,
                        ) or fresh_obj
                        eff_ver = getattr(current, "_version", 0)
                    else:
                        eff_ver = db_ver
                else:
                    eff_ver = max(eff_ver, db_ver)
        with _INV_UPDATE_LOCKS_GUARD:
            if eff_ver > _INV_VERSIONS.get(inv_id, 0):
                _INV_VERSIONS[inv_id] = eff_ver
            reg_ver = _INV_VERSIONS.get(inv_id, eff_ver)
        token = {
            "version": eff_ver,
            "reg_version": reg_ver,
            "digest": _investigation_state_digest(current),
        }
        return clone_investigation(current), token


def commit_investigation_update(
    inv_id: str,
    checkout_token: dict,
    candidate,
    *,
    save_fn: Callable[[object], bool] | None = None,
) -> dict:
    """Validates candidate, checks optimistic version under per-investigation lock and via
    atomic database CAS (`expected_save_version`), and atomically publishes into `_STORE`
    strictly AFTER persistence commits (or explicitly in configured memory-only mode).
    Post-COMMIT bookkeeping failures NEVER fail a committed save or prevent `_STORE` update."""
    validate_investigation_candidate(candidate)
    saver = save_fn or _db.save_investigation

    with _acquire_investigation_update_lock(inv_id):
        # Read without triggering side-effect writes into `_STORE` on a failing conflict path.
        current = _STORE.get(inv_id)
        settings = get_settings()
        db_ver: int | None = None
        if settings.database_enabled and hasattr(_db, "get_investigation_db_version"):
            try:
                db_ver = _db.get_investigation_db_version(inv_id)
            except Exception:
                db_ver = None

        if current is None and db_ver is None:
            return {
                "ok": False,
                "conflict": False,
                "not_found": True,
                "persisted": False,
                "status_code": 404,
                "persistence_status": "NOT_FOUND",
                "reason": "investigation_not_found",
            }

        cur_ver = getattr(current, "_version", 0) if current is not None else (db_ver or 0)
        with _INV_UPDATE_LOCKS_GUARD:
            reg_ver = _INV_VERSIONS.get(inv_id, cur_ver)

        if current is not None:
            cur_digest = _investigation_state_digest(current)
            if (
                cur_ver != checkout_token.get("version")
                or reg_ver != checkout_token.get("reg_version")
                or cur_digest != checkout_token.get("digest")
            ):
                return {
                    "ok": False,
                    "conflict": True,
                    "not_found": False,
                    "persisted": False,
                    "status_code": 409,
                    "persistence_status": "CONFLICT",
                    "reason": "concurrent_modification",
                    "base_version": checkout_token.get("version"),
                    "current_version": max(cur_ver, reg_ver),
                }

        if db_ver is not None and db_ver != checkout_token.get("version"):
            return {
                "ok": False,
                "conflict": True,
                "not_found": False,
                "persisted": False,
                "status_code": 409,
                "persistence_status": "CONFLICT",
                "reason": "concurrent_modification",
                "base_version": checkout_token.get("version"),
                "current_version": db_ver,
            }

        if not settings.database_enabled:
            if settings.database_mandatory:
                return {
                    "ok": False,
                    "conflict": False,
                    "not_found": False,
                    "persisted": False,
                    "status_code": 503,
                    "persistence_mode": "database_mandatory",
                    "persistence_status": "UNAVAILABLE",
                    "reason": "database_disabled_while_mandatory",
                }
            candidate.persisted = False
            new_ver = max(cur_ver, reg_ver, int(checkout_token.get("version") or 0)) + 1
            _publish_investigation_atomic(inv_id, candidate, new_ver, require_monotonic=False)
            return {
                "ok": True,
                "conflict": False,
                "not_found": False,
                "persisted": False,
                "persistence_mode": "memory_only",
                "persistence_status": "DISABLED",
                "reason": "database_disabled",
                "candidate": candidate,
            }

        candidate.persisted = True
        try:
            if hasattr(_db, "reset_last_save_result"):
                _db.reset_last_save_result()
        except Exception:
            pass

        exp_ver = checkout_token.get("version")
        saved = False
        committed_in_db = False
        save_meta: dict | None = None
        post_commit_warnings: list[str] = []
        cache_reconciliation_incomplete = False
        try:
            if hasattr(_db, "expected_save_version"):
                with _db.expected_save_version(exp_ver):
                    saved = bool(saver(candidate))
            else:  # pragma: no cover - defensive
                saved = bool(saver(candidate))
            committed_in_db, save_meta = _extract_committed_meta(saved, inv_id)
        except Exception:
            is_committed, save_meta = _extract_committed_meta(saved or committed_in_db, inv_id)
            if not is_committed:
                raise
            saved = True
            committed_in_db = True
        except BaseException:
            is_committed, esc_meta = _extract_committed_meta(saved or committed_in_db, inv_id)
            if is_committed:
                esc_new_ver = (esc_meta or {}).get("new_version") if isinstance(esc_meta, dict) else None
                eff_new_ver = (
                    esc_new_ver
                    if (isinstance(esc_new_ver, int) and esc_new_ver > 0)
                    else max(cur_ver, reg_ver, int(exp_ver or 0)) + 1
                )
                try:
                    _publish_investigation_atomic(inv_id, candidate, eff_new_ver, require_monotonic=True)
                except Exception:
                    pass
            raise

        if not saved:
            status = (save_meta or {}).get("status") or "PERSISTENCE_FAILED"
            reason = (save_meta or {}).get("reason") or "persistence_rejected_or_failed"
            if status == "CONFLICT":
                return {
                    "ok": False,
                    "conflict": True,
                    "not_found": False,
                    "persisted": False,
                    "status_code": 409,
                    "persistence_mode": "database_mandatory" if settings.database_mandatory else "database",
                    "persistence_status": "CONFLICT",
                    "reason": reason,
                    "base_version": exp_ver,
                    "current_version": (save_meta or {}).get("actual_version"),
                }
            if status == "NOT_FOUND":
                return {
                    "ok": False,
                    "conflict": False,
                    "not_found": True,
                    "persisted": False,
                    "status_code": 404,
                    "persistence_mode": "database_mandatory" if settings.database_mandatory else "database",
                    "persistence_status": "NOT_FOUND",
                    "reason": reason,
                }
            if status == "UNAVAILABLE":
                status_code = 503
            else:
                status_code = 500
            return {
                "ok": False,
                "conflict": False,
                "not_found": False,
                "persisted": False,
                "status_code": status_code,
                "persistence_mode": "database_mandatory" if settings.database_mandatory else "database",
                "persistence_status": status,
                "reason": reason,
                "error": (save_meta or {}).get("error"),
            }

        # Committed in DB: update version & publish candidate into `_STORE` safely.
        meta_new_ver = (save_meta or {}).get("new_version") if isinstance(save_meta, dict) else None
        if isinstance(meta_new_ver, int) and meta_new_ver > 0:
            new_ver = meta_new_ver
        else:
            new_ver = max(cur_ver, reg_ver, int(exp_ver or 0)) + 1
        published, pub_warnings, rec_ok = _publish_persisted_with_recovery(inv_id, candidate, new_ver)
        if pub_warnings:
            post_commit_warnings.extend(pub_warnings)
            cache_reconciliation_incomplete = not rec_ok
        cleanup_warnings = list((save_meta or {}).get("cleanup_warnings") or [])
        cleanup_warnings.extend(post_commit_warnings)
        cleanup_incomplete = bool((save_meta or {}).get("cleanup_incomplete")) or bool(post_commit_warnings)
        return {
            "ok": True,
            "conflict": False,
            "not_found": False,
            "persisted": True,
            "persistence_mode": "database_mandatory" if settings.database_mandatory else "database",
            "persistence_status": "PERSISTED",
            "reason": None,
            "save_meta": save_meta,
            "cleanup_incomplete": cleanup_incomplete,
            "cleanup_warnings": cleanup_warnings,
            "cache_reconciliation_incomplete": cache_reconciliation_incomplete,
            "candidate": published,
        }


def get_investigation(inv_id: str):
    """Looks up an investigation by id. Checks the fast in-memory store
    first, refreshes transparently from database when another process has
    committed a newer persisted version, and falls back to database
    rehydration across restarts."""
    inv = _STORE.get(inv_id)
    if inv is not None:
        settings = get_settings()
        if settings.database_enabled and hasattr(_db, "get_investigation_db_version"):
            try:
                db_ver = _db.get_investigation_db_version(inv_id)
            except Exception:
                db_ver = None
            if db_ver is not None and db_ver > int(getattr(inv, "_version", 0) or 0):
                data = _db.load_investigation(inv_id)
                if data is not None:
                    refreshed = _rehydrated_from_dict(data)
                    published = _publish_investigation_atomic(
                        inv_id, refreshed, refreshed._version, require_monotonic=True
                    )
                    if published is not None:
                        return published
                    return _STORE.get(inv_id) or refreshed
        return inv
    data = _db.load_investigation(inv_id)
    if data is None:
        return None
    rehydrated = _rehydrated_from_dict(data)
    published = _publish_investigation_atomic(
        inv_id, rehydrated, rehydrated._version, require_monotonic=True
    )
    return published if published is not None else rehydrated
