"""Regression tests for the production remediation: access control, request limits, readiness and exports."""
import csv
import io
import re
import time

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app
from app.persistence import db as pdb

SECRET = "remediation-test-secret-key-32-bytes-long"

# Everything that may answer without signing in when AUTH_ENABLED=true. Adding a route here is a security decision.
PUBLIC_ROUTES = {
    "/health", "/api/health", "/ready", "/api/config",
    "/api/auth/login", "/api/auth/register",
    "/api/ml/status", "/api/ml/training-history", "/api/ml/metrics", "/api/ml/dataset-status",
    "/api/satellite/samples", "/api/vessels/profiles", "/api/routes/vessels", "/api/routes/ports",
}


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", SECRET)
    get_settings.cache_clear()


def _api_operations():
    return sorted(
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        for method in operations
    )


@pytest.mark.parametrize("method,path", _api_operations())
def test_every_route_needs_a_sign_in_unless_listed_as_public(auth_on, method, path):
    # Required query values, so that a missing one cannot hide a missing sign-in check behind a 422.
    params = {"investigation_id": "x"}
    files = {"file": ("a.csv", b"x")} if path.endswith("/upload") else None
    response = TestClient(app).request(method, re.sub(r"\{\w+\}", "x", path), params=params, files=files)
    if path in PUBLIC_ROUTES:
        assert response.status_code != 401 or path == "/api/auth/login"
    else:
        assert response.status_code == 401, f"{method} {path} answered {response.status_code} without a sign-in"


# --- request size -----------------------------------------------------------
def test_oversized_upload_is_refused_before_it_is_read(monkeypatch):
    monkeypatch.setenv("MAX_UPLOAD_SIZE_MB", "1")
    get_settings.cache_clear()
    sent = 0

    def body():
        nonlocal sent
        yield b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.csv"\r\n\r\n'
        for _ in range(40):
            sent += 1
            yield b"x" * (1024 * 1024)
        yield b"\r\n--b--\r\n"

    headers = {"Content-Type": "multipart/form-data; boundary=b"}
    # The declared length alone is enough to refuse it.
    declared = TestClient(app).post("/api/ais/upload", content=b"x", headers={**headers, "Content-Length": str(40 * 1024 * 1024)})
    assert declared.status_code == 413
    # Without a declared length, reading stops at the limit.
    from app.main import app as asgi_app
    import asyncio

    async def run():
        chunks, received, status = iter(body()), 0, []

        async def receive():
            nonlocal received
            chunk = next(chunks, None)
            received += len(chunk or b"")
            return {"type": "http.request", "body": chunk or b"", "more_body": chunk is not None}

        async def send(message):
            if message["type"] == "http.response.start":
                status.append(message["status"])

        await asgi_app({
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
            "path": "/api/ais/upload", "raw_path": b"/api/ais/upload", "query_string": b"", "root_path": "",
            "headers": [(b"content-type", b"multipart/form-data; boundary=b")],
            "client": ("127.0.0.1", 1), "server": ("testserver", 80),
        }, receive, send)
        return status, received

    status, received = asyncio.run(run())
    assert status == [413]
    assert received < 5 * 1024 * 1024


def test_large_json_body_is_refused():
    response = TestClient(app).post("/api/auth/login", json={"username": "a", "password": "x" * (2 * 1024 * 1024)})
    assert response.status_code == 413


def test_upload_just_under_the_limit_still_works(monkeypatch):
    monkeypatch.setenv("MAX_UPLOAD_SIZE_MB", "1")
    get_settings.cache_clear()
    assert TestClient(app).post("/api/ais/upload", files={"file": ("a.csv", b"x" * (1024 * 1024 - 1))}).status_code == 200


# --- settings ---------------------------------------------------------------
def test_documented_proxy_hops_setting_is_read(monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "3")
    get_settings.cache_clear()
    assert get_settings().trusted_proxy_hops == 3


def test_short_passwords_are_refused():
    from app import auth
    with pytest.raises(auth.AuthError):
        auth.create_user("short_pw_user", "abc1234")


@pytest.mark.parametrize("route", ["/api/spill/detect", "/api/jobs/investigation"])
@pytest.mark.parametrize("mode", ["real_satellite", "banana"])
def test_unknown_investigation_mode_is_refused(route, mode):
    assert TestClient(app).post(route, params={"mode": mode}).status_code == 422


@pytest.mark.parametrize("polygon", [[[18.0, 72.0]] * 501, [[18.0]] * 4, [[95.0, 72.0]] * 4])
def test_unreasonable_custom_route_areas_are_refused(polygon):
    port = {"lat": 18.94, "lon": 72.84}
    body = {"origin": port, "destination": {"lat": 9.96, "lon": 76.26}, "custom_spill_polygons": [polygon]}
    assert TestClient(app).post("/api/routes/plan", json=body).status_code == 422


# --- readiness --------------------------------------------------------------
def test_readiness_fails_with_503_when_a_mandatory_database_is_down(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_MANDATORY", "true")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "missing.db"))
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    client = TestClient(app)
    response = client.get("/ready")
    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"
    assert client.get("/health").status_code == 200  # still alive: a restart would not help


def test_readiness_does_not_show_where_the_database_is(monkeypatch):
    def unreachable():
        raise pdb.PersistenceError("PostgreSQL connection to 'postgresql://app_user:***@db-host-1/prod' failed")
    monkeypatch.setattr(pdb, "init_db", unreachable)
    database = TestClient(app).get("/ready").json()["checks"]["database"]
    assert database.startswith("error")
    assert "app_user" not in database and "db-host-1" not in database


def test_readiness_runs_the_demo_scene_only_once(monkeypatch):
    from app.satellite import synthetic
    calls, real = [], synthetic.generate_synthetic_sar_scene
    monkeypatch.setattr(synthetic, "generate_synthetic_sar_scene", lambda *a, **k: calls.append(1) or real(*a, **k))
    client = TestClient(app)
    client.get("/ready")
    client.get("/ready")
    assert len(calls) <= 1


# --- spreadsheet exports ----------------------------------------------------
def test_exports_never_start_a_cell_with_a_formula(monkeypatch):
    from app.investigation import orchestrator
    client = TestClient(app)
    investigation = client.post("/api/spill/detect", params={"mode": "demo"}).json()["id"]
    top = orchestrator.get_investigation(investigation).candidates[0]
    data = {**top.to_dict(), "vessel_name": '=HYPERLINK("http://x")', "vessel_type": "@SUM(1)"}
    monkeypatch.setattr(type(top), "to_dict", lambda self: data)
    for url in (f"/api/export/{investigation}/vessels.csv", f"/api/report/{investigation}?fmt=csv"):
        text = client.get(url).text
        assert "HYPERLINK" in text
        cells = [cell for row in csv.reader(io.StringIO(text)) for cell in row]
        assert not [cell for cell in cells if cell[:1] in ("=", "+", "-", "@")]


# --- database outage ---------------------------------------------------------
def test_a_database_outage_is_reported_and_the_server_recovers(monkeypatch):
    client = TestClient(app)

    def unreachable(*args, **kwargs):
        raise OSError("could not connect to host db.internal.example user=marine")

    with monkeypatch.context() as outage:
        outage.setattr(pdb, "_connect", unreachable)
        result = client.post("/api/spill/detect").json()
        assert result["persisted"] is False  # the page then shows "not persisted"
        job = client.post("/api/jobs/investigation").json()
        deadline = time.monotonic() + 30
        while job["status"] in ("queued", "running", "committing") and time.monotonic() < deadline:
            time.sleep(0.2)
            job = client.get(f"/api/jobs/{job['id']}").json()
        assert job["status"] == "failed" and "could not be saved" in job["error"]
        assert "db.internal" not in str(result) + str(job)
    assert client.post("/api/spill/detect").json()["persisted"] is True  # connected again, and no slot left taken
