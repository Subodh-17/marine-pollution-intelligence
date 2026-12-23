"""Isolation invariants for production vs staging Vercel CSP and Render blueprints."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "configure_staging_csp.py"
_SPEC = importlib.util.spec_from_file_location("configure_staging_csp", SCRIPT_PATH)
assert _SPEC and _SPEC.loader
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)


def _get_csp(path: Path) -> str:
    cfg = json.loads(path.read_text(encoding="utf-8"))
    for rule in cfg["headers"]:
        for hdr in rule["headers"]:
            if hdr["key"].lower() == "content-security-policy":
                return hdr["value"]
    raise AssertionError(f"No CSP header found in {path}")


def test_production_and_staging_csp_strictly_isolated():
    prod_csp = _get_csp(REPO_ROOT / "vercel.json")
    fe_prod_csp = _get_csp(REPO_ROOT / "frontend" / "vercel.json")
    stg_csp = _get_csp(REPO_ROOT / "vercel.staging.json")

    assert prod_csp == fe_prod_csp
    assert "https://marine-pollution-intelligence-api.onrender.com" in prod_csp
    assert "marine-pollution-intelligence-api-staging" not in prod_csp

    assert "https://marine-pollution-intelligence-api-staging.onrender.com" in stg_csp
    assert "https://marine-pollution-intelligence-api.onrender.com" not in stg_csp
    assert "https://*.onrender.com" not in stg_csp
    assert "localhost" not in stg_csp


@pytest.mark.parametrize(
    "bad_origin",
    [
        "https://marine-pollution-intelligence-api.onrender.com",
        "http://staging.example.com",
        "https://localhost:8000",
        "https://127.0.0.1:8000",
        "https://*.onrender.com",
        "https://staging.example.com/api",
    ],
)
def test_staging_csp_script_rejects_unsafe_origins(bad_origin):
    with pytest.raises(ValueError):
        _MOD.validate_staging_origin(bad_origin)


def test_render_staging_blueprint_isolates_from_production():
    txt = (REPO_ROOT / "render.staging.yaml").read_text(encoding="utf-8")
    assert "name: marine-pollution-intelligence-api-staging" in txt
    assert "plan: starter" in txt
    assert "CORS_ALLOWED_ORIGINS\n        value: https://marine-pollution-intelligence-staging.vercel.app" in txt
    assert "marine-pollution-intelligence-sih.vercel.app" not in txt
    assert "postgresql://" not in txt
    assert "AUTH_ENABLED\n        value: \"true\"" in txt
    assert "AUTH_ALLOW_REGISTRATION\n        value: \"false\"" in txt
    assert "MAX_CONCURRENT_INFERENCE\n        value: \"1\"" in txt
