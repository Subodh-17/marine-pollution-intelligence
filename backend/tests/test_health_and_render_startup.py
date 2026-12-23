"""Regression tests for Render health probes, M14 startup isolation, and /ready DB checks."""

from __future__ import annotations

import pathlib
import sys

from app.config import get_settings
from app.main import app
from app.persistence import db as pdb
from fastapi.testclient import TestClient


def test_health_supports_get_and_head_without_ml_or_db(monkeypatch):
    def _boom(*_args, **_kwargs):
        raise AssertionError("/health must never call DB or ML initialization")

    monkeypatch.setattr(pdb, "init_db", _boom)
    import app.ml.detector as detector_mod

    monkeypatch.setattr(detector_mod, "get_ml_engine", _boom)

    client = TestClient(app)
    r_get = client.get("/health")
    assert r_get.status_code == 200
    body = r_get.json()
    assert body["status"] == "ok"
    assert "version" in body and "env" in body

    r_head = client.head("/health")
    assert r_head.status_code == 200
    assert r_head.content == b""

    r_api_get = client.get("/api/health")
    assert r_api_get.status_code == 200
    assert r_api_get.json() == {"status": "ok"}

    r_api_head = client.head("/api/health")
    assert r_api_head.status_code == 200
    assert r_api_head.content == b""


def test_auth_bootstrap_is_never_imported_by_app_main():
    # Ensure M14 bootstrap CLI stays decoupled from web-server startup even in a fresh process.
    import subprocess

    backend_dir = pathlib.Path(__file__).resolve().parents[1]
    source = (backend_dir / "app" / "main.py").read_text(encoding="utf-8")
    assert "auth_bootstrap" not in source
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, app.main; assert 'app.auth_bootstrap' not in sys.modules",
        ],
        cwd=str(backend_dir),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_ready_preserves_mandatory_database_failure_check(monkeypatch):
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_MANDATORY", "true")
    get_settings.cache_clear()

    def _fail_db(*_args, **_kwargs):
        raise pdb.PersistenceError("simulated db outage")

    monkeypatch.setattr(pdb, "init_db", _fail_db)
    client = TestClient(app)
    resp = client.get("/ready")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "not_ready"
    assert data["checks"]["database"].startswith("error:")
    assert data["checks"]["artifacts"]["status"] == "SKIPPED_DB_UNHEALTHY"
    get_settings.cache_clear()


def test_render_yaml_preserves_free_tier_safety_settings():
    repo_root = pathlib.Path(__file__).resolve().parents[2]
    render_yaml = (repo_root / "render.yaml").read_text(encoding="utf-8")
    assert "healthCheckPath: /health" in render_yaml
    assert "--host 0.0.0.0" in render_yaml
    assert "--port $PORT" in render_yaml
    assert "--workers 1" in render_yaml
    assert "key: MAX_CONCURRENT_INFERENCE" in render_yaml
    assert 'value: "1"' in render_yaml
