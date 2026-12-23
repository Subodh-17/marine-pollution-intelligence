"""Adversarial hardening tests for PR #18 remediation (fix/release-10of10-hardening)."""

from __future__ import annotations

import asyncio
import types

import pytest
from app.config import get_settings
from app.main import app
from app.persistence import db as pdb
from app.persistence import jobs as jobs_module
from app.routing.models import RoutePlanRequest
from fastapi.testclient import TestClient
from pydantic import ValidationError


async def _raw_post(path: str, body: bytes, headers: list[tuple[bytes, bytes]]):
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    msgs = []

    async def send(msg):
        msgs.append(msg)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "server": ("127.0.0.1", 8000),
        "client": ("127.0.0.1", 12345),
    }
    await app(scope, receive, send)
    start = next(m for m in msgs if m["type"] == "http.response.start")
    out = b"".join(
        m.get("body", b"") for m in msgs if m["type"] == "http.response.body"
    )
    return start["status"], out


@pytest.mark.parametrize(
    "headers",
    [
        [(b"content-length", b"10"), (b"content-length", b"2000000")],
        [(b"content-length", b"2000000"), (b"content-length", b"10")],
        [(b"content-length", b"12abc")],
        [(b"content-length", b"-5")],
    ],
)
def test_conflicting_or_malformed_content_length_rejected_with_400(headers):
    status, body = asyncio.run(_raw_post("/api/routes/plan", b"{}", headers))
    assert status == 400
    assert b"Content-Length" in body


def test_trailing_slash_upload_uses_upload_limit_not_json_limit(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    get_settings.cache_clear()
    # 2 MiB exceeds 1 MiB JSON cap, but is well under the 50 MiB upload limit.
    # Should NOT be refused with "The request is too large." by RequestSizeLimitMiddleware.
    size = 2 * 1024 * 1024
    status, body = asyncio.run(
        _raw_post(
            "/api/satellite/upload/",
            b"x" * 16,
            [
                (b"content-length", str(size).encode()),
                (b"content-type", b"multipart/form-data; boundary=x"),
            ],
        )
    )
    assert status != 413
    assert b"The request is too large." not in body


def test_too_many_empty_custom_polygons_rejected():
    with pytest.raises(ValidationError, match="at most 50 custom areas"):
        RoutePlanRequest(
            origin={"lat": 18.9, "lon": 72.8},
            destination={"lat": 15.4, "lon": 73.8},
            custom_spill_polygons=[[] for _ in range(51)],
        )


def test_health_supports_get_and_head_without_ml_or_db(monkeypatch):
    def _boom(*_args, **_kwargs):
        raise AssertionError("/health must never call DB or ML initialization")

    monkeypatch.setattr(pdb, "init_db", _boom)
    import app.ml.detector as detector_mod

    monkeypatch.setattr(detector_mod, "get_ml_engine", _boom)

    client = TestClient(app)
    assert client.get("/health").status_code == 200
    r_head = client.head("/health")
    assert r_head.status_code == 200
    assert r_head.content == b""
    assert client.get("/api/health").status_code == 200
    r_api_head = client.head("/api/health")
    assert r_api_head.status_code == 200
    assert r_api_head.content == b""


def test_background_job_fails_when_persistence_fails_mid_run(monkeypatch):
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    get_settings.cache_clear()
    job = jobs_module.Job(
        id="job-db-down-check",
        job_type="investigation",
        status="queued",
        owner="anonymous",
        created_at="2026-12-23T00:00:00+00:00",
        updated_at="2026-12-23T00:00:00+00:00",
    )

    def _unpersisted():
        return types.SimpleNamespace(id="inv-unsaved", persisted=False)

    jobs_module._run(job, _unpersisted)
    assert job.status == "failed"
    assert "could not be saved" in (job.error or "")
