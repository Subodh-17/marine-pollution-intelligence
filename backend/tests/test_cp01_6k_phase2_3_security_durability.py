"""
CP-01.6K Phase 2 & Phase 3 — Production Auth, Owner Isolation, Security Headers,
CORS, API Limits, Path-Leak Scrubbing, and Durable Deployment Configuration Tests.
"""
from __future__ import annotations

import io
import json
import os
import pathlib
import sqlite3

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import auth as auth_module
from app.config import INSECURE_DEFAULT_AUTH_SECRET_KEY, get_settings
from app.investigation import orchestrator
from app.main import app
from app.persistence import db as pdb

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _isolated_p23_env(tmp_path, monkeypatch):
    db_file = tmp_path / "p23.db"
    art_dir = tmp_path / "p23_art"
    monkeypatch.setenv("DATABASE_PATH", str(db_file))
    monkeypatch.setenv("ARTIFACTS_DIR", str(art_dir))
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_MANDATORY", "false")
    monkeypatch.setenv("ENV_PROVIDER", "synthetic")
    monkeypatch.setenv("AUTH_ENABLED", "false")
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.init_db()
    orchestrator._STORE.clear()
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        orchestrator._INV_VERSIONS.clear()
    yield
    orchestrator._STORE.clear()
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        orchestrator._INV_VERSIONS.clear()
    get_settings.cache_clear()
    pdb.reset_schema_cache()


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("L", (48, 48), color=90).save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. Production authentication defaults, secret enforcement & seeding guards
# ---------------------------------------------------------------------------
def test_production_defaults_enable_auth_and_disable_registration(monkeypatch):
    monkeypatch.delenv("AUTH_ENABLED", raising=False)
    monkeypatch.delenv("AUTH_ALLOW_REGISTRATION", raising=False)
    monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)
    monkeypatch.setenv("APP_ENV", "production")
    get_settings.cache_clear()

    s = get_settings()
    assert s.auth_enabled is True
    assert s.auth_allow_registration is False
    assert all("localhost" not in o and "127.0.0.1" not in o for o in s.cors_allowed_origins)


def test_production_startup_refuses_missing_or_default_auth_secret(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", INSECURE_DEFAULT_AUTH_SECRET_KEY)
    get_settings.cache_clear()

    with pytest.raises(RuntimeError, match="AUTH_SECRET_KEY"):
        with TestClient(app):
            pass

    monkeypatch.setenv("AUTH_SECRET_KEY", "short")
    get_settings.cache_clear()
    with pytest.raises(RuntimeError, match="AUTH_SECRET_KEY"):
        with TestClient(app):
            pass


def test_production_never_seeds_demo_account_or_allows_unapproved_register(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", "prod-only-strong-random-key-0123456789")
    monkeypatch.delenv("AUTH_ALLOW_REGISTRATION", raising=False)
    get_settings.cache_clear()

    with TestClient(app) as client:
        # Registration disabled by default in production
        r_reg = client.post("/api/auth/register", json={"username": "attacker", "password": "password123"})
        assert r_reg.status_code == 403

        # Demo account MUST NOT be lazily seeded in production
        r_demo = client.post("/api/auth/login", json={"username": "demo", "password": "demo1234"})
        assert r_demo.status_code == 401


def test_auth_and_owner_isolation_across_reads_updates_uploads_reports_and_imagery(monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_ALLOW_REGISTRATION", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", "dev-isolated-strong-secret-0123456789")
    get_settings.cache_clear()

    # Seed legacy anonymous record before switching users to verify it stays blocked (404)
    legacy_anon = orchestrator.run_investigation(mode="demo", owner="anonymous")

    with TestClient(app) as client:
        # Anonymous requests must be rejected on protected routes
        assert client.get("/api/investigations").status_code == 401
        assert client.get(f"/api/spill/{legacy_anon.id}").status_code == 401
        assert client.get(f"/api/spill/{legacy_anon.id}/imagery/original").status_code == 401
        assert client.get(f"/api/report/{legacy_anon.id}").status_code == 401
        assert client.post("/api/ais/upload", files={"file": ("ais.csv", b"mmsi,lat,lon,timestamp\n", "text/csv")}).status_code == 401
        assert client.post("/api/satellite/upload", files={"file": ("scene.png", _png_bytes(), "image/png")}).status_code == 401

        tok_a = client.post("/api/auth/register", json={"username": "alice_sec", "password": "alice_password_1"}).json()["access_token"]
        tok_b = client.post("/api/auth/register", json={"username": "bob_sec", "password": "bob_password_1"}).json()["access_token"]
        h_a = {"Authorization": f"Bearer {tok_a}"}
        h_b = {"Authorization": f"Bearer {tok_b}"}

        # Neither Alice nor Bob may access legacy anonymous records (no silent ownership transfer)
        assert client.get(f"/api/spill/{legacy_anon.id}", headers=h_a).status_code == 404
        assert client.get(f"/api/spill/{legacy_anon.id}/imagery/original", headers=h_a).status_code == 404

        # Alice creates via upload and demo
        r_up = client.post(
            "/api/satellite/upload",
            files={"file": ("alice_sar.png", _png_bytes(), "image/png")},
            params={"detector": "classical"},
            headers=h_a,
        )
        assert r_up.status_code == 200, r_up.text
        inv_a_id = r_up.json()["id"]

        # Alice reads her own investigation, imagery, and report
        assert client.get(f"/api/spill/{inv_a_id}", headers=h_a).status_code == 200
        assert client.get(f"/api/spill/{inv_a_id}/imagery/original", headers=h_a).status_code == 200
        assert client.get(f"/api/report/{inv_a_id}", headers=h_a).status_code == 200

        # Bob is isolated from ALL of Alice's read/update/imagery/report routes
        assert client.get(f"/api/spill/{inv_a_id}", headers=h_b).status_code == 404
        assert client.get(f"/api/spill/{inv_a_id}/imagery/original", headers=h_b).status_code == 404
        assert client.get(f"/api/spill/{inv_a_id}/geometry", headers=h_b).status_code == 404
        assert client.get(f"/api/report/{inv_a_id}", headers=h_b).status_code == 404
        assert client.post(f"/api/ais/analyze?investigation_id={inv_a_id}&search_radius_km=40", headers=h_b).status_code == 404
        assert client.post(f"/api/attribution/analyze?investigation_id={inv_a_id}", json={"spatial_proximity": 50}, headers=h_b).status_code == 404
        assert client.get(f"/api/export/{inv_a_id}/vessels.csv", headers=h_b).status_code == 404
        assert inv_a_id not in [item["id"] for item in client.get("/api/investigations", headers=h_b).json()]

        # Non-operator users cannot run operator-only store audits
        assert client.get("/api/artifacts/audit", headers=h_a).status_code == 403


# ---------------------------------------------------------------------------
# 2. Security headers & CORS enforcement
# ---------------------------------------------------------------------------
def test_security_headers_on_normal_and_error_responses(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", "prod-headers-test-secret-0123456789")
    get_settings.cache_clear()

    with TestClient(app, base_url="https://testserver") as https_client:
        for resp in (
            https_client.get("/health"),
            https_client.get("/api/investigations"),  # 401 error response
            https_client.get("/api/investigations?limit=-1", headers={"Authorization": "Bearer bad"}),
        ):
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            assert hdrs.get("x-content-type-options") == "nosniff"
            assert hdrs.get("x-frame-options") == "DENY"
            assert hdrs.get("referrer-policy") == "strict-origin-when-cross-origin"
            assert "content-security-policy" in hdrs and "frame-ancestors 'none'" in hdrs["content-security-policy"]
            assert "permissions-policy" in hdrs
            assert "strict-transport-security" in hdrs

    with TestClient(app, base_url="http://testserver") as http_client:
        hdrs = {k.lower(): v for k, v in http_client.get("/health").headers.items()}
        assert "strict-transport-security" not in hdrs


def test_production_cors_rejects_localhost_and_evil_origins(monkeypatch):
    monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", "prod-cors-test-secret-0123456789")
    get_settings.cache_clear()

    with TestClient(app) as client:
        # Allowed production Vercel origin
        ok_resp = client.get("/health", headers={"Origin": "https://marine-pollution-intelligence-sih.vercel.app"})
        assert ok_resp.headers.get("access-control-allow-origin") == "https://marine-pollution-intelligence-sih.vercel.app"

        # Localhost MUST be rejected in production
        local_resp = client.get("/health", headers={"Origin": "http://localhost:5173"})
        assert "access-control-allow-origin" not in {k.lower() for k in local_resp.headers}

        # Unauthorized cross-origin preflight MUST be rejected
        evil_preflight = client.options(
            "/api/spill/detect",
            headers={"Origin": "https://attacker.example", "Access-Control-Request-Method": "POST"},
        )
        assert "access-control-allow-origin" not in {k.lower() for k in evil_preflight.headers}


# ---------------------------------------------------------------------------
# 3. API limits & server path disclosure scrubbing
# ---------------------------------------------------------------------------
def test_api_limits_malformed_input_and_no_server_path_leakage(tmp_path, monkeypatch):
    with TestClient(app) as client:
        # Negative and zero limits must be rejected cleanly with 422
        assert client.get("/api/investigations?limit=-1").status_code == 422
        assert client.get("/api/investigations?limit=0").status_code == 422
        assert client.get("/api/investigations?limit=101").status_code == 422
        assert client.get("/api/investigations?limit=10").status_code == 200

        # Non-existent dataset root under /api/ml/dataset-status must NOT leak full server path
        missing_dir = str(tmp_path / "secret_host_folder" / "zenodo_sar")
        monkeypatch.setenv("DATASET_ROOT", missing_dir)
        get_settings.cache_clear()
        from app.ml.dataset import clear_dataset_status_cache
        clear_dataset_status_cache()
        r_ds = client.get("/api/ml/dataset-status?refresh=true")
        assert r_ds.status_code == 200
        ds_body = r_ds.json()
        assert str(tmp_path) not in json.dumps(ds_body)

        # /api/ml/status must not leak local filesystem directories
        r_ml = client.get("/api/ml/status")
        assert r_ml.status_code == 200
        ml_text = json.dumps(r_ml.json())
        assert "E:\\" not in ml_text and "/var/" not in ml_text and "/Users/" not in ml_text

        # Sample failure must not echo raw filesystem path / internal traceback
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "app.main.run_investigation",
                lambda *a, **kw: (_ for _ in ()).throw(RuntimeError(f"failed reading {tmp_path}/hidden.tif")),
            )
            r_err = client.post("/api/satellite/sample")
            assert r_err.status_code == 422
            assert str(tmp_path) not in r_err.text
            assert "hidden.tif" not in r_err.text


# ---------------------------------------------------------------------------
# 4. Deployment & durability configuration invariants (render, vercel, deps)
# ---------------------------------------------------------------------------
def test_render_vercel_and_dependency_config_invariants():
    render_txt = (REPO_ROOT / "render.yaml").read_text(encoding="utf-8")
    assert "AUTH_ENABLED" in render_txt and 'value: "true"' in render_txt
    assert "AUTH_SECRET_KEY" in render_txt and "sync: false" in render_txt
    assert "AUTH_ALLOW_REGISTRATION" in render_txt
    assert "DATABASE_MANDATORY" in render_txt
    assert "DATABASE_PATH" in render_txt and "/var/data/app.db" in render_txt
    assert "ARTIFACTS_DIR" in render_txt and "/var/data/artifacts" in render_txt
    assert "mountPath: /var/data" in render_txt
    assert "--workers 1" in render_txt
    assert "PYTHON_VERSION" in render_txt and "3.11" in render_txt
    assert "localhost" not in render_txt and "127.0.0.1" not in render_txt
    assert "postgresql://" not in render_txt

    for vpath in (REPO_ROOT / "vercel.json", REPO_ROOT / "frontend" / "vercel.json"):
        vcfg = json.loads(vpath.read_text(encoding="utf-8"))
        global_rule = [h for h in vcfg["headers"] if h["source"] == "/(.*)"]
        assert len(global_rule) == 1
        keys = {hdr["key"].lower(): hdr["value"] for hdr in global_rule[0]["headers"]}
        assert "content-security-policy" in keys
        assert "tile.openstreetmap.org" in keys["content-security-policy"]
        assert keys.get("x-content-type-options") == "nosniff"
        assert keys.get("x-frame-options") == "DENY"
        assert "strict-transport-security" in keys
        assert "referrer-policy" in keys
        assert "permissions-policy" in keys

    runtime_reqs = (REPO_ROOT / "backend" / "requirements.txt").read_text(encoding="utf-8")
    dev_reqs = (REPO_ROOT / "backend" / "requirements-dev.txt").read_text(encoding="utf-8")
    assert "pytest" not in runtime_reqs
    assert "pytest" in dev_reqs
