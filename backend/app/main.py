"""
Marine Pollution Intelligence & Vessel Attribution Platform - API entrypoint.

Run with:  uvicorn app.main:app --reload --port 8000
"""
from __future__ import annotations

import asyncio
import math
import os
import tempfile
import threading as _threading
import time
import uuid
import hashlib
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from functools import lru_cache

import json
from datetime import datetime, timezone
from typing import Any, Literal, Optional
from fastapi import FastAPI, UploadFile, File, Header, HTTPException, Query, Request, Depends
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field, StrictStr, field_validator
from starlette.background import BackgroundTask

from app.investigation.orchestrator import (
    run_investigation,
    get_investigation,
    checkout_investigation_for_update,
    commit_investigation_update,
)
from app.reports.generator import csv_safe, generate_markdown_report, generate_pdf_report, generate_csv_report
from app.satellite.image_time import parse_image_time, time_from_name
from app.scoring.attribution import DEFAULT_WEIGHTS, SEARCH_RADIUS_KM_DEFAULT, TIME_WINDOW_HOURS_DEFAULT, rank_candidates
from app.ais.adapters import check_ship_file
from app.config import get_settings, INSECURE_DEFAULT_AUTH_SECRET_KEY
from app.logging_config import configure_logging, get_logger
from app.auth import get_current_user, check_ownership
from app.persistence import db as _persistence_db
from app.request_limits import RequestSizeLimitMiddleware
from app.persistence import jobs as jobs_module
from app.login_throttle import (
    get_login_throttle,
    is_https_request,
    reserve_login_attempt,
    resolve_client_ip,
)
import app.auth as auth_module

settings = get_settings()
configure_logging(settings.log_level)
_log = get_logger("api")


@asynccontextmanager
async def _lifespan(app: FastAPI):
    # get_settings() called fresh here (not the module-level `settings`
    # bound once at import time above) so that TestClient(app)-driven
    # tests, which monkeypatch env vars and call get_settings.cache_clear()
    # per-case (see conftest.py's autouse fixture), actually see the
    # config they set up - a real deployment process only imports this
    # module once anyway, so this makes no behavioral difference there,
    # but the module-level `settings` reference would silently make these
    # two checks untestable (this was caught by the tests added alongside
    # the insecure-secret check below, which failed against the
    # module-level reference and only passed once switched to this).
    live_settings = get_settings()

    # Startup: fail LOUDLY (in the deploy platform's own logs) on a broken
    # database configuration, without crashing the app - a cloud
    # deployment that never got past `init_db()` failing here would be
    # indistinguishable from a hung/broken deploy, but this codebase's own
    # design (see app/persistence/db.py's docstring, and the /ready
    # endpoint's ML-availability precedent below) is that persistence
    # failures should degrade gracefully, not take the whole app down -
    # DATABASE_ENABLED=false or an in-memory-only fallback keeps the demo
    # itself fully functional even with zero working database. This is
    # what "ensure startup failures are detectable" means for THIS app's
    # stated priorities: visible immediately, never fatal.
    if live_settings.database_enabled:
        try:
            # The only place a missing mandatory SQLite database may be created,
            # and only when DATABASE_CREATE_IF_MISSING=true (first-time install).
            if live_settings.app_env == "production":
                if live_settings.database_create_if_missing or live_settings.database_create_target_path:
                    _log.warning(
                        "database_create_if_missing_ignored_in_production",
                        extra={"path": live_settings.database_path},
                    )
                _persistence_db.init_db(allow_create=False)
            elif live_settings.database_create_if_missing:
                _persistence_db.init_db(allow_create=True)
            else:
                _persistence_db.init_db()
            _log.info("database_ready", extra={"backend": "postgresql" if live_settings.database_url else "sqlite"})
            recovery_summary = jobs_module.recover_interrupted_jobs()
            if recovery_summary["recovered_retried"] or recovery_summary["marked_interrupted"]:
                _log.info("jobs_startup_recovery", extra=recovery_summary)
        except _persistence_db.PersistenceError as e:
            _log.error(
                "database_unavailable_at_startup",
                extra={"error": str(e), "backend": "postgresql" if live_settings.database_url else "sqlite"},
            )
            if live_settings.database_mandatory:
                raise RuntimeError(f"DATABASE_MANDATORY is true but database initialization failed: {e}") from e

    # Same "warn loudly, never crash the demo" philosophy as the database
    # check above - a reviewer clicking through a local demo with
    # AUTH_ENABLED left at its default (false) should never see this; a
    # real deployer who flips AUTH_ENABLED=true without also setting a
    # real AUTH_SECRET_KEY needs to know immediately, in a place they will
    # actually look (deploy logs), not discover it only if someone
    # forges a token against the known placeholder value later.
    if live_settings.auth_enabled and (
        not live_settings.auth_secret_key
        or not live_settings.auth_secret_key.strip()
        or live_settings.auth_secret_key == INSECURE_DEFAULT_AUTH_SECRET_KEY
        or len(live_settings.auth_secret_key.strip()) < 16
    ):
        _log.error(
            "insecure_auth_secret_key_in_use",
            extra={
                # NOT named "message": that key is reserved by Python's
                # stdlib `logging.LogRecord` (it collides with the
                # record's own computed message and raises a KeyError at
                # emit time - caught by this check's own regression test).
                "detail": (
                    "AUTH_ENABLED=true but AUTH_SECRET_KEY is missing, too short, or still the "
                    "publicly-known development placeholder - anyone can forge a valid auth token. "
                    "Set a real secret (see docs/DEPLOYMENT.md section 6) before exposing this "
                    "deployment publicly."
                )
            },
        )
        if live_settings.app_env == "production":
            raise RuntimeError(
                "AUTH_SECRET_KEY must be configured with a strong non-default secret (>=16 chars) "
                "when APP_ENV=production and AUTH_ENABLED=true."
            )

    yield


app = FastAPI(
    title="Marine Pollution Intelligence & Vessel Attribution Platform",
    description="Marine Pollution Intelligence: Sentinel-1 SAR oil-spill detection + drift hindcasting + AIS-based vessel attribution.",
    version=settings.app_version,
    lifespan=_lifespan,
)

app.add_middleware(RequestSizeLimitMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.cors_allowed_origins),
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["ETag", "X-Request-ID"],
)


# =============================================================================
# Observability: request logging + structured error handling
# =============================================================================
# Every request gets a short correlation id (returned as the X-Request-ID
# response header and included in every log line for that request) so a
# specific failure can be traced through the structured logs without
# exposing any of that machinery - tracebacks, stack frames, internal file
# paths - to the frontend. See app/logging_config.py for the JSON log
# format actually emitted.

import re as _re

_HOST_PATH_RE = _re.compile(
    r"""(?:[A-Za-z]:\\[^\s'"\]\)]+|/(?:var|home|Users|app|opt|etc|tmp|mnt|srv|root|usr)/[^\s'"\]\)]*)"""
)


def _sanitize_client_text(text: str | None) -> str | None:
    if not isinstance(text, str):
        return text
    return _HOST_PATH_RE.sub("[redacted-path]", text)


def _sanitize_error_list(items) -> list[str]:
    if not isinstance(items, list):
        return []
    return [_sanitize_client_text(str(x)) or "" for x in items]


def _is_origin_allowed(origin: str, live_settings) -> bool:
    if not origin:
        return False
    low = origin.strip().lower()
    if live_settings.app_env == "production" and (
        "://localhost" in low or "://127.0.0.1" in low or "://[::1]" in low
    ):
        return False
    allowed = tuple(live_settings.cors_allowed_origins)
    return "*" in allowed or origin in allowed


def _apply_security_headers(response: Response, live_settings, request: Request) -> None:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy",
        "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    )
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    )
    if is_https_request(request, live_settings):
        response.headers.setdefault(
            "Strict-Transport-Security",
            "max-age=31536000; includeSubDomains",
        )


@app.middleware("http")
async def request_logging_middleware(request: Request, call_next):
    request_id = uuid.uuid4().hex[:12]
    start = time.perf_counter()
    request.state.request_id = request_id
    live_settings = get_settings()
    origin = request.headers.get("origin")
    try:
        response = await call_next(request)
    except Exception:
        # Belt-and-braces: the generic exception handler below normally
        # catches this, but some ASGI-level failures bypass FastAPI's own
        # exception handler dispatch, so this is a second safety net that
        # guarantees the client never sees a bare stack trace.
        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        _log.exception(
            "unhandled_exception_in_middleware",
            extra={"request_id": request_id, "path": str(request.url.path), "duration_ms": duration_ms},
        )
        err_resp = JSONResponse(
            status_code=500,
            content={"detail": "Internal server error", "request_id": request_id},
            headers={"X-Request-ID": request_id},
        )
        _apply_security_headers(err_resp, live_settings, request)
        return err_resp
    if origin:
        if _is_origin_allowed(origin, live_settings):
            if "access-control-allow-origin" not in response.headers:
                response.headers["Access-Control-Allow-Origin"] = origin
                existing_vary = response.headers.get("Vary", "")
                if "origin" not in existing_vary.lower():
                    response.headers["Vary"] = f"{existing_vary}, Origin".strip(", ")
            if request.method == "OPTIONS" and response.status_code >= 400:
                response = Response(
                    status_code=200,
                    headers={
                        "Access-Control-Allow-Origin": origin,
                        "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
                        "Access-Control-Allow-Headers": request.headers.get(
                            "access-control-request-headers", "Authorization, Content-Type"
                        ),
                        "Access-Control-Expose-Headers": "ETag, X-Request-ID",
                        "Vary": "Origin",
                    },
                )
        else:
            for h_name in (
                "access-control-allow-origin",
                "access-control-allow-credentials",
                "access-control-allow-methods",
                "access-control-allow-headers",
                "access-control-expose-headers",
            ):
                if h_name in response.headers:
                    del response.headers[h_name]
    _apply_security_headers(response, live_settings, request)
    duration_ms = round((time.perf_counter() - start) * 1000, 2)
    response.headers["X-Request-ID"] = request_id
    _log.info(
        "request_completed",
        extra={
            "request_id": request_id,
            "method": request.method,
            "path": str(request.url.path),
            "status_code": response.status_code,
            "duration_ms": duration_ms,
        },
    )
    return response


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """Malformed/missing query params, bad JSON bodies, etc. Returns a
    structured, actionable error instead of FastAPI's raw error list, and
    never a Python traceback."""
    request_id = getattr(request.state, "request_id", None)
    errors = [
        {"field": ".".join(str(p) for p in e.get("loc", []) if p != "body"), "message": e.get("msg")}
        for e in exc.errors()
    ]
    summary = "; ".join(f"{e['field']}: {e['message']}" for e in errors) or "Invalid request."
    _log.warning("request_validation_error", extra={"request_id": request_id, "errors": errors})
    return JSONResponse(
        status_code=422,
        content={"detail": summary, "errors": errors, "request_id": request_id},
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    """Wraps every `raise HTTPException(...)` used throughout this module
    (ownership checks, not-found, bad-upload, invalid-filter-range, etc.)
    in the same {detail, code, request_id} shape as the validation-error
    and generic-exception handlers below, instead of FastAPI's bare
    {"detail": ...} default. `code` is derived from the HTTP status (e.g.
    "HTTP_404") - a stable, machine-checkable value per status rather
    than a bespoke code per call site, but still consistent and never a
    raw Python exception class name or traceback fragment.
    """
    request_id = getattr(request.state, "request_id", None)
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail, "code": f"HTTP_{exc.status_code}", "request_id": request_id},
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Last-resort safety net: any exception that is neither a
    RequestValidationError nor an HTTPException raised deliberately by a
    route handler (i.e. something genuinely unexpected) is caught here,
    logged with its full traceback server-side, and turned into a
    generic, non-leaking 500 response - the frontend never sees a Python
    traceback, file path, or internal exception message."""
    request_id = getattr(request.state, "request_id", None)
    _log.exception(
        "unhandled_exception",
        extra={"request_id": request_id, "path": str(request.url.path)},
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error", "request_id": request_id},
    )


# =============================================================================
# Health / readiness
# =============================================================================
# Deliberately two different endpoints with two different meanings
# (standard Kubernetes-style liveness/readiness split):
#   /health  - is the process up and able to answer at all? Never checks ML.
#   /ready   - is the process ready to serve a full investigation? Reports
#              ML availability as a SEPARATE field, never conflated with
#              overall readiness - this app is fully "ready" (able to serve
#              the demo/classical pipeline) even when PyTorch/ML is
#              unavailable, by design (see app/ml/README_ML_STATUS.md).
# /api/health is kept as well, unchanged, for backward compatibility with
# the existing frontend (frontend/src/api.js calls GET /api/health).

@app.get("/health")
def health():
    s = get_settings()
    return {"status": "ok", "version": s.app_version, "env": s.app_env}


@app.head("/health", include_in_schema=False)
def health_head():
    return Response(status_code=200)


@app.get("/api/health")
def health_api_prefixed():
    return {"status": "ok"}


@app.head("/api/health", include_in_schema=False)
def health_api_prefixed_head():
    return Response(status_code=200)


def _public_artifact_warning(summary: dict) -> str | None:
    """Returns a static generic public warning label; never exposes lease IDs, PIDs, or paths."""
    reason = summary.get("reason")
    if summary.get("status") == "EPHEMERAL_INLINE_FALLBACK":
        return "DATABASE_URL is configured without durable ARTIFACTS_DIR; keeping SAR images inline in DB JSON."
    if summary.get("status") == "UNAVAILABLE":
        return "Artifact health check failed."
    if summary.get("owner_lock_probe_errors", 0) > 0:
        return "owner_lock_probe_failed"
    if summary.get("long_lived_owner_pins", 0) > 0:
        return "long_lived_owner_lease_active"
    if isinstance(reason, str) and reason and all(ch.isalnum() or ch == "_" for ch in reason) and reason.islower():
        return reason
    if summary.get("warning") == "DATABASE_URL is configured without durable ARTIFACTS_DIR; keeping SAR images inline in DB JSON.":
        return summary.get("warning")
    if isinstance(summary.get("warning"), str) and summary["warning"] in (
        "owner_lock_probe_failed",
        "long_lived_owner_lease_active",
        "Artifact health check failed.",
    ):
        return summary["warning"]
    return None


def _sanitize_public_artifact_summary(art_summary: dict, *, auth_enabled: bool) -> dict:
    """Strips lease IDs, worker PIDs, filesystem paths, and raw internal warnings from public `/ready`."""
    safe_warning = _public_artifact_warning(art_summary)
    return {
        "status": art_summary.get("status"),
        "durable": art_summary.get("durable"),
        "decoupling_active": art_summary.get("decoupling_active"),
        "retention_blocked": art_summary.get("retention_blocked", False),
        "integrity_mode": art_summary.get("integrity_mode"),
        "over_capacity": art_summary.get("over_capacity", False),
        "long_lived_owner_pins": art_summary.get("long_lived_owner_pins", 0),
        "owner_lock_probe_errors": art_summary.get("owner_lock_probe_errors", 0),
        "warning": safe_warning,
    }


@lru_cache(maxsize=1)  # the scene never changes, and anyone can call /ready
def _check_synthetic_pipeline() -> None:
    from app.satellite.synthetic import generate_synthetic_sar_scene
    generate_synthetic_sar_scene()


@app.get("/ready")
def ready(response: Response):
    """503 when a dependency this deployment cannot work without is down. For traffic decisions and
    alerts, not for restarts: a restart does not bring a database back, so use /health for that."""
    checks = {}
    overall_ok = True

    try:
        _check_synthetic_pipeline()
        checks["synthetic_pipeline"] = "ok"
    except Exception:  # pragma: no cover - defensive
        _log.exception("synthetic_pipeline_check_failed")
        checks["synthetic_pipeline"] = "error"
        overall_ok = False

    try:
        # Informational only (never a readiness blocker). Reports whether an
        # ML runtime actually loaded - which in production is ONNX Runtime
        # CPU, not PyTorch - rather than whether torch happens to be
        # installed, which says nothing about serving capability.
        from app.ml.detector import get_ml_engine
        engine = get_ml_engine()
        ml_available = bool(engine.available)
        checks["ml_runtime"] = engine.runtime
    except Exception:  # pragma: no cover - defensive
        ml_available = False
        checks["ml_runtime"] = None
    checks["ml_available"] = ml_available

    # Informational, like ml_available above - NOT a readiness blocker.
    # A cloud platform that treats /ready's overall status as "restart the
    # container if not ready" would crash-loop a perfectly demo-capable
    # app over a transient database blip; the in-memory investigation
    # store (app/investigation/orchestrator.py) keeps serving requests
    # regardless, just without restart-survival, exactly like the
    # DATABASE_ENABLED=false / no-torch cases this app already treats as
    # "degraded but ready", not "not ready".
    settings_now = get_settings()
    if settings_now.database_enabled:
        try:
            _persistence_db.init_db()
            checks["database"] = "ok"
        except _persistence_db.PersistenceError as e:
            # The message can name the database host and user; the log has it, the public answer does not.
            _log.error("readiness_database_check_failed", extra={"category": e.category, "error": str(e)})
            checks["database"] = f"error: {e.category}"
            if settings_now.database_mandatory:
                overall_ok = False
    else:
        checks["database"] = "disabled"
        if settings_now.database_mandatory:
            overall_ok = False

    if checks["database"] == "ok":
        from app.persistence import artifacts as _artifacts
        art_summary = _artifacts.get_artifact_health_summary()
        checks["artifacts"] = _sanitize_public_artifact_summary(
            art_summary, auth_enabled=bool(settings_now.auth_enabled)
        )
    elif checks["database"] == "disabled":
        checks["artifacts"] = {"status": "IN_MEMORY_MODE", "durable": False, "retention_blocked": False}
    else:
        checks["artifacts"] = {"status": "SKIPPED_DB_UNHEALTHY", "durable": False, "retention_blocked": False}

    if not overall_ok:
        response.status_code = 503
    return {
        "status": "ready" if overall_ok else "not_ready",
        # ML availability is informational, not a readiness blocker - the
        # classical pipeline is fully operational either way.
        "ml_available": ml_available,
        "checks": checks,
    }


@app.get("/api/config")
def get_public_config():
    """Non-secret, operationally-relevant configuration the frontend or an
    operator may want to introspect. Contains no credentials - this
    codebase has none (see app/config.py)."""
    s = get_settings()
    return {
        "app_version": s.app_version,
        "app_env": s.app_env,
        "max_upload_size_mb": s.max_upload_size_mb,
        "processing_timeout_seconds": s.processing_timeout_seconds,
        "ml_confidence_threshold": s.ml_confidence_threshold,
        "ais_search_radius_km_default": s.ais_search_radius_km_default,
        "ais_time_window_hours_default": s.ais_time_window_hours_default,
        "drift_backward_hours": list(s.drift_backward_hours),
        "drift_forward_hours": list(s.drift_forward_hours),
        "map_tile_provider": s.map_tile_provider,
        "auth_enabled": s.auth_enabled,
        "ml_multiscale_segmentation": s.ml_multiscale_segmentation,
        "ml_multiscale_fusion_strategy": s.ml_multiscale_fusion_strategy,
    }


_NO_OIL_STATUSES = ("ABSTAINED_NO_OIL", "ABSTAINED_EMPTY_MASK")


def _incident_buckets(groups: list) -> dict:
    """Maps (status, mode, detector, count) groups onto the command-center
    incident cards. Shared by the database and in-memory paths so both bucket
    identically, and "confirmed" means the same as on the route map: demo
    slicks count only towards the total."""
    out = {"confirmed_oil": 0, "lookalike_count": 0, "no_oil_count": 0, "review_required": 0}
    for status, mode, provenance, n in groups:
        hazard, _ = classify_navigation_hazard(
            {"mode": mode, "satellite": {"attribution_status": status, "detector_provenance": provenance}})
        if hazard == HAZARD_CONFIRMED_OIL:
            out["confirmed_oil"] += n
        elif hazard == HAZARD_PRECAUTIONARY:
            out["review_required"] += n
        elif status == "ABSTAINED_LOOKALIKE":
            out["lookalike_count"] += n
        elif status in _NO_OIL_STATUSES:
            out["no_oil_count"] += n
    return out


def _summarize_in_memory_investigations(store: dict, owner: str | None, recent_limit: int = 10) -> dict:
    """Same shape as persistence.db.summarize_investigations, built from the
    in-memory store - used only when the database is disabled/unreachable."""
    invs = [
        inv for inv in list(store.values())
        if owner is None or getattr(inv, "owner", "anonymous") == owner
    ]
    by_status: dict = {}
    groups: list = []
    for inv in invs:
        sat = getattr(inv, "satellite", {}) or {}
        status = _persistence_db.resolve_attribution_status({"satellite": sat}) or "NOT_RUN"
        by_status[status] = by_status.get(status, 0) + 1
        groups.append((status, inv.mode, sat.get("detector_provenance"), 1))
    recent = []
    for inv in reversed(invs[-recent_limit:]):
        sat = getattr(inv, "satellite", {}) or {}
        geo = sat.get("geometry") or {}
        recent.append({
            "id": inv.id,
            "created_at": inv.created_at,
            "mode": inv.mode,
            "detector_provenance": sat.get("detector_provenance") or "CLASSICAL_DARK_SPOT",
            "area_km2": geo.get("area_km2", 0),
            "attribution_status": _persistence_db.resolve_attribution_status({"satellite": sat}) or "NOT_RUN",
            "candidate_count": len(getattr(inv, "candidates", []) or []),
            "slick_quartile": geo.get("slick_quartile"),
            "latest_decision": next(iter(inv.decisions), None),
        })
    return {"total": len(invs), "by_status": by_status, "groups": groups, "recent": recent}


@app.get("/api/command-center")
def command_center(current_user: str = Depends(get_current_user)):
    """Intelligence Command Center summary:
    Aggregates incident counts (confirmed, lookalike, no-oil, review required),
    job queue status, ML engine readiness and honest audit metrics, data source
    operational health, and recent acquisitions for the Bento Grid UI."""
    from app.investigation.orchestrator import _STORE
    from app.ml.detector import get_ml_engine

    live_settings = get_settings()
    owner_filter = current_user if live_settings.auth_enabled else None
    db_backend_name = (
        "PostgreSQL"
        if (live_settings.database_enabled and _persistence_db._using_postgres())
        else ("SQLite Local" if live_settings.database_enabled else "In-Memory")
    )

    if not live_settings.database_enabled:
        if live_settings.database_mandatory:
            raise HTTPException(
                503,
                "Mandatory database persistence is enabled, but database storage is disabled.",
            )
        summary = _summarize_in_memory_investigations(_STORE, owner_filter, recent_limit=10)
        persistence_health = {
            "backend": "In-Memory",
            "status": "DISABLED",
            "summary_source": "in_memory",
            "durable": False,
            "complete": False,
            "is_fallback": False,
        }
    else:
        try:
            summary = _persistence_db.summarize_investigations(
                owner=owner_filter,
                recent_limit=10,
                raise_on_error=True,
            )
            if summary is None:
                raise _persistence_db.PersistenceError(
                    "Database is temporarily unavailable.",
                    category="database_unavailable",
                )
            if summary.get("read_only"):
                persistence_health = {
                    "backend": db_backend_name,
                    "status": "DEGRADED_READ_ONLY",
                    "summary_source": "database_readonly",
                    "durable": False,
                    "complete": True,
                    "is_fallback": False,
                    "failure_category": "database_readonly",
                    "fallback_reason": "Database file is read-only; reads succeeded but new writes cannot persist.",
                }
            else:
                persistence_health = {
                    "backend": db_backend_name,
                    "status": "OPERATIONAL",
                    "summary_source": "database",
                    "durable": True,
                    "complete": True,
                    "is_fallback": False,
                }
        except _persistence_db.PersistenceError as exc:
            category = getattr(exc, "category", "database_unavailable")
            if live_settings.database_mandatory:
                if category == "malformed_legacy_json":
                    raise HTTPException(
                        500,
                        "Mandatory database read failed due to malformed stored record data.",
                    )
                if category == "database_query_failed":
                    raise HTTPException(
                        503,
                        "Mandatory database summary query failed.",
                    )
                if category == "database_missing":
                    raise HTTPException(
                        503,
                        "Mandatory database persistence is unavailable: the expected database file is missing or empty.",
                    )
                if category == "invalid_database_path":
                    raise HTTPException(
                        503,
                        "Mandatory database persistence is unavailable: the configured database path is invalid.",
                    )
                if category == "database_corrupt":
                    raise HTTPException(
                        503,
                        "Mandatory database persistence is unavailable: the database file is corrupt or unreadable.",
                    )
                if category == "database_unrelated":
                    raise HTTPException(
                        503,
                        "Mandatory database persistence is unavailable: the configured database does not belong to this application.",
                    )
                if category == "database_schema_incomplete":
                    raise HTTPException(
                        503,
                        "Mandatory database persistence is unavailable: the database has an empty or incomplete application schema.",
                    )
                if category == "database_readonly":
                    raise HTTPException(
                        503,
                        "Mandatory database persistence is unavailable: the database file is read-only and cannot persist updates.",
                    )
                raise HTTPException(
                    503,
                    "Mandatory database persistence is currently unavailable.",
                )

            summary = _summarize_in_memory_investigations(_STORE, owner_filter, recent_limit=10)
            degraded_map = {
                "database_unavailable": (
                    "UNAVAILABLE_IN_MEMORY_FALLBACK",
                    "Database unavailable; showing incomplete in-memory session counts only (not durable).",
                ),
                "database_query_failed": (
                    "DEGRADED_QUERY_FAILED",
                    "Database summary query failed; showing incomplete in-memory session counts only (not durable).",
                ),
                "malformed_legacy_json": (
                    "DEGRADED_MALFORMED_RECORD",
                    "Stored legacy record JSON is malformed; showing incomplete in-memory session counts only (not durable).",
                ),
                # Integrity failures reuse the existing unavailable status;
                # failure_category carries the specific cause.
                "invalid_database_path": (
                    "UNAVAILABLE_IN_MEMORY_FALLBACK",
                    "Configured database path is invalid; showing incomplete in-memory session counts only (not durable).",
                ),
                "database_corrupt": (
                    "UNAVAILABLE_IN_MEMORY_FALLBACK",
                    "Database file is corrupt or unreadable; showing incomplete in-memory session counts only (not durable).",
                ),
                "database_missing": (
                    "UNAVAILABLE_IN_MEMORY_FALLBACK",
                    "Expected database file is missing; showing incomplete in-memory session counts only (not durable).",
                ),
                "database_unrelated": (
                    "UNAVAILABLE_IN_MEMORY_FALLBACK",
                    "Configured database does not belong to this application; showing incomplete in-memory session counts only (not durable).",
                ),
                "database_schema_incomplete": (
                    "UNAVAILABLE_IN_MEMORY_FALLBACK",
                    "Database schema is empty or incomplete; showing incomplete in-memory session counts only (not durable).",
                ),
                "database_readonly": (
                    "DEGRADED_READ_ONLY",
                    "Database file is read-only and could not be updated; showing incomplete in-memory session counts only (not durable).",
                ),
            }
            degraded_status, fallback_notice = degraded_map.get(
                category,
                (
                    "UNAVAILABLE_IN_MEMORY_FALLBACK",
                    "Database unavailable; showing incomplete in-memory session counts only (not durable).",
                ),
            )
            persistence_health = {
                "backend": db_backend_name,
                "status": degraded_status,
                "summary_source": "in_memory_fallback",
                "durable": False,
                "complete": False,
                "is_fallback": True,
                "failure_category": category,
                "fallback_reason": fallback_notice,
            }

    buckets = _incident_buckets(summary["groups"])
    total_count = summary["total"]
    confirmed_oil = buckets["confirmed_oil"]
    lookalike_count = buckets["lookalike_count"]
    no_oil_count = buckets["no_oil_count"]
    review_required = buckets["review_required"]
    recent_items = summary["recent"]

    jobs_summary = {
        "active": 0,
        "completed": 0,
        "failed": 0,
        "recent": [],
        "source": "in_memory_process",
        "durable": False,
    }
    with jobs_module._JOBS_LOCK:
        user_jobs = [
            j for j in list(jobs_module._JOBS.values())
            if owner_filter is None or getattr(j, "owner", "anonymous") == owner_filter
        ]
        for j in user_jobs[-10:]:
            if j.status in ("queued", "running"):
                jobs_summary["active"] += 1
            elif j.status == "completed":
                jobs_summary["completed"] += 1
            elif j.status in ("failed", "cancelled"):
                jobs_summary["failed"] += 1
            jobs_summary["recent"].append(j.to_dict())

    engine = get_ml_engine()
    metrics = engine.get_evaluation_metrics()
    honest_metrics = {
        "pixel_pooled": metrics.get("pixel_pooled"),
        "oil_scene_macro": metrics.get("oil_scene_macro"),
        "classifier_metrics": metrics.get("classifier_metrics"),
        "full_pipeline": metrics.get("full_pipeline"),
        "slick_size_quartiles": metrics.get("slick_size_quartiles"),
    }
    if not honest_metrics.get("pixel_pooled"):
        import json as _json
        rep_path = os.path.join(engine.checkpoint_dir, "evaluation_report.json")
        if os.path.exists(rep_path):
            try:
                with open(rep_path, encoding="utf-8") as f:
                    rep = _json.load(f)
                honest_metrics = {
                    "pixel_pooled": rep.get("pixel_pooled"),
                    "oil_scene_macro": rep.get("oil_scene_macro"),
                    "classifier_metrics": honest_metrics.get("classifier_metrics") or rep.get("classifier_metrics"),
                    "full_pipeline": honest_metrics["full_pipeline"],
                    "slick_size_quartiles": rep.get("slick_size_quartiles"),
                    "benchmark_source": "zenodo_part3_test_split",
                }
            except Exception:
                pass

    ml_readiness = {
        "available": engine.available,
        "runtime": engine.runtime,
        "classifier_loaded": engine.classifier_loaded,
        "segmenter_loaded": engine.segmenter_loaded,
        "provenance": engine.provenance,
        "honest_metrics": honest_metrics,
    }

    data_sources = {  # this route contacts none of the first three, so it cannot say that they work
        "satellite": {
            "provider": "Sentinel-1 SAR C-Band (ESA Copernicus), uploaded by the user",
            "status": "NOT_CHECKED",
            "mode": "Dual-Pol VV+VH / Single-Pol VV",
            "latency": None,
        },
        "ais": {
            "provider": "MarineCadastre AIS (NOAA / USCG) format, uploaded by the user",
            "status": "NOT_CHECKED",
            "refresh_rate": None,
        },
        "drift": {
            "provider": "Copernicus Marine + ECMWF / NOAA GFS",
            "status": "NOT_CHECKED",
            "method": "Physics-based advection (current + wind leeway)",
        },
        "persistence": persistence_health,
        "artifacts": (
            _sanitize_public_artifact_summary(
                __import__("app.persistence.artifacts", fromlist=["get_artifact_health_summary"]).get_artifact_health_summary(),
                auth_enabled=bool(live_settings.auth_enabled),
            )
            if persistence_health.get("status") == "OPERATIONAL"
            else {
                "status": "SKIPPED_DB_DEGRADED" if live_settings.database_enabled else "IN_MEMORY_MODE",
                "durable": False,
                "decoupling_active": live_settings.should_decouple_artifacts,
            }
        ),
    }

    return {
        "incidents": {
            "total_investigations": total_count,
            "confirmed_oil": confirmed_oil,
            "lookalike_count": lookalike_count,
            "no_oil_count": no_oil_count,
            "review_required": review_required,
        },
        "status_breakdown": dict(summary["by_status"]),
        "jobs": jobs_summary,
        "model_readiness": ml_readiness,
        "data_sources": data_sources,
        "recent_acquisitions": recent_items,
        "review_queue": [item for item in recent_items if item["attribution_status"] in ("REVIEW_REQUIRED_UNCERTAIN", "ABSTAINED_BELOW_MIN_AREA", "ABSTAINED_LOOKALIKE")],
    }


@app.get("/api/investigations")
def get_investigations_list(limit: int = Query(20, ge=1, le=100), current_user: str = Depends(get_current_user)):
    """List recent investigations."""
    from app.investigation.orchestrator import _STORE
    owner_filter = current_user if get_settings().auth_enabled else None
    if _persistence_db.get_settings().database_enabled:
        return _persistence_db.list_investigations(owner=owner_filter, limit=limit)
    items = []
    for inv in list(_STORE.values()):
        if get_settings().auth_enabled and getattr(inv, "owner", "anonymous") != current_user:
            continue
        sat = getattr(inv, "satellite", {}) or {}
        items.append({
            "id": inv.id,
            "created_at": inv.created_at,
            "mode": inv.mode,
            "owner": getattr(inv, "owner", "anonymous"),
            "detector_provenance": sat.get("detector_provenance"),
            "candidate_count": len(getattr(inv, "candidates", []) or []),
        })
    items = items[-limit:]
    items.reverse()
    return items


# =============================================================================
# Section 7: lightweight authentication
# =============================================================================
# Disabled by default (AUTH_ENABLED=false) - these routes exist and always
# respond, but login is only ever REQUIRED elsewhere in the API when
# AUTH_ENABLED=true. See app/auth.py's module docstring and DEMO_GUIDE.md.
@app.post("/api/auth/login")
def auth_login(credentials: dict, request: Request):
    username = str(credentials.get("username", "")).strip()
    password = str(credentials.get("password", ""))
    if not username or not password:
        raise HTTPException(400, "Both 'username' and 'password' are required.")
    live_settings = get_settings()
    client_ip = resolve_client_ip(request, live_settings)
    throttle = get_login_throttle()
    reservation = reserve_login_attempt(
        client_ip=client_ip,
        username=username,
        settings=live_settings,
    )
    try:
        authenticated = auth_module.authenticate(username, password)
    except Exception:
        throttle.release_reservation(reservation)
        raise
    if not authenticated:
        throttle.finalize_failure(reservation=reservation, settings=live_settings)
        raise HTTPException(401, "Incorrect username or password.")
    throttle.record_success(reservation=reservation)
    return auth_module.create_access_token(username)


class _BoundedSlidingWindowLimiter:
    """Process-local bounded per-IP sliding-window rate limiter."""

    def __init__(self, max_requests: int, window_seconds: float, max_keys: int = 4096):
        self._max_requests = max_requests
        self._window = window_seconds
        self._max_keys = max_keys
        self._lock = _threading.Lock()
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def check(self, key: str, label: str) -> None:
        now = time.monotonic()
        cutoff = now - self._window
        with self._lock:
            bucket = self._hits.get(key)
            if bucket is not None:
                while bucket and bucket[0] <= cutoff:
                    bucket.popleft()
                if not bucket:
                    del self._hits[key]
                    bucket = None
            if bucket is not None and len(bucket) >= self._max_requests:
                retry_after = max(1, int(self._window - (now - bucket[0]) + 0.999))
                self._hits.move_to_end(key)
                raise HTTPException(
                    429,
                    f"Rate limit exceeded for {label}; retry after {retry_after}s.",
                    headers={"Retry-After": str(retry_after)},
                )
            if bucket is None:
                # Prune expired keys first before evicting the oldest active entry.
                if len(self._hits) >= self._max_keys:
                    stale = [k for k, dq in self._hits.items() if not dq or dq[-1] <= cutoff]
                    for k in stale:
                        del self._hits[k]
                while len(self._hits) >= self._max_keys:
                    self._hits.popitem(last=False)
                bucket = deque()
                self._hits[key] = bucket
            bucket.append(now)
            self._hits.move_to_end(key)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


_REGISTER_RATE_LIMITER = _BoundedSlidingWindowLimiter(max_requests=10, window_seconds=60.0)
_SPILL_DETECT_RATE_LIMITER = _BoundedSlidingWindowLimiter(max_requests=15, window_seconds=60.0)
_ROUTE_PLAN_RATE_LIMITER = _BoundedSlidingWindowLimiter(max_requests=30, window_seconds=60.0)


def _limit_key(request: Request, user: str) -> str:
    """The signed-in user, else the address: behind the host's proxy every visitor can have the same address."""
    settings = get_settings()
    return f"user:{user}" if settings.auth_enabled else resolve_client_ip(request, settings)


def reset_public_rate_limiters() -> None:
    """Test helper clearing in-memory per-IP public endpoint limiters."""
    _REGISTER_RATE_LIMITER.reset()
    _SPILL_DETECT_RATE_LIMITER.reset()
    _ROUTE_PLAN_RATE_LIMITER.reset()


class AuthRegisterRequest(BaseModel):
    username: StrictStr = Field(..., min_length=1, max_length=128)
    password: StrictStr = Field(..., min_length=1, max_length=1024)


@app.post("/api/auth/register")
def auth_register(credentials: AuthRegisterRequest, request: Request):
    _REGISTER_RATE_LIMITER.check(resolve_client_ip(request, get_settings()), "registration")
    if not get_settings().auth_allow_registration:
        raise HTTPException(403, "Self-registration is disabled on this deployment (AUTH_ALLOW_REGISTRATION=false).")
    username = credentials.username.strip()
    password = credentials.password
    if auth_module.is_configured_operator(username):
        raise HTTPException(403, "Configured operator accounts cannot be self-registered.")
    try:
        auth_module.create_user(username, password)
    except auth_module.AuthError as e:
        raise HTTPException(400, str(e))
    # Never honor client-supplied role fields during self-registration (F-06)
    return auth_module.create_access_token(username, role="user")


@app.get("/api/auth/me")
def auth_me(current_user: str = Depends(get_current_user)):
    return {
        "username": current_user,
        "role": "operator" if auth_module.is_configured_operator(current_user) else "user",
        "auth_enabled": get_settings().auth_enabled,
    }



MAX_CONCURRENT_SYNC_INFERENCE = 4
_SYNC_INFLIGHT_COUNT = 0
_SYNC_INFLIGHT_LOCK = _threading.Lock()


class _OperationCommittingAccepted(Exception):
    """Raised internally when HTTP deadline elapses while DB commit is in progress."""
    def __init__(self, payload: dict):
        super().__init__("Operation committing")
        self.payload = payload


def _parse_idempotency_key(raw_key: str | None) -> str | None:
    if raw_key is None:
        return None
    cleaned = raw_key.strip()
    if not cleaned or len(cleaned) > 128:
        raise HTTPException(
            400,
            "Invalid Idempotency-Key header (must be 1 to 128 non-whitespace characters).",
        )
    return cleaned


def _make_request_fingerprint(scope: str, payload: dict) -> str:
    canonical = json.dumps({"scope": scope, "payload": payload}, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _raise_for_busy_persistence(exc: _persistence_db.PersistenceError) -> None:
    if isinstance(exc, _persistence_db.PersistenceBusyError) or getattr(exc, "category", None) in (
        "database_busy",
        "database_unavailable",
    ):
        raise HTTPException(
            503,
            "Database is temporarily busy; please retry shortly.",
            headers={"Retry-After": "2"},
        ) from exc


def _reserve_or_resolve_idempotent_submission(
    *,
    current_user: str,
    scope: str,
    operation_type: str,
    idempotency_key: str | None,
    fingerprint: str,
    async_mode: bool,
    payload: dict | None = None,
    max_retries: int = 0,
) -> tuple[JSONResponse | None, jobs_module.Job | None]:
    """Atomically reserves a DB operation BEFORE execution/capacity acquisition."""
    if not idempotency_key:
        return None, None
    initial_status = "queued" if async_mode else "running"
    try:
        outcome, op_job = jobs_module.reserve_or_find_operation(
            operation_type=operation_type,
            owner=current_user,
            status=initial_status,
            progress_stage=initial_status,
            worker_active=(not async_mode),
            idempotency_scope=scope,
            idempotency_key=idempotency_key,
            request_fingerprint=fingerprint,
            payload=payload,
            max_retries=max_retries,
        )
    except _persistence_db.PersistenceError as exc:
        _raise_for_busy_persistence(exc)
        raise
    if outcome == "reserved":
        return None, op_job
    if outcome == "conflict":
        raise HTTPException(
            422,
            "Idempotency-Key cannot be reused with different request parameters or payload.",
        )
    if outcome == "completed" or (op_job.result_investigation_id and op_job.status in ("completed", "completed_after_deadline")):
        if async_mode:
            return JSONResponse(status_code=200, content=op_job.to_dict()), None
        if op_job.result_investigation_id:
            inv = get_investigation(op_job.result_investigation_id)
            if inv is not None:
                check_ownership(inv.owner, current_user)
                return JSONResponse(status_code=200, content=inv.to_dict()), None
        return JSONResponse(status_code=200, content=op_job.to_dict()), None
    return JSONResponse(status_code=202, content=op_job.to_dict()), None


async def _reserve_or_resolve_idempotent_submission_async(
    *,
    current_user: str,
    scope: str,
    operation_type: str,
    idempotency_key: str | None,
    fingerprint: str,
    async_mode: bool,
    payload: dict | None = None,
    max_retries: int = 0,
) -> tuple[JSONResponse | None, jobs_module.Job | None]:
    return await asyncio.to_thread(
        _reserve_or_resolve_idempotent_submission,
        current_user=current_user,
        scope=scope,
        operation_type=operation_type,
        idempotency_key=idempotency_key,
        fingerprint=fingerprint,
        async_mode=async_mode,
        payload=payload,
        max_retries=max_retries,
    )


def _resolve_idempotent_submission(
    *,
    current_user: str,
    scope: str,
    idempotency_key: str | None,
    fingerprint: str,
    async_mode: bool,
) -> JSONResponse | None:
    resp, _ = _reserve_or_resolve_idempotent_submission(
        current_user=current_user,
        scope=scope,
        operation_type=scope,
        idempotency_key=idempotency_key,
        fingerprint=fingerprint,
        async_mode=async_mode,
    )
    return resp


def _remove_files(*paths: str | None) -> None:
    for path in paths:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass


async def _run_bounded_sync_investigation(
    *args,
    operation_type: str = "investigation",
    idempotency_scope: str | None = None,
    idempotency_key: str | None = None,
    request_fingerprint: str | None = None,
    cleanup_file_paths: tuple[str | None, ...] = (),
    reserved_op: jobs_module.Job | None = None,
    **kwargs,
):
    """Bounds synchronous `async_job=false` investigations using the shared global
    `MAX_CONCURRENT_INFERENCE` pool, holding capacity until worker exit even on
    HTTP deadline expiry, and atomically arbitrating `committing` -> HTTP 202."""
    global _SYNC_INFLIGHT_COUNT
    with _SYNC_INFLIGHT_LOCK:
        if _SYNC_INFLIGHT_COUNT >= MAX_CONCURRENT_SYNC_INFERENCE:
            if reserved_op is not None:
                await asyncio.to_thread(jobs_module.release_unstarted_operation, reserved_op.id)
            _remove_files(*cleanup_file_paths)
            raise HTTPException(
                429,
                "Synchronous investigation capacity is busy. Retry shortly or submit with async_job=true.",
                headers={"Retry-After": "5"},
            )
        _SYNC_INFLIGHT_COUNT += 1

    acquired = await asyncio.to_thread(jobs_module.try_acquire_execution_slot, timeout=0.5)
    if not acquired:
        with _SYNC_INFLIGHT_LOCK:
            _SYNC_INFLIGHT_COUNT = max(0, _SYNC_INFLIGHT_COUNT - 1)
        if reserved_op is not None:
            await asyncio.to_thread(jobs_module.release_unstarted_operation, reserved_op.id)
        _remove_files(*cleanup_file_paths)
        raise HTTPException(
            429,
            "Inference capacity is busy across active workers. Retry shortly or poll existing operations.",
            headers={"Retry-After": "5"},
        )

    timeout_s = max(0.0, float(get_settings().processing_timeout_seconds or 0.0))
    deadline = (time.monotonic() + timeout_s) if timeout_s > 0 else None
    ctrl = jobs_module.ExecutionControl(deadline=deadline)
    if reserved_op is not None:
        op = reserved_op
        ctrl.operation_id = op.id
        op._control = ctrl
        op._cancel_event = ctrl.cancel_event
        op.worker_active = True
    else:
        op = await asyncio.to_thread(
            jobs_module.create_sync_operation,
            operation_type=operation_type,
            owner=str(kwargs.get("owner") or "anonymous"),
            idempotency_scope=idempotency_scope,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
            control=ctrl,
        )

    def _worker():
        global _SYNC_INFLIGHT_COUNT
        res_inv = None
        err_str = None
        try:
            with jobs_module.operation_heartbeat(op.id):
                with jobs_module.execution_guard(control=ctrl):
                    res_inv = run_investigation(
                        *args,
                        timeout_seconds=timeout_s if timeout_s > 0 else None,
                        cancel_event=ctrl.cancel_event,
                        **kwargs,
                    )
            return res_inv
        except Exception as exc:
            err_str = str(exc)
            raise
        finally:
            inv_id = (
                (res_inv.id if res_inv is not None else None)
                or ctrl.committed_investigation_id
            )
            jobs_module.finalize_sync_operation(
                op.id,
                result_investigation_id=inv_id,
                error=err_str,
                control=ctrl,
            )
            _remove_files(*cleanup_file_paths)
            jobs_module.release_execution_slot()
            with _SYNC_INFLIGHT_LOCK:
                _SYNC_INFLIGHT_COUNT = max(0, _SYNC_INFLIGHT_COUNT - 1)

    loop = asyncio.get_running_loop()
    fut = loop.run_in_executor(jobs_module.get_worker_executor(), _worker)
    try:
        if timeout_s > 0:
            end_mono = time.monotonic() + timeout_s
            while True:
                remaining = end_mono - time.monotonic()
                if remaining <= 0:
                    raise asyncio.TimeoutError()
                try:
                    return await asyncio.wait_for(asyncio.shield(fut), timeout=min(remaining, 15.0))
                except asyncio.TimeoutError:
                    if time.monotonic() >= end_mono:
                        raise
                    jobs_module.refresh_operation_heartbeat(op.id)
        return await fut
    except (asyncio.TimeoutError, jobs_module.ProcessingTimeoutError):
        phase = await asyncio.to_thread(jobs_module.handle_deadline_expiry, ctrl, timeout_s)
        if phase == "committed" and ctrl.committed_investigation_id:
            committed_inv = await asyncio.to_thread(get_investigation, ctrl.committed_investigation_id)
            if committed_inv is not None:
                return committed_inv
            phase = "committing"
        if phase == "committing":
            latest = await asyncio.to_thread(jobs_module.get_operation, op.id)
            payload = latest.to_dict() if latest is not None else op.to_dict()
            payload["status"] = "committing"
            payload["detail"] = (
                "Processing deadline elapsed while database commit is in progress; "
                "poll status_url for final persisted result."
            )
            raise _OperationCommittingAccepted(payload)
        raise HTTPException(
            504,
            f"Processing exceeded the {timeout_s:.1f}s timeout; cooperative cancellation requested "
            "(worker capacity stays reserved until thread exit).",
        )


def _compute_file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


@app.post("/api/spill/detect")
async def spill_detect(
    request: Request,
    mode: str = Query("demo", pattern="^(demo|custom_ais|live_ais)$", description="'demo' (synthetic offline scenario), 'custom_ais' (requires prior AIS upload), or 'live_ais' (attempts a configured live AIS provider, falls back to synthetic)"),
    search_radius_km: float = Query(SEARCH_RADIUS_KM_DEFAULT, gt=0.0, le=2000.0),
    time_window_hours: float = Query(TIME_WINDOW_HOURS_DEFAULT, gt=0.0, le=720.0),
    idempotency_key_raw: str | None = Header(default=None, alias="Idempotency-Key"),
    current_user: str = Depends(get_current_user),
):
    """Runs the full end-to-end pipeline: detection -> characterisation ->
    hindcast -> AIS analysis -> attribution scoring under bounded concurrency and
    configured `PROCESSING_TIMEOUT_SECONDS`. Returns the complete investigation
    object (powers the 'Run Demo Investigation' workflow)."""
    _SPILL_DETECT_RATE_LIMITER.check(_limit_key(request, current_user), "spill detection")
    ais_path = _get_user_ais_path(current_user) if mode == "custom_ais" else None
    if mode == "custom_ais" and not ais_path:
        raise HTTPException(400, "mode=custom_ais requires an AIS CSV to be uploaded first via POST /api/ais/upload.")
    idem_key = _parse_idempotency_key(idempotency_key_raw)
    fp = _make_request_fingerprint(
        "spill_detect",
        {
            "mode": mode,
            "ais_path": os.path.basename(ais_path) if ais_path else None,
            "search_radius_km": search_radius_km,
            "time_window_hours": time_window_hours,
        },
    )
    existing_resp, reserved_op = await _reserve_or_resolve_idempotent_submission_async(
        current_user=current_user,
        scope="spill_detect",
        operation_type="spill_detect",
        idempotency_key=idem_key,
        fingerprint=fp,
        async_mode=False,
    )
    if existing_resp is not None:
        return existing_resp
    try:
        inv = await _run_bounded_sync_investigation(
            mode=mode, ais_csv_path=ais_path,
            search_radius_km=search_radius_km, time_window_hours=time_window_hours,
            owner=current_user,
            operation_type="spill_detect",
            idempotency_scope="spill_detect",
            idempotency_key=idem_key,
            request_fingerprint=fp,
            reserved_op=reserved_op,
        )
    except _OperationCommittingAccepted as acc:
        return JSONResponse(status_code=202, content=acc.payload)
    except HTTPException:
        raise
    except _persistence_db.PersistenceError as e:
        _raise_for_busy_persistence(e)
        raise HTTPException(500, f"Database persistence failure: {e}")
    except ValueError as e:
        raise HTTPException(400, f"Could not run investigation: {e}")
    return inv.to_dict()


_AIS_UPLOAD_LOCK = _threading.Lock()
_LAST_UPLOADED_AIS: dict = {}
_USER_UPLOADED_AIS: dict[str, dict] = {}


def _get_user_ais_path(user_or_owner: str | None = None) -> str | None:
    with _AIS_UPLOAD_LOCK:
        if get_settings().auth_enabled:
            if not user_or_owner:
                return None
            user_data = _USER_UPLOADED_AIS.get(user_or_owner)
            return user_data.get("path") if user_data else None
        return _LAST_UPLOADED_AIS.get("path")


def _save_upload_with_size_limit(file, suffix: str, max_bytes: int) -> tuple[str, str]:
    """Streams an UploadFile to a safe temp file, enforcing a hard size cap
    without ever buffering the whole file in memory first. Raises
    HTTPException(413) and cleans up any partial temp file if the cap is
    exceeded - this is a real Content-Length-independent enforcement (a
    caller can't bypass it by omitting/lying about Content-Length).

    `suffix` becomes the temp file's extension only (tempfile.mkstemp-style
    random name), never derived from a user-controlled path - this, plus
    never using the raw uploaded filename as a filesystem path anywhere,
    is what prevents path traversal via a crafted filename.

    Returns (temp_path, sha256_hex) - the hash is computed in the same
    streaming pass (no second read of the file), so recording input-file
    provenance (see Investigation.config_used["input_file_sha256"]) costs
    nothing extra."""
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    written = 0
    chunk_size = 1024 * 1024
    hasher = hashlib.sha256()
    try:
        with tmp as f:
            while True:
                chunk = file.file.read(chunk_size)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise HTTPException(
                        413,
                        f"Uploaded file exceeds the maximum allowed size of {max_bytes / (1024 * 1024):.0f} MB.",
                    )
                hasher.update(chunk)
                f.write(chunk)
    except HTTPException:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
        raise
    return tmp.name, hasher.hexdigest()


async def _save_upload_with_size_limit_async(file: UploadFile, suffix: str, max_bytes: int) -> tuple[str, str]:
    """Async streaming upload saver: reads bounded chunks without blocking the
    asyncio event loop and writes through a single open file handle + SHA-256 hasher."""
    tmp = await asyncio.to_thread(tempfile.NamedTemporaryFile, mode="wb", delete=False, suffix=suffix)
    tmp_path = tmp.name
    written = 0
    chunk_size = 1024 * 1024
    hasher = hashlib.sha256()

    def _write_chunk(chunk_bytes: bytes) -> None:
        hasher.update(chunk_bytes)
        tmp.write(chunk_bytes)

    try:
        while True:
            chunk = await file.read(chunk_size)
            if not chunk:
                break
            written += len(chunk)
            if written > max_bytes:
                raise HTTPException(
                    413,
                    f"Uploaded file exceeds the maximum allowed size of {max_bytes / (1024 * 1024):.0f} MB.",
                )
            await asyncio.to_thread(_write_chunk, chunk)
        await asyncio.to_thread(tmp.close)
    except BaseException:
        try:
            await asyncio.to_thread(tmp.close)
        except OSError:
            pass
        try:
            await asyncio.to_thread(os.unlink, tmp_path)
        except OSError:
            pass
        raise
    return tmp_path, hasher.hexdigest()


@app.post("/api/ais/upload")
async def upload_ais(file: UploadFile = File(...), current_user: str = Depends(get_current_user)):
    """Accepts a MarineCadastre-format (or generically-headered) AIS CSV for
    use in a subsequent /api/spill/detect?mode=custom_ais call."""
    s = get_settings()
    ext = os.path.splitext(file.filename or "")[1].lower() or ".csv"
    if ext not in s.allowed_ais_extensions:
        raise HTTPException(
            400,
            f"Unsupported AIS file type '{ext}'. Supported: {', '.join(s.allowed_ais_extensions)}",
        )
    tmp_path, upload_sha256 = await _save_upload_with_size_limit_async(file, ext, s.max_upload_size_bytes)
    # Section 9 fix: a previous upload's temp file was silently orphaned on
    # disk every time a new one replaced it - clean it up now that it's about
    # to be superseded, scoped per user to prevent cross-user races.
    auth_on = s.auth_enabled
    user_key = current_user if auth_on else "anonymous"
    entry = {"path": tmp_path, "filename": file.filename, "sha256": upload_sha256}
    with _AIS_UPLOAD_LOCK:
        previous_path = _USER_UPLOADED_AIS.get(user_key, {}).get("path") or (
            _LAST_UPLOADED_AIS.get("path") if not auth_on else None
        )
        _USER_UPLOADED_AIS[user_key] = entry
        if not auth_on:
            _LAST_UPLOADED_AIS.clear()
            _LAST_UPLOADED_AIS.update(entry)
    if previous_path and previous_path != tmp_path:
        try:
            os.unlink(previous_path)
        except OSError:
            pass
    _log.info("ais_uploaded", extra={"uploaded_filename": file.filename})
    return {"status": "uploaded", "filename": file.filename}


@app.post("/api/satellite/upload")
async def upload_satellite_image(
    file: UploadFile = File(...),
    ais_file: UploadFile | None = File(None, description="Optional CSV of ship positions (MMSI, date and time in UTC, latitude, longitude). Used for this image only, and only if it covers the place and time of the slick's estimated origin. Deleted after the check."),
    detector: str = Query("auto", pattern="^(classical|ml|auto)$"),
    allow_fallback: bool | None = Query(None, description="Defaults to False for detector='ml' (strict) and True for detector='auto'. Explicit overrides apply."),
    center_lat: float = Query(19.05, ge=-90.0, le=90.0, description="Accepted for older clients. Without a position in the file, no location or area is reported."),
    center_lon: float = Query(71.20, ge=-180.0, le=180.0, description="Accepted for older clients. Without a position in the file, no location or area is reported."),
    observed_time: str | None = Query(None, description="When the image was taken, e.g. 2019-01-01T05:12Z (UTC unless it has an offset). Without it, the time in the file or in a Sentinel-1 file name is used. If there is none, weather, drift and age are not reported."),
    channel_order: str | None = Query(None, pattern="^(VV,VH|VH,VV)$", description="For a two-channel file that does not name its channels: which comes first. Names in the file take precedence. With neither, the upload is refused."),
    search_radius_km: float = Query(SEARCH_RADIUS_KM_DEFAULT, gt=0.0, le=2000.0),
    time_window_hours: float = Query(TIME_WINDOW_HOURS_DEFAULT, gt=0.0, le=720.0),
    async_job: bool = Query(False, description="When True, runs investigation as an asynchronous background job, returning HTTP 202 with job status."),
    idempotency_key_raw: str | None = Header(default=None, alias="Idempotency-Key"),
    current_user: str = Depends(get_current_user),
):
    """
    Runs the full investigation pipeline against a user-uploaded SAR image
    (GeoTIFF or PNG).

    Detector semantics:
    - `detector="auto"` (default): attempts ML (ONNX Runtime CPU / PyTorch) on
      dual-polarization (VV+VH) imagery; automatically runs Classical SAR on
      single-band inputs or falls back on invalid/empty/unavailable ML output
      with explicit sanitized `fallback_reason` and `detector_used`.
    - `detector="ml"`: requests ML inference; pair with `allow_fallback=false`
      to fail strictly with HTTP 422 when ML cannot produce a valid dual-pol
      prediction instead of falling back to classical.
    - `detector="classical"`: explicitly runs the classical dark-spot detector.

    Responses include `satellite.detector_used`, `satellite.confidence_kind`
    (`calibrated_probability` / `probability` / `mean_mask_probability` /
    `heuristic_score`), and `satellite.canonical_verdict` (`Oil` / `No-Oil` /
    `Lookalike` / `Uncertain`; `No Oil` and `No-Oil` normalize identically).
    `calibrated_probability` only means the score was temperature-scaled: it is
    a model score, not the chance of being right. See
    `scene_classification.score_reliability` for how often it was right.
    """
    s = get_settings()
    eff_allow_fallback = (detector != "ml") if allow_fallback is None else bool(allow_fallback)
    idem_key = _parse_idempotency_key(idempotency_key_raw)
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in s.allowed_satellite_extensions:
        raise HTTPException(
            400,
            f"Unsupported file type '{ext}'. Supported: {', '.join(s.allowed_satellite_extensions)}",
        )
    taken_at = parse_image_time(observed_time) if observed_time else None
    if observed_time and taken_at is None:
        raise HTTPException(422, "The image time must be a full date and time in the past, for example 2019-01-01T05:12Z (UTC).")
    ais_ext = os.path.splitext(ais_file.filename or "")[1].lower() if ais_file else None
    if ais_ext is not None and ais_ext not in s.allowed_ais_extensions:
        raise HTTPException(400, f"The ship file must be one of these types: {', '.join(s.allowed_ais_extensions)}")
    ais_path = ais_sha256 = None
    tmp_path, upload_sha256 = await _save_upload_with_size_limit_async(file, ext, s.max_upload_size_bytes)
    handed_off_to_job = False
    try:
        if ais_file:
            image_bytes = await asyncio.to_thread(os.path.getsize, tmp_path)
            remaining_bytes = max(0, s.max_upload_size_bytes - image_bytes)
            try:
                ais_path, ais_sha256 = await _save_upload_with_size_limit_async(ais_file, ais_ext, remaining_bytes)
            except HTTPException as exc:
                if exc.status_code == 413:
                    raise HTTPException(
                        413,
                        f"Combined uploaded files exceed the maximum allowed size of {s.max_upload_size_bytes / (1024 * 1024):.0f} MB.",
                    ) from None
                raise
            try:
                await asyncio.to_thread(check_ship_file, ais_path)
            except ValueError as e:
                raise HTTPException(400, f"The ship file cannot be used. {e}")
        fp = _make_request_fingerprint(
            "satellite_upload",
            {
                "sha256": upload_sha256,
                "ais_sha256": ais_sha256,
                "detector": detector,
                "allow_fallback": eff_allow_fallback,
                "center_lat": center_lat,
                "center_lon": center_lon,
                "observed_time": str(taken_at or time_from_name(file.filename)),
                "channel_order": channel_order,
                "search_radius_km": search_radius_km,
                "time_window_hours": time_window_hours,
            },
        )
        existing_resp, reserved_op = await _reserve_or_resolve_idempotent_submission_async(
            current_user=current_user,
            scope="satellite_upload",
            operation_type="satellite_upload",
            idempotency_key=idem_key,
            fingerprint=fp,
            async_mode=async_job,
        )
        if existing_resp is not None:
            return existing_resp

        try:
            await asyncio.to_thread(_check_image_dimensions, tmp_path, ext)
        except Exception:
            if reserved_op is not None:
                await asyncio.to_thread(jobs_module.release_unstarted_operation, reserved_op.id)
            raise

        if async_job:
            job_id = reserved_op.id if reserved_op is not None else str(uuid.uuid4())
            _user_name = file.filename or "the uploaded file"

            def _work():
                try:
                    return run_investigation(
                        mode="real_satellite",
                        ais_csv_path=ais_path,
                        image_path=tmp_path,
                        detector=detector,
                        allow_fallback=eff_allow_fallback,
                        center_lat=center_lat,
                        center_lon=center_lon,
                        observed_time_override=taken_at,
                        original_filename=file.filename,
                        channel_order=channel_order,
                        search_radius_km=search_radius_km,
                        time_window_hours=time_window_hours,
                        owner=current_user,
                        input_file_sha256=upload_sha256,
                        progress_callback=lambda st: jobs_module.update_job_progress(job_id, st),
                    )
                except Exception as ex:
                    import re as _re
                    raw_msg = str(ex)
                    safe_msg = _re.sub(r"'[^']*[/\\][^']*'", f"'{_user_name}'", raw_msg)
                    if safe_msg == raw_msg:
                        safe_msg = raw_msg.replace(tmp_path, _user_name)
                    safe_msg = _sanitize_client_text(safe_msg) or safe_msg
                    raise RuntimeError(safe_msg) from None
                finally:
                    _remove_files(tmp_path, ais_path)

            try:
                job = await asyncio.to_thread(
                    jobs_module.submit_job,
                    "satellite_upload",
                    _work,
                    owner=current_user,
                    job_id=job_id,
                    enforce_shared_capacity=True,
                    idempotency_scope="satellite_upload",
                    idempotency_key=idem_key,
                    request_fingerprint=fp,
                    reserved_job=reserved_op,
                )
            except jobs_module.JobQueueCapacityExceeded as e:
                if reserved_op is not None:
                    await asyncio.to_thread(jobs_module.release_unstarted_operation, reserved_op.id)
                raise HTTPException(429, str(e), headers={"Retry-After": "5"})
            handed_off_to_job = True
            return JSONResponse(status_code=202, content=job.to_dict())

        handed_off_to_job = True
        inv = await _run_bounded_sync_investigation(
            mode="real_satellite",
            ais_csv_path=ais_path,
            image_path=tmp_path,
            detector=detector,
            allow_fallback=eff_allow_fallback,
            center_lat=center_lat,
            center_lon=center_lon,
            observed_time_override=taken_at,
            original_filename=file.filename,
            channel_order=channel_order,
            search_radius_km=search_radius_km,
            time_window_hours=time_window_hours,
            owner=current_user,
            input_file_sha256=upload_sha256,
            operation_type="satellite_upload",
            idempotency_scope="satellite_upload",
            idempotency_key=idem_key,
            request_fingerprint=fp,
            cleanup_file_paths=(tmp_path, ais_path),
            reserved_op=reserved_op,
        )
    except _OperationCommittingAccepted as acc:
        return JSONResponse(status_code=202, content=acc.payload)
    except _persistence_db.PersistenceError as e:
        _raise_for_busy_persistence(e)
        raise HTTPException(500, f"Database persistence failure: {e}")
    except HTTPException:
        raise
    except Exception as e:
        # Covers corrupt/unreadable GeoTIFF or PNG (unsupported codec,
        # truncated file, non-image content with an image extension, ...) -
        # str(e) here is the adapter's own message (see
        # app/satellite/real_image.py), never a raw traceback. Some of
        # these messages (e.g. PIL's "cannot identify image file '<path>'")
        # embed the server-side random temp file path, which we never want
        # in a user-facing error - swap it for the original filename the
        # user actually recognizes before it leaves the server.
        #
        # Use re.sub so the substitution works cross-platform: on Windows,
        # PIL embeds the path with backslash separators inside a quoted
        # string (e.g. "cannot identify image file 'C:\\Users\\...\\tmpXXX.png'"),
        # making a plain str.replace(tmp_path, ...) silently fail because
        # Python's own tmp_path string uses os.sep separators that may not
        # match PIL's embedded representation byte-for-byte.  The pattern
        # matches a single-quoted file path anywhere in the error string and
        # replaces it; re.escape(tmp_path) is also tried as a fallback so
        # the replacement still works on Linux where PIL uses the path as-is.
        import re as _re
        _user_name = file.filename or "the uploaded file"
        # Match paths quoted with single-quotes (PIL's format on both platforms)
        _safe = _re.sub(r"'[^']*[/\\][^']*'", f"'{_user_name}'", str(e))
        # If the above regex didn't match (non-PIL error), try plain replace
        if _safe == str(e):
            _safe = str(e).replace(tmp_path, _user_name)
        safe_detail = _sanitize_client_text(_safe) or _safe
        _log.warning("satellite_upload_processing_failed", extra={"uploaded_filename": file.filename, "error": str(e)})
        raise HTTPException(422, f"Could not process uploaded image: {safe_detail}")
    finally:
        if not handed_off_to_job:
            _remove_files(tmp_path, ais_path)
    return inv.to_dict()


def _load_sample_diagnostics_index() -> dict[str, dict]:
    diag_path = os.path.join(os.path.dirname(__file__), "..", "data", "sample_sar", "sample_sar_diagnostics.json")
    out: dict[str, dict] = {}
    if not os.path.isfile(diag_path):
        return out
    try:
        import json as _json
        with open(diag_path, "r", encoding="utf-8") as fh:
            data = _json.load(fh)
        for entry in data.get("samples") or []:
            raw_in = str(entry.get("input_path") or "").replace("\\", "/")
            fname = os.path.basename(raw_in)
            if fname:
                out[fname] = entry
    except Exception:
        pass
    return out


@app.get("/api/satellite/samples")
def list_sample_satellite_scenes():
    """Returns bundled SAR GeoTIFF scenes with truthful synthetic vs Zenodo Sentinel-1 provenance."""
    diag_by_name = _load_sample_diagnostics_index()
    catalog = [
        {
            "id": "demo_oil_scene_03.tif",
            "name": "Oil Spill Scene 1 (Zenodo Sentinel-1 Dual-Pol)",
            "description": "Real Sentinel-1 SAR dual-polarization (VV/VH) oil slick from the Zenodo dataset with genuine radar speckle.",
            "type": "oil",
            "default_real": True,
        },
        {
            "id": "demo_oil_scene_01.tif",
            "name": "Oil Spill Scene 2 (Synthetic Procedural SAR)",
            "description": "Synthetic procedural dual-pol Gaussian SAR scene (not real Sentinel-1 imagery; triggers documented classical fallback in auto/ML fallback mode).",
            "type": "oil",
            "default_real": False,
        },
        {
            "id": "demo_oil_scene_02.tif",
            "name": "Oil Spill Scene 3 (Synthetic Procedural SAR)",
            "description": "Synthetic procedural dual-pol Gaussian SAR scene (not real Sentinel-1 imagery; for pipeline/UI workflow testing only).",
            "type": "oil",
            "default_real": False,
        },
        {
            "id": "demo_lookalike_scene_01.tif",
            "name": "Lookalike Anomaly (Synthetic Procedural SAR)",
            "description": "Synthetic procedural Gaussian SAR dark-patch anomaly (not real Sentinel-1 imagery; tests lookalike/abstention gating).",
            "type": "lookalike",
            "default_real": False,
        },
        {
            "id": "demo_no_oil_scene_01.tif",
            "name": "Clean Sea (Synthetic Procedural SAR)",
            "description": "Synthetic procedural Gaussian clean ocean scene without oil slicks (not real Sentinel-1 imagery).",
            "type": "clean",
            "default_real": False,
        },
    ]
    out = []
    for item in catalog:
        diag = diag_by_name.get(item["id"])
        is_real = bool(diag["is_real_sentinel1"]) if diag and "is_real_sentinel1" in diag else item["default_real"]
        prov = (
            str(diag.get("provenance"))
            if diag and diag.get("provenance")
            else ("zenodo_sentinel1_sar_dual_pol" if is_real else "procedural_synthetic_gaussian_noise")
        )
        out.append({
            "id": item["id"],
            "name": item["name"],
            "description": item["description"],
            "type": item["type"],
            "is_real_sentinel1": is_real,
            "is_synthetic": not is_real,
            "provenance": prov,
            "sample_badge": "Real Sentinel-1 SAR (Zenodo)" if is_real else "Synthetic Procedural SAR",
        })
    return out


@app.post("/api/satellite/sample")
async def analyze_sample_satellite(
    sample_name: str = Query("demo_oil_scene_03.tif", description="Filename of the bundled sample SAR scene"),
    detector: str = Query("auto", pattern="^(classical|ml|auto)$"),
    allow_fallback: bool | None = Query(None, description="Defaults to False for detector='ml' (strict) and True for detector='auto'."),
    center_lat: float = Query(19.05, ge=-90.0, le=90.0),
    center_lon: float = Query(71.20, ge=-180.0, le=180.0),
    search_radius_km: float = Query(SEARCH_RADIUS_KM_DEFAULT, gt=0.0, le=2000.0),
    time_window_hours: float = Query(TIME_WINDOW_HOURS_DEFAULT, gt=0.0, le=720.0),
    async_job: bool = Query(False, description="When True, runs investigation as an asynchronous background job, returning HTTP 202 with job status."),
    idempotency_key_raw: str | None = Header(default=None, alias="Idempotency-Key"),
    current_user: str = Depends(get_current_user),
):
    """Runs the investigation pipeline on a bundled sample GeoTIFF scene (see GET /api/satellite/samples for real vs synthetic provenance)."""
    eff_allow_fallback = (detector != "ml") if allow_fallback is None else bool(allow_fallback)
    idem_key = _parse_idempotency_key(idempotency_key_raw)
    sample_dir = os.path.join(os.path.dirname(__file__), "..", "data", "sample_sar")
    safe_name = os.path.basename(sample_name)
    sample_path = os.path.join(sample_dir, safe_name)
    if not await asyncio.to_thread(os.path.isfile, sample_path):
        raise HTTPException(404, f"Sample SAR scene '{safe_name}' not found.")

    file_sha256 = await asyncio.to_thread(_compute_file_sha256, sample_path)
    fp = _make_request_fingerprint(
        "satellite_sample",
        {
            "sample_name": safe_name,
            "sha256": file_sha256,
            "detector": detector,
            "allow_fallback": eff_allow_fallback,
            "center_lat": center_lat,
            "center_lon": center_lon,
            "search_radius_km": search_radius_km,
            "time_window_hours": time_window_hours,
        },
    )
    existing_resp, reserved_op = await _reserve_or_resolve_idempotent_submission_async(
        current_user=current_user,
        scope="satellite_sample",
        operation_type="satellite_sample",
        idempotency_key=idem_key,
        fingerprint=fp,
        async_mode=async_job,
    )
    if existing_resp is not None:
        return existing_resp

    try:
        if async_job:
            job_id = reserved_op.id if reserved_op is not None else str(uuid.uuid4())

            def _sample_work():
                return run_investigation(
                    mode="real_satellite",
                    image_path=sample_path,
                    detector=detector,
                    allow_fallback=eff_allow_fallback,
                    center_lat=center_lat,
                    center_lon=center_lon,
                    search_radius_km=search_radius_km,
                    time_window_hours=time_window_hours,
                    owner=current_user,
                    input_file_sha256=file_sha256,
                    progress_callback=lambda st: jobs_module.update_job_progress(job_id, st),
                )

            try:
                job = await asyncio.to_thread(
                    jobs_module.submit_job,
                    "satellite_sample",
                    _sample_work,
                    owner=current_user,
                    job_id=job_id,
                    enforce_shared_capacity=True,
                    idempotency_scope="satellite_sample",
                    idempotency_key=idem_key,
                    request_fingerprint=fp,
                    reserved_job=reserved_op,
                )
            except jobs_module.JobQueueCapacityExceeded as e:
                if reserved_op is not None:
                    await asyncio.to_thread(jobs_module.release_unstarted_operation, reserved_op.id)
                raise HTTPException(429, str(e), headers={"Retry-After": "5"})
            return JSONResponse(status_code=202, content=job.to_dict())

        inv = await _run_bounded_sync_investigation(
            mode="real_satellite",
            image_path=sample_path,
            detector=detector,
            allow_fallback=eff_allow_fallback,
            center_lat=center_lat,
            center_lon=center_lon,
            search_radius_km=search_radius_km,
            time_window_hours=time_window_hours,
            owner=current_user,
            input_file_sha256=file_sha256,
            operation_type="satellite_sample",
            idempotency_scope="satellite_sample",
            idempotency_key=idem_key,
            request_fingerprint=fp,
            reserved_op=reserved_op,
        )
    except _OperationCommittingAccepted as acc:
        return JSONResponse(status_code=202, content=acc.payload)
    except HTTPException:
        raise
    except Exception as e:
        _log.warning("sample_satellite_processing_failed", extra={"sample_name": safe_name, "error": str(e)})
        raise HTTPException(
            422,
            f"Could not process sample scene '{safe_name}'. Verify scene format and detector availability.",
        )

    return inv.to_dict()


# Checking runs before a processing slot is taken, so it gets its own limit of one at a time.
_IMAGE_CHECK_LOCK = _threading.Lock()


def _check_image_dimensions(path: str, ext: str) -> None:
    """Section 9: rejects absurdly large images before they reach the
    detector pipeline (a decompression-bomb-style DoS vector), independent
    of the byte-size cap already enforced by `_save_upload_with_size_limit`
    (a small file can still decode to a huge array). Any error, including a
    file that cannot be read, propagates so the upload is refused."""
    from app.satellite.real_image import check_decoded_size, check_tiff
    if ext in (".tif", ".tiff", ".geotiff"):
        import tifffile
        with _IMAGE_CHECK_LOCK, tifffile.TiffFile(path) as tf:
            check_tiff(tf)
    else:
        from PIL import Image
        with Image.open(path) as img:
            width, height = img.size
            bytes_per_sample = 2 if "16" in img.mode else 4 if img.mode in ("F", "I") else 1
            check_decoded_size(height, width, height * width * len(img.getbands()) * bytes_per_sample)


# =============================================================================
# Section 8: background job processing (additive - the synchronous routes
# above are unchanged and remain the primary/demo path)
# =============================================================================
def _handle_investigation_job(payload: dict) -> Any:
    mode = payload.get("mode", "demo")
    detector = payload.get("detector", "classical")
    search_radius_km = float(payload.get("search_radius_km", SEARCH_RADIUS_KM_DEFAULT))
    time_window_hours = float(payload.get("time_window_hours", TIME_WINDOW_HOURS_DEFAULT))
    owner = payload.get("owner", "anonymous")
    ais_path = _get_user_ais_path(owner) if mode == "custom_ais" else None
    return run_investigation(
        mode=mode,
        ais_csv_path=ais_path,
        detector=detector,
        search_radius_km=search_radius_km,
        time_window_hours=time_window_hours,
        owner=owner,
    )

jobs_module.register_job_handler("investigation", _handle_investigation_job)


@app.post("/api/jobs/investigation")
def create_investigation_job(
    mode: str = Query("demo", pattern="^(demo|custom_ais|live_ais)$"),
    detector: str = Query("classical", pattern="^(classical|ml|auto)$"),
    allow_fallback: bool | None = Query(None),
    search_radius_km: float = Query(SEARCH_RADIUS_KM_DEFAULT, gt=0.0, le=2000.0),
    time_window_hours: float = Query(TIME_WINDOW_HOURS_DEFAULT, gt=0.0, le=720.0),
    idempotency_key_raw: str | None = Header(default=None, alias="Idempotency-Key"),
    current_user: str = Depends(get_current_user),
):
    """Async equivalent of POST /api/spill/detect returning a durable operation/job handle."""
    ais_path = _get_user_ais_path(current_user) if mode == "custom_ais" else None
    if mode == "custom_ais" and not ais_path:
        raise HTTPException(400, "mode=custom_ais requires an AIS CSV to be uploaded first via POST /api/ais/upload.")
    idem_key = _parse_idempotency_key(idempotency_key_raw)
    eff_allow_fallback = (detector != "ml") if allow_fallback is None else bool(allow_fallback)

    payload = {
        "mode": mode,
        "detector": detector,
        "allow_fallback": eff_allow_fallback,
        "search_radius_km": search_radius_km,
        "time_window_hours": time_window_hours,
        "owner": current_user,
    }
    fp = _make_request_fingerprint("investigation_job", payload)
    max_retries = 1 if mode == "demo" else 0
    existing_resp, reserved_op = _reserve_or_resolve_idempotent_submission(
        current_user=current_user,
        scope="investigation_job",
        operation_type="investigation",
        idempotency_key=idem_key,
        fingerprint=fp,
        async_mode=True,
        payload=payload,
        max_retries=max_retries,
    )
    if existing_resp is not None:
        return existing_resp

    job_id = reserved_op.id if reserved_op is not None else str(uuid.uuid4())

    def _work():
        return run_investigation(
            mode=mode, ais_csv_path=ais_path,
            detector=detector,
            allow_fallback=eff_allow_fallback,
            search_radius_km=search_radius_km, time_window_hours=time_window_hours,
            owner=current_user,
            progress_callback=lambda st: jobs_module.update_job_progress(job_id, st),
        )

    try:
        job = jobs_module.submit_job(
            "investigation", _work, owner=current_user, job_id=job_id,
            payload=payload, max_retries=max_retries,
            enforce_shared_capacity=True,
            idempotency_scope="investigation_job",
            idempotency_key=idem_key,
            request_fingerprint=fp,
            reserved_job=reserved_op,
        )
    except jobs_module.JobQueueCapacityExceeded as e:
        if reserved_op is not None:
            jobs_module.release_unstarted_operation(reserved_op.id)
        raise HTTPException(429, str(e), headers={"Retry-After": "5"})
    return job.to_dict()


@app.get("/api/jobs/{job_id}")
@app.get("/api/operations/{job_id}")
def get_job_status(job_id: str, current_user: str = Depends(get_current_user)):
    job = jobs_module.get_job(job_id)
    if job is None:
        raise HTTPException(404, "Operation not found")
    check_ownership(job.owner, current_user)
    return job.to_dict()


@app.post("/api/jobs/{job_id}/cancel")
@app.post("/api/operations/{job_id}/cancel")
def cancel_job_endpoint(job_id: str, current_user: str = Depends(get_current_user)):
    """Requests cancellation for an operation and truthfully reports disposition."""
    job = jobs_module.get_job(job_id)
    if job is None:
        raise HTTPException(404, "Operation not found")
    check_ownership(job.owner, current_user)
    return jobs_module.cancel_job_with_details(job_id)


@app.get("/api/ml/status")
def get_ml_status():
    """Honest status of the optional ML detector - checkpoint load state,
    real training history, and whether the ACTIVE checkpoint is trained on
    real Zenodo data or is still the synthetic-trained prototype. See
    app/ml/README_ML_STATUS.md and MODEL_CARD.md for full detail.

    Also backs the "ML TRAINING" page's Model Overview / Provenance
    sections (see `/api/ml/training-history` and `/api/ml/metrics` for the
    page's other two sections). `genuine_evaluation_metrics_available` and
    `num_test_samples` below are read fresh from `evaluation_report.json`
    on every call (never cached), same as `/api/ml/metrics` itself, so this
    can never disagree with it about whether genuine metrics exist."""
    from app.ml.detector import (
        get_ml_engine, TORCH_AVAILABLE, RUNTIME_ONNX_CPU,
    )
    engine = get_ml_engine()
    runtime_info = dict(engine.get_runtime_info())
    if "onnx_load_errors" in runtime_info:
        runtime_info["onnx_load_errors"] = _sanitize_error_list(runtime_info["onnx_load_errors"])
    safe_load_errors = _sanitize_error_list(engine.load_errors)

    if not engine.available:
        # Neither runtime loaded. Report BOTH availability flags truthfully -
        # never claim torch is present to make the page look healthier, and
        # never imply ONNX is serving when it failed to load.
        #
        # `provenance` here MUST be `engine.provenance` (which
        # MLDetectorEngine._finish_load sets to "ML_UNAVAILABLE" in exactly
        # this situation - see app/ml/detector.py), not a hardcoded
        # PROVENANCE_ML_SYNTHETIC constant. Hardcoding it was a real bug,
        # not a stale test: it claimed the synthetic-trained PROTOTYPE model
        # was the active provenance when in fact NO model - real or
        # synthetic - was loaded at all. Caught by
        # test_ml_status_returns_200_and_never_claims_validated, which
        # independently derives its expectation from this same engine
        # attribute, so the two can never silently drift apart again.
        return {
            "torch_available": TORCH_AVAILABLE,
            "onnx_available": runtime_info["onnx_available"],
            "available": False,
            "runtime": None,
            "classifier_loaded": False,
            "segmenter_loaded": False,
            "load_errors": safe_load_errors,
            "provenance": engine.provenance,
            "model_info": None,
            "genuine_evaluation_metrics_available": False,
            "num_test_samples": None,
            "runtime_info": runtime_info,
            "status_message": (
                "No ML inference runtime is available in this environment. The classical "
                "detector remains fully operational. For production, export the trained "
                "checkpoints to ONNX (`python -m app.ml.export_onnx`, needs PyTorch locally) "
                "and ship the .onnx files; ONNX Runtime CPU then serves them without PyTorch."
            ),
        }

    is_real = engine.provenance == "ML_REAL_ZENODO_TRAINED"
    metrics = engine.get_evaluation_metrics()
    on_onnx = engine.runtime == RUNTIME_ONNX_CPU
    return {
        "torch_available": TORCH_AVAILABLE,
        "onnx_available": runtime_info["onnx_available"],
        "available": True,
        "runtime": engine.runtime,
        "classifier_loaded": engine.classifier_loaded,
        "segmenter_loaded": engine.segmenter_loaded,
        "load_errors": safe_load_errors,
        "checkpoint_metadata": engine.checkpoint_metadata,
        "checkpoint_checksums": engine.checkpoint_checksums,
        "training_history": engine.training_history,
        "provenance": engine.provenance,
        "model_info": engine.get_model_info(),
        "genuine_evaluation_metrics_available": metrics["metrics_available"],
        "num_test_samples": metrics["num_evaluated_samples"],
        "runtime_info": runtime_info,
        "status_message": (
            (
                "The active segmenter checkpoint was trained on the real Zenodo Sentinel-1 SAR Oil "
                "Spill Dataset (see docs/DATASET_SETUP.md) and has been explicitly promoted for "
                "inference (see app/ml/promote.py). See model_info.limitations and the evaluation "
                "report for test-set metrics before relying on this for a new deployment."
            ) if is_real else (
                "Checkpoints load and real inference genuinely executes, but they were "
                "not trained on real Sentinel-1 SAR data and do not reliably detect oil spills. "
                "See app/ml/README_ML_STATUS.md for the full technical explanation, and "
                "docs/DATASET_SETUP.md + `python -m app.ml.train` to train a real-data model. The "
                "classical detector is the operational default for this reason."
            )
        ) + (
            " Inference runs on ONNX Runtime CPU; PyTorch is not required to serve these models."
            if on_onnx else
            " Inference runs on PyTorch in this environment."
        ),
    }


@app.get("/api/ml/training-history")
def get_ml_training_history(component: Optional[str] = Query(None)):
    """Real training history for the ML Training page's chart - see
    `MLDetectorEngine.get_training_history_summary()` for the full honesty
    contract (never fabricates an epoch/loss/metric; reads the relevant
    file fresh off disk on every call). Supports optional `?component=classifier`
    or `?component=segmenter`. Mirrors `/api/ml/status`'s torch-unavailable
    handling above rather than duplicating a different shape for that case."""
    from app.ml.detector import get_ml_engine
    engine = get_ml_engine()
    if not engine.available:
        return {
            "available": False,
            "provenance": "ML_UNAVAILABLE",
            "model_component": None,
            "source_file": None,
            "metric_name": None,
            "epochs": [],
            "best_epoch": None,
            "total_epochs": 0,
            "reason": (
                "No ML inference runtime is available in this environment (neither the ONNX "
                "Runtime CPU path nor PyTorch loaded a checkpoint), so training history cannot "
                "be attributed to an active model."
            ),
        }
    return engine.get_training_history_summary(component=component)


@app.get("/api/ml/metrics")
def get_ml_metrics():
    """Genuine held-out evaluation metrics for the ML Training page - see
    `MLDetectorEngine.get_evaluation_metrics()` for the full honesty
    contract (never returns a fabricated or synthetic-run number labelled
    as a real evaluation result). Mirrors `/api/ml/status`'s
    torch-unavailable handling above rather than duplicating a different
    shape for that case."""
    from app.ml.detector import get_ml_engine
    engine = get_ml_engine()
    if not engine.available:
        return {
            "metrics_available": False,
            "provenance": "ML_UNAVAILABLE",
            "reason": (
                "No ML inference runtime is available in this environment (neither the ONNX "
                "Runtime CPU path nor PyTorch loaded a checkpoint), so no genuine evaluation "
                "metrics can be attributed to an active model."
            ),
            "precision": None, "recall": None, "f1": None, "iou": None, "dice": None,
            "pixel_accuracy": None,
            "evaluation_dataset": None,
            "evaluation_split": None,
            "evaluation_date": None,
            "num_evaluated_samples": None,
            "per_category": None,
            "caveats": None,
        }
    return engine.get_evaluation_metrics()


@app.get("/api/ml/dataset-status")
def get_ml_dataset_status(refresh: bool = False):
    """Real, local-filesystem-only status of the (optional, never
    auto-downloaded) Zenodo Sentinel-1 SAR Oil Spill Dataset - backs the ML
    Training page's Dataset Status section. See
    `app.ml.dataset.get_dataset_status()` for the four-state honesty
    contract (not_configured / missing / incomplete / validated), Part
    I/II/III detection, and why this is entirely independent of whether a
    model has actually been trained (see `/api/ml/status` for that).

    Reuses `discover_pairs()`/`validate_pairs()` - the same dataset.py
    functions `build_manifests()` and the `inspect`/`build-manifests` CLI
    commands already use - and never depends on torch, so this works even
    in an environment without ML dependencies installed.

    This scan opens and shape-validates every TIFF pair under DATASET_ROOT,
    which is slow on the real (~90GB) dataset. To avoid re-running that
    scan on every single ML Training page load, the result is served from a
    short-lived in-memory cache (see
    `app.ml.dataset.get_dataset_status_cached`, TTL configured via
    `DATASET_STATUS_CACHE_TTL_SECONDS`) unless `?refresh=true` is passed -
    which is exactly what the page's "Refresh dataset status" button does
    to force an immediate rescan. This endpoint is deliberately independent
    of `/api/ml/status`, `/api/ml/training-history`, and `/api/ml/metrics`
    - the frontend fetches all four separately (never via a single
    Promise.all whose rejection would hide the other three's genuinely
    successful data), so a slow or failed dataset scan here can never take
    down the rest of the ML Training page."""
    from app.ml.dataset import get_dataset_status_cached
    raw = get_dataset_status_cached(force_refresh=refresh)
    sanitized = dict(raw)
    if sanitized.get("dataset_root"):
        sanitized["dataset_root"] = os.path.basename(os.path.normpath(str(sanitized["dataset_root"]))) or "[configured]"
    if sanitized.get("reason"):
        sanitized["reason"] = _sanitize_client_text(str(sanitized["reason"]))
    return sanitized


@app.get("/api/spill/{investigation_id}")
def get_spill(investigation_id: str, current_user: str = Depends(get_current_user)):
    inv = _require(investigation_id, current_user)
    return inv.to_dict()


MAX_DECISIONS_PER_CASE = 100  # anyone may add one while sign-in is off, and all are stored in the case's row


class CaseDecision(BaseModel):
    decision: Literal["OIL_CONFIRMED", "NOT_OIL", "MORE_CHECKS"]
    name: str = Field("", max_length=80)
    note: str = Field("", max_length=1000)

    @field_validator("name", "note")
    @classmethod
    def _plain_line(cls, text: str) -> str:
        # PostgreSQL cannot read a NUL back from JSON. The two joiners are needed to write Hindi and other scripts.
        return " ".join("".join(c for c in text if c.isprintable() or c.isspace() or c in "\u200c\u200d").split())


@app.post("/api/spill/{investigation_id}/decisions")
def record_decision(
    investigation_id: str, body: CaseDecision, request: Request, current_user: str = Depends(get_current_user),
):
    """Adds a person's decision to a case. It does not change what the software found."""
    inv = _require(investigation_id, current_user)
    signed_in = get_settings().auth_enabled
    if not signed_in and not body.name:
        raise HTTPException(422, "Enter your name.")
    entry = {
        "decision": body.decision,
        "name": current_user if signed_in else body.name,
        "name_verified": signed_in,
        "note": body.note,
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    for _ in range(5):  # someone else may save at the same moment: add this decision to theirs
        candidate, token = checkout_investigation_for_update(inv)
        if len(candidate.decisions) >= MAX_DECISIONS_PER_CASE:
            raise HTTPException(409, f"This case already has {MAX_DECISIONS_PER_CASE} decisions, the most it can hold.")
        candidate.decisions.insert(0, entry)
        outcome = commit_investigation_update(
            candidate.id, token, candidate, save_fn=lambda c: _persistence_db.save_investigation(c),
        )
        if not outcome.get("conflict"):
            break
    if not outcome["ok"]:
        return _build_update_failure_response(request, outcome, "the decision")
    return _apply_persistence_fields({"decisions": candidate.decisions}, outcome)


_DEEP_AUDIT_RATE_LOCK = None
_LAST_DEEP_AUDIT_AT: dict[str, float] = {}


def reset_audit_rate_limiter() -> None:
    """Test helper resetting per-operator deep audit cooldowns."""
    _LAST_DEEP_AUDIT_AT.clear()


@app.get("/api/artifacts/audit")
def audit_artifacts_endpoint(deep: bool = True, current_user: str = Depends(auth_module.require_operator)):
    """Operator-restricted explicit artifact store verification endpoint (F-06 / RB-06)."""
    global _DEEP_AUDIT_RATE_LOCK
    if _DEEP_AUDIT_RATE_LOCK is None:
        import threading as _th
        _DEEP_AUDIT_RATE_LOCK = _th.Lock()
    if deep:
        cooldown = get_settings().artifact_audit_deep_cooldown_seconds
        if cooldown > 0:
            now_pc = time.perf_counter()
            with _DEEP_AUDIT_RATE_LOCK:
                last_at = _LAST_DEEP_AUDIT_AT.get(current_user)
                if last_at is not None and (now_pc - last_at) < cooldown:
                    retry_after = max(1, int(cooldown - (now_pc - last_at) + 0.999))
                    raise HTTPException(
                        429,
                        f"Deep artifact audit rate-limited; retry after {retry_after}s.",
                        headers={"Retry-After": str(retry_after)},
                    )
                _LAST_DEEP_AUDIT_AT[current_user] = now_pc
    from app.persistence import artifacts as _artifacts
    return _artifacts.audit_artifacts(deep=deep)


@app.get("/api/spill/{investigation_id}/imagery/{kind}")
def get_spill_imagery(
    investigation_id: str,
    kind: str,
    request: Request,
    current_user: str = Depends(get_current_user),
):
    from app.persistence import artifacts as _artifacts
    import hashlib as _hashlib

    if kind not in _artifacts.IMAGERY_KINDS:
        raise HTTPException(400, "Invalid imagery kind; expected one of: original, processed, overlay.")
    inv = _require(investigation_id, current_user)
    png_bytes = _artifacts.resolve_investigation_imagery_bytes(inv, kind)
    if png_bytes is None:
        raise HTTPException(404, "SAR imagery artifact not found or unavailable.")

    etag_digest = _hashlib.sha256(png_bytes).hexdigest()
    etag_header = f'"{etag_digest}"'
    headers = {
        "ETag": etag_header,
        "Cache-Control": "private, no-cache",
        "Vary": "Authorization",
        "X-Content-Type-Options": "nosniff",
    }
    if_none_match = request.headers.get("if-none-match")
    if if_none_match:
        candidates = [tag.strip() for tag in if_none_match.split(",")]
        if "*" in candidates or any(c.lstrip("W/").strip() == etag_header for c in candidates):
            return Response(status_code=304, headers=headers)
    return Response(content=png_bytes, media_type="image/png", headers=headers)


@app.get("/api/spill/{investigation_id}/geometry")
def get_geometry(investigation_id: str, current_user: str = Depends(get_current_user)):
    inv = _require(investigation_id, current_user)
    return inv.satellite.get("geometry")


@app.get("/api/spill/{investigation_id}/hindcast")
def get_hindcast(investigation_id: str, current_user: str = Depends(get_current_user)):
    inv = _require(investigation_id, current_user)
    return {
        "backward_track": inv.drift["backward_track"],
        "observed": inv.drift["observed"],
        "probable_origin": inv.drift["probable_origin"],
        "origin_confidence": inv.drift["origin_confidence"],
    }


@app.get("/api/spill/{investigation_id}/forecast")
def get_forecast(investigation_id: str, current_user: str = Depends(get_current_user)):
    inv = _require(investigation_id, current_user)
    return {"forward_track": inv.drift["forward_track"]}


@app.get("/api/ais/candidates")
def get_ais_candidates(investigation_id: str, current_user: str = Depends(get_current_user)):
    inv = _require(investigation_id, current_user)
    return {"ais_summary": inv.ais_summary, "candidates": [c.to_dict() for c in inv.candidates]}


def _build_update_failure_response(request: Request | None, outcome: dict, op_label: str) -> JSONResponse:
    status_code = int(outcome.get("status_code") or 500)
    request_id = getattr(getattr(request, "state", None), "request_id", None)
    if outcome.get("not_found"):
        detail = "Investigation not found."
    elif outcome.get("conflict"):
        detail = (
            f"Concurrent update conflict while updating {op_label}; "
            "reload the investigation and retry."
        )
    elif get_settings().database_mandatory:
        detail = f"Mandatory persistence failed: {op_label} could not be saved to database."
    else:
        detail = f"Persistence failed: {op_label} could not be saved; previous state was preserved."
    content = {
        "detail": detail,
        "code": f"HTTP_{status_code}",
        "request_id": request_id,
        "persisted": False,
        "state_updated": False,
        "persistence_status": outcome.get("persistence_status"),
        "reason": outcome.get("reason"),
    }
    if outcome.get("persistence_mode") is not None:
        content["persistence_mode"] = outcome.get("persistence_mode")
    if outcome.get("conflict"):
        content["conflict"] = True
        content["base_version"] = outcome.get("base_version")
        content["current_version"] = outcome.get("current_version")
    return JSONResponse(status_code=status_code, content=content)


def _apply_persistence_fields(payload: dict, outcome: dict) -> dict:
    payload["persisted"] = bool(outcome.get("persisted"))
    payload["persistence_mode"] = outcome.get("persistence_mode")
    payload["persistence_status"] = outcome.get("persistence_status")
    if outcome.get("cache_reconciliation_incomplete"):
        payload["cache_reconciliation_incomplete"] = True
        payload["persistence_warning"] = (
            "Investigation committed to database, but in-memory cache reconciliation was incomplete."
        )
    elif not payload["persisted"] and outcome.get("persistence_mode") == "memory_only":
        payload["persistence_warning"] = (
            "Persistence is disabled (DATABASE_ENABLED=false); changes are stored in memory only."
        )
    return payload


def _no_origin_reason(inv) -> str:
    """Why there is no origin: the drift step records it (no slick, unknown location, no weather data)."""
    return next(iter(inv.drift.get("notes") or []), "No slick was detected in this investigation, so there is no estimated origin.")


@app.post("/api/ais/analyze")
def analyze_ais(
    investigation_id: str,
    request: Request,
    search_radius_km: float = Query(SEARCH_RADIUS_KM_DEFAULT, gt=0.0, le=2000.0),
    time_window_hours: float = Query(TIME_WINDOW_HOURS_DEFAULT, gt=0.0, le=720.0),
    current_user: str = Depends(get_current_user),
):
    """Re-run AIS filtering + scoring for an existing investigation with
    different radius/time-window parameters (used by the AIS analysis
    screen's filter controls)."""
    inv = _require(investigation_id, current_user)
    candidate, checkout_token = checkout_investigation_for_update(inv)
    origin = candidate.drift["probable_origin"]
    if origin is None:
        raise HTTPException(409, _no_origin_reason(inv))
    from datetime import datetime
    from app.ais.pipeline import SlickPath, match_ships
    from app.demo.scenario import build_demo_ais_fleet

    origin_time = datetime.fromisoformat(origin["timestamp"])
    observed = candidate.drift.get("observed") or {}
    detection_time = datetime.fromisoformat(observed["timestamp"]) if observed.get("timestamp") else None
    custom_ais_path = _get_user_ais_path(getattr(candidate, "owner", current_user))
    if candidate.mode == "custom_ais" and custom_ais_path:
        from app.ais.adapters import GenericCSVAISAdapter
        try:
            raw = GenericCSVAISAdapter().read(custom_ais_path)
        except ValueError as e:
            raise HTTPException(400, f"Could not re-analyze AIS traffic: {e}")
    elif (candidate.ais_summary or {}).get("ais_source") in ("USER_UPLOADED_CSV", "LIVE_AIS"):
        raise HTTPException(409, "The AIS data used for this investigation is no longer available, so it cannot be re-analyzed. Upload the AIS file again and start a new investigation.")
    elif candidate.mode == "real_satellite":
        raw = []  # synthetic vessels are never paired with a real scene
    else:
        raw = build_demo_ais_fleet(origin["lat"], origin["lon"], origin_time)

    match = match_ships(raw, SlickPath.from_drift(candidate.drift), search_radius_km, time_window_hours)
    # Centralized Attribution Safety Policy enforcement (Priority 5)
    from app.investigation.policy import evaluate_attribution_eligibility, is_real_ais_on_demo_scene
    sat_dict = candidate.satellite or {}
    geo_dict = sat_dict.get("geometry") or {}
    mask_px = geo_dict.get("area_px", 0)
    policy_eval = evaluate_attribution_eligibility(
        scene_classification=sat_dict.get("scene_classification"),
        mask_pixels=mask_px,
        observed_time=detection_time or origin_time,
        min_mask_area_px=get_settings().min_attribution_mask_px,
        ais_records=raw,
        ais_available=candidate.mode != "real_satellite",
        real_ais_on_demo_scene=is_real_ais_on_demo_scene(candidate.mode, (candidate.ais_summary or {}).get("ais_source")),
    )
    is_gated = not policy_eval.eligible or (sat_dict.get("attribution_gating") or {}).get("gated", False)
    if is_gated:
        candidates = []
    else:
        candidates = rank_candidates(
            match.trajectories,
            search_radius_km=search_radius_km, time_window_hours=time_window_hours,
            detection_time=detection_time,
        )

    # Update ONLY the detached candidate first; publish into `_STORE` only after
    # persistence succeeds (or explicitly in configured memory-only mode).
    candidate.candidates = candidates
    candidate.ais_summary["search_radius_km"] = search_radius_km
    candidate.ais_summary["time_window_hours"] = time_window_hours
    candidate.ais_summary["within_spatial_filter"] = len(match.in_place)
    candidate.ais_summary["within_final_filter"] = len(match.in_window)
    candidate.ais_summary["unique_vessels_in_window"] = len(match.trajectories)
    candidate.ais_summary["window_start"] = match.window_start.isoformat()
    candidate.ais_summary["window_end"] = match.window_end.isoformat()
    candidate.ais_summary["excluded_vessels"] = match.excluded

    try:
        outcome = commit_investigation_update(
            candidate.id,
            checkout_token,
            candidate,
            save_fn=lambda c: _persistence_db.save_investigation(c),
        )
    except ValueError as e:
        _log.exception("invalid_ais_candidate_state", extra={"investigation_id": candidate.id})
        raise HTTPException(500, f"Internal error preparing AIS re-analysis candidate: {e}")

    if not outcome["ok"]:
        if not outcome.get("conflict"):
            _log.error(
                "ais_reanalysis_persistence_failed",
                extra={"investigation_id": candidate.id, "reason": outcome.get("reason")},
            )
        return _build_update_failure_response(request, outcome, "AIS re-analysis")

    return _apply_persistence_fields(
        {
            "search_radius_km": search_radius_km,
            "time_window_hours": time_window_hours,
            "total_raw_records": len(raw),
            "cleaned_records": match.cleaned,
            "within_spatial_filter": len(match.in_place),
            "vessel_count": len(match.trajectories),
            "candidates": [c.to_dict() for c in candidates],
            "excluded_vessels": match.excluded,
        },
        outcome,
    )


@app.get("/api/vessels/ranking")
def get_vessel_ranking(investigation_id: str, current_user: str = Depends(get_current_user)):
    inv = _require(investigation_id, current_user)
    return [c.to_dict() for c in inv.candidates]


@app.get("/api/vessels/profiles")
@app.get("/api/routes/vessels")
def get_vessel_profiles():
    """List available vessel categories with their hydrodynamic & fuel specifications."""
    from app.routing.vessel_specs import list_vessel_profiles
    from app.routing.models import VesselProfileResponse
    return [VesselProfileResponse(**p.to_dict()) for p in list_vessel_profiles()]


@app.get("/api/vessels/{mmsi}")
def get_vessel(mmsi: str, investigation_id: str, current_user: str = Depends(get_current_user)):
    inv = _require(investigation_id, current_user)
    for c in inv.candidates:
        if c.mmsi == mmsi:
            return c.to_dict()
    raise HTTPException(404, "Vessel not found in this investigation")


@app.post("/api/attribution/analyze")
def attribution_analyze(
    investigation_id: str,
    request: Request,
    weights: dict | None = None,
    current_user: str = Depends(get_current_user),
):
    """Re-score the current candidate vessels using custom component
    weights (spatial_proximity, temporal_correlation, trajectory_consistency,
    heading_consistency, behavioural_anomalies, ais_continuity). Missing
    keys fall back to the default weight for that component; weights that
    don't sum to 100 are proportionally normalized so the score stays on a
    0-100 scale. Persists the re-scored ranking onto the investigation via a
    detached candidate before publishing to `_STORE`, matching `/api/ais/analyze`."""
    inv = _require(investigation_id, current_user)
    if not weights:
        return [c.to_dict() for c in inv.candidates]

    if inv.drift.get("probable_origin") is None:
        raise HTTPException(409, _no_origin_reason(inv))

    unknown = set(weights) - set(DEFAULT_WEIGHTS)
    if unknown:
        raise HTTPException(400, f"Unknown weight component(s): {sorted(unknown)}. Valid components: {sorted(DEFAULT_WEIGHTS)}")
    for k, v in weights.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
            raise HTTPException(400, f"Weight for '{k}' must be a finite non-negative number, got {v!r}")

    merged = {**DEFAULT_WEIGHTS, **weights}
    total = sum(merged.values())
    if total <= 0:
        raise HTTPException(400, "At least one weight must be greater than zero.")
    normalized = {k: (v / total) * 100 for k, v in merged.items()}

    candidate, checkout_token = checkout_investigation_for_update(inv)
    origin = candidate.drift["probable_origin"]
    if origin is None:
        raise HTTPException(409, _no_origin_reason(inv))

    from datetime import datetime
    from app.ais.pipeline import SlickPath, match_ships
    from app.demo.scenario import build_demo_ais_fleet

    origin_time = datetime.fromisoformat(origin["timestamp"])
    observed = candidate.drift.get("observed") or {}
    detection_time = datetime.fromisoformat(observed["timestamp"]) if observed.get("timestamp") else None
    ais_summary = candidate.ais_summary or {}
    radius = ais_summary.get("search_radius_km", SEARCH_RADIUS_KM_DEFAULT)
    window_hours = ais_summary.get("time_window_hours", TIME_WINDOW_HOURS_DEFAULT)

    custom_ais_path = _get_user_ais_path(getattr(candidate, "owner", current_user))
    if candidate.mode == "custom_ais" and custom_ais_path:
        from app.ais.adapters import GenericCSVAISAdapter
        try:
            raw = GenericCSVAISAdapter().read(custom_ais_path)
        except ValueError as e:
            raise HTTPException(400, f"Could not re-analyze AIS traffic: {e}")
    elif (candidate.ais_summary or {}).get("ais_source") in ("USER_UPLOADED_CSV", "LIVE_AIS"):
        raise HTTPException(409, "The AIS data used for this investigation is no longer available, so it cannot be re-analyzed. Upload the AIS file again and start a new investigation.")
    elif candidate.mode == "real_satellite":
        raw = []  # synthetic vessels are never paired with a real scene
    else:
        raw = build_demo_ais_fleet(origin["lat"], origin["lon"], origin_time)

    match = match_ships(raw, SlickPath.from_drift(candidate.drift), radius, window_hours)

    # Attribution Safety Gating check (Centralized Attribution Policy enforcement)
    from app.investigation.policy import evaluate_attribution_eligibility, is_real_ais_on_demo_scene
    sat_dict = candidate.satellite or {}
    geo_dict = sat_dict.get("geometry") or {}
    mask_px = geo_dict.get("area_px", 0)
    policy_eval = evaluate_attribution_eligibility(
        scene_classification=sat_dict.get("scene_classification"),
        mask_pixels=mask_px,
        observed_time=detection_time or origin_time,
        min_mask_area_px=get_settings().min_attribution_mask_px,
        ais_records=raw,
        ais_available=candidate.mode != "real_satellite",
        real_ais_on_demo_scene=is_real_ais_on_demo_scene(candidate.mode, (candidate.ais_summary or {}).get("ais_source")),
    )
    is_gated = not policy_eval.eligible or (sat_dict.get("attribution_gating") or {}).get("gated", False)
    if is_gated:
        candidate.candidates = []
        try:
            outcome = commit_investigation_update(
                candidate.id,
                checkout_token,
                candidate,
                save_fn=lambda c: _persistence_db.save_investigation(c),
            )
        except ValueError as e:
            _log.exception("invalid_gated_attribution_candidate_state", extra={"investigation_id": candidate.id})
            raise HTTPException(500, f"Internal error preparing gated attribution candidate: {e}")

        if not outcome["ok"]:
            if not outcome.get("conflict"):
                _log.error(
                    "attribution_gated_persistence_failed",
                    extra={"investigation_id": candidate.id, "reason": outcome.get("reason")},
                )
            return _build_update_failure_response(request, outcome, "gated attribution")

        return _apply_persistence_fields(
            {
                "weights_used": normalized,
                "candidates": [],
                "gated": True,
                "attribution_status": policy_eval.status,
                "reason": policy_eval.reason,
                "evidence_provenance": policy_eval.evidence_provenance,
            },
            outcome,
        )

    candidates = rank_candidates(
        match.trajectories,
        search_radius_km=radius, time_window_hours=window_hours,
        weights=normalized,
        detection_time=detection_time,
    )
    candidate.candidates = candidates
    try:
        outcome = commit_investigation_update(
            candidate.id,
            checkout_token,
            candidate,
            save_fn=lambda c: _persistence_db.save_investigation(c),
        )
    except ValueError as e:
        _log.exception("invalid_attribution_candidate_state", extra={"investigation_id": candidate.id})
        raise HTTPException(500, f"Internal error preparing attribution candidate: {e}")

    if not outcome["ok"]:
        if not outcome.get("conflict"):
            _log.error(
                "attribution_reanalysis_persistence_failed",
                extra={"investigation_id": candidate.id, "reason": outcome.get("reason")},
            )
        return _build_update_failure_response(request, outcome, "attribution candidates")

    return _apply_persistence_fields(
        {"weights_used": normalized, "candidates": [c.to_dict() for c in candidates]},
        outcome,
    )


@app.get("/api/report/{investigation_id}")
def get_report(investigation_id: str, fmt: str = Query("markdown", pattern="^(markdown|pdf|csv)$"), current_user: str = Depends(get_current_user)):
    inv = _require(investigation_id, current_user)
    if fmt == "markdown":
        return {"markdown": generate_markdown_report(inv)}
    if fmt == "csv":
        return Response(
            content=generate_csv_report(inv), media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename=investigation_report_{investigation_id}.csv"},
        )
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf")
    tmp_path = tmp.name
    tmp.close()
    try:
        generate_pdf_report(inv, tmp_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return FileResponse(
        tmp_path,
        media_type="application/pdf",
        filename=f"investigation_report_{investigation_id}.pdf",
        background=BackgroundTask(os.unlink, tmp_path),
    )


@app.get("/api/export/{investigation_id}/vessels.csv")
def export_vessels_csv(investigation_id: str, current_user: str = Depends(get_current_user)):
    """CSV vessel ranking export - uses the actual investigation's scored
    candidates, same data the Ranking tab renders."""
    import csv
    import io
    inv = _require(investigation_id, current_user)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["rank", "mmsi", "vessel_name", "vessel_type", "imo", "final_score",
                      "min_distance_km", "time_delta_hours", "closest_approach_time"])
    for i, c in enumerate(inv.candidates, start=1):
        cd = c.to_dict()
        writer.writerow([i, csv_safe(cd["mmsi"]), csv_safe(cd["vessel_name"] or ""), csv_safe(cd["vessel_type"] or ""), csv_safe(cd["imo"] or ""),
                          cd["final_score"], cd["min_distance_km"], cd["time_delta_hours"], cd["closest_approach_time"]])
    return Response(
        content=buf.getvalue(), media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=vessel_ranking_{investigation_id}.csv"},
    )


@app.get("/api/export/{investigation_id}/spill_polygon.geojson")
def export_spill_geojson(investigation_id: str, current_user: str = Depends(get_current_user)):
    """GeoJSON of the detected spill, every patch of it - uses the actual measured
    boundary from characterize_slick(), not a fabricated shape."""
    from app.routing.spill_provider import slick_outlines
    inv = _require(investigation_id, current_user)
    geo = inv.satellite.get("geometry")
    outlines = slick_outlines(geo)
    if geo and not outlines:
        raise HTTPException(409, "The scene's location is unknown, so the slick has no map outline to export.")
    if not geo:
        raise HTTPException(409, "No slick geometry available for this investigation - nothing was detected in this scene.")
    rings = [[[lon, lat] for lat, lon in outline] for outline in outlines]
    for ring in rings:
        if ring[0] != ring[-1]:
            ring.append(ring[0])
    return {
        "type": "FeatureCollection",
        "features": [{
            "type": "Feature",
            "properties": {
                "investigation_id": investigation_id,
                "area_km2": geo["area_km2"],
                "confidence": geo["confidence"],
                "centroid_lat": geo["centroid_lat"],
                "centroid_lon": geo["centroid_lon"],
            },
            "geometry": {"type": "Polygon", "coordinates": rings} if len(rings) == 1 else
                        {"type": "MultiPolygon", "coordinates": [[ring] for ring in rings]},
        }],
    }


@app.get("/api/export/{investigation_id}/vessel_tracks.geojson")
def export_vessel_tracks_geojson(investigation_id: str, current_user: str = Depends(get_current_user)):
    """GeoJSON of ranked candidate vessels' actual reconstructed AIS
    trajectories - uses the same trajectory_points already computed for the
    map/evidence drawer."""
    inv = _require(investigation_id, current_user)
    features = []
    for i, c in enumerate(inv.candidates, start=1):
        cd = c.to_dict()
        if not cd["trajectory_points"]:
            continue
        coords = [[p["lon"], p["lat"]] for p in cd["trajectory_points"]]
        features.append({
            "type": "Feature",
            "properties": {
                "rank": i, "mmsi": cd["mmsi"], "vessel_name": cd["vessel_name"],
                "final_score": cd["final_score"],
            },
            "geometry": {"type": "LineString", "coordinates": coords},
        })
    return {"type": "FeatureCollection", "features": features}


def _require(investigation_id: str, current_user: str = "anonymous"):
    inv = get_investigation(investigation_id)
    if not inv:
        raise HTTPException(404, "Investigation not found")
    check_ownership(getattr(inv, "owner", None), current_user)
    return inv


# -----------------------------------------------------------------------------
# Spill-Aware Maritime Route Optimization & Fuel Intelligence Endpoints
# -----------------------------------------------------------------------------
from app.routing.models import (
    RoutePlanRequest,
    RoutePlanResponse,
    SpillAvoidanceZone,
)
from app.routing.ports import list_ports
from app.routing.spill_provider import (
    HAZARD_CONFIRMED_OIL, HAZARD_PRECAUTIONARY, HazardDataUnavailable, classify_navigation_hazard, resolve_active_spill_zones,
)
from app.routing.avoidance_engine import NoSeaRoute, plan_maritime_route


@app.exception_handler(HazardDataUnavailable)
def _hazards_unavailable(_request, _exc):
    return JSONResponse({"detail": "The saved slicks could not be checked, so no hazard information is shown. Please try again."}, status_code=503)


@app.get("/api/routes/ports")
def get_route_ports():
    """List preset major maritime ports and strategic routing waypoints."""
    return [p.to_dict() for p in list_ports()]


@app.get("/api/routes/spills", response_model=list[SpillAvoidanceZone])
def get_active_spills(
    investigation_id: str | None = None,
    current_user: str = Depends(get_current_user),
):
    """Retrieve active oil slick polygons available for navigational hazard avoidance."""
    owner_filter = current_user if get_settings().auth_enabled else None
    if investigation_id:
        _require(investigation_id, current_user)
    return resolve_active_spill_zones(investigation_id=investigation_id, owner=owner_filter)


@app.post("/api/routes/plan", response_model=RoutePlanResponse)
def plan_route(req: RoutePlanRequest, request: Request, current_user: str = Depends(get_current_user)):
    """
    Plan a maritime voyage between origin and destination:
    - Calculates baseline shortest navigable route.
    - Evaluates oil slick collision hazards against active spills with safety buffer.
    - Generates optimal avoidance detour around slick polygons if hazard detected.
    - Calculates hydrodynamic propulsion power, SFOC fuel consumption, bunker costs, and CO2.
    """
    _ROUTE_PLAN_RATE_LIMITER.check(_limit_key(request, current_user), "route planning")
    owner_filter = current_user if get_settings().auth_enabled else None
    spill_zones = []
    if req.custom_spill_polygons:
        for idx, poly in enumerate(req.custom_spill_polygons):
            if len(poly) >= 3:
                spill_zones.append(
                    SpillAvoidanceZone(
                        id=f"custom_spill_{idx+1}",
                        name=f"Custom Slick Zone {idx+1}",
                        polygon_latlon=poly,
                        buffer_nm=req.spill_buffer_nm,
                        active=True,
                    )
                )
    else:
        if req.investigation_id:
            _require(req.investigation_id, current_user)
        # Resolve active spills from requested investigation, orchestrator, persistence, or demo
        resolved = resolve_active_spill_zones(
            investigation_id=req.investigation_id,
            owner=owner_filter,
        )
        if req.active_spill_ids:
            allowed_ids = set(req.active_spill_ids)
            # Choosing a slick chooses all its patches.
            spill_zones = [sz for sz in resolved if sz.id in allowed_ids or sz.id.split("_patch")[0] in allowed_ids]
        else:
            spill_zones = resolved

        # Update buffer on resolved zones
        for sz in spill_zones:
            sz.buffer_nm = req.spill_buffer_nm

    try:
        return plan_maritime_route(
            origin=req.origin,
            destination=req.destination,
            vessel_type=req.vessel_type,
            custom_speed_knots=req.custom_speed_knots,
            current_fuel_mt=req.current_fuel_mt,
            spill_buffer_nm=req.spill_buffer_nm,
            avoid_spills=req.avoid_spills,
            spill_zones=spill_zones,
            bunker_price_usd_per_mt=req.bunker_price_usd_per_mt,
        )
    except NoSeaRoute as e:
        raise HTTPException(422, str(e))


@app.post("/api/routes/compare")
def compare_routes(req: RoutePlanRequest, request: Request, current_user: str = Depends(get_current_user)):
    """Convenience endpoint returning the route comparison metrics between baseline and avoidance paths."""
    res = plan_route(req, request=request, current_user=current_user)
    return {
        "origin": res.origin.model_dump(),
        "destination": res.destination.model_dump(),
        "recommended_route_type": res.recommended_route_type,
        "comparison": res.comparison.model_dump() if res.comparison else None,
        "baseline_summary": res.baseline_route.model_dump(),
        "spill_avoiding_summary": res.spill_avoiding_route.model_dump() if res.spill_avoiding_route else None,
        "disclaimer": res.disclaimer,
    }

