"""CP-01.6L Phase 6 & Phase 10 regression tests:
- Strict default `allow_fallback=False` when `detector="ml"` (422, no path leaks)
- Explicit `allow_fallback=true` overrides cleanly on `/api/satellite/upload` and `/api/satellite/sample`
- Adaptive fallback default (`allow_fallback=True`) for `detector="auto"` and explicit strict `allow_fallback=false`
- "No Oil" / "No-Oil" canonical verdict normalization & metric independence from test order
"""
from __future__ import annotations

import os
import pytest
import numpy as np
from fastapi.testclient import TestClient
from PIL import Image

from app.main import app
from app.ml import detector as detector_module
from app.ml import onnx_engine as onnx_engine_module
from app.satellite.detection import normalize_verdict_label

SAMPLE_DIR = os.path.join(os.path.dirname(__file__), "..", "data", "sample_sar")
OIL_SCENE = os.path.join(SAMPLE_DIR, "demo_oil_scene_01.tif")


def test_canonical_no_oil_verdict_normalization():
    assert normalize_verdict_label("No Oil") == "No-Oil"
    assert normalize_verdict_label("No-Oil") == "No-Oil"
    assert normalize_verdict_label("no_oil") == "No-Oil"
    assert normalize_verdict_label("Oil") == "Oil"
    assert normalize_verdict_label("Lookalike") == "Lookalike"


def test_detector_ml_strict_by_default_without_fallback_or_path_leaks(tmp_path, monkeypatch):
    client = TestClient(app)

    # Single-band upload with bare detector=ml MUST reject strictly (422) rather than falling back silently
    single_band = tmp_path / "single.png"
    Image.fromarray(np.full((64, 64), 140, dtype=np.uint8)).save(single_band)
    with open(single_band, "rb") as fh:
        r_single = client.post(
            "/api/satellite/upload?detector=ml",
            files={"file": ("single.png", fh, "image/png")},
        )
    assert r_single.status_code == 422
    assert "dual-polarization" in r_single.json()["detail"].lower()

    # With explicit allow_fallback=true, single-band falls back honestly
    with open(single_band, "rb") as fh:
        r_single_fb = client.post(
            "/api/satellite/upload?detector=ml&allow_fallback=true",
            files={"file": ("single.png", fh, "image/png")},
        )
    assert r_single_fb.status_code == 200
    assert r_single_fb.json()["satellite"]["detector_provenance"] == "CLASSICAL_DARK_SPOT_ML_FALLBACK"

    # When ML engine is unavailable with secret host path in load_errors:
    # - detector=ml (strict default) returns 422 with redacted path
    # - detector=auto falls back to classical cleanly
    # - detector=auto&allow_fallback=false returns 422
    engine = detector_module.get_ml_engine()
    monkeypatch.setattr(engine, "available", False)
    monkeypatch.setattr(engine, "load_errors", [r"Missing weights at C:\internal\secret_models\unet.onnx"])

    with open(OIL_SCENE, "rb") as fh:
        r_ml_strict = client.post(
            "/api/satellite/upload?detector=ml",
            files={"file": ("oil.tif", fh, "image/tiff")},
        )
    assert r_ml_strict.status_code == 422
    detail = r_ml_strict.json()["detail"]
    assert "secret_models" not in detail and r"C:\internal" not in detail

    with open(OIL_SCENE, "rb") as fh:
        r_auto_fb = client.post(
            "/api/satellite/upload?detector=auto",
            files={"file": ("oil.tif", fh, "image/tiff")},
        )
    assert r_auto_fb.status_code == 200
    assert r_auto_fb.json()["satellite"]["detector_provenance"] == "CLASSICAL_DARK_SPOT_ML_FALLBACK"

    with open(OIL_SCENE, "rb") as fh:
        r_auto_strict = client.post(
            "/api/satellite/upload?detector=auto&allow_fallback=false",
            files={"file": ("oil.tif", fh, "image/tiff")},
        )
    assert r_auto_strict.status_code == 422

    # /api/satellite/sample matches the same strict default for detector=ml
    r_sample_strict = client.post("/api/satellite/sample?sample_name=demo_oil_scene_01.tif&detector=ml")
    assert r_sample_strict.status_code == 422
    r_sample_fb = client.post("/api/satellite/sample?sample_name=demo_oil_scene_01.tif&detector=ml&allow_fallback=true")
    assert r_sample_fb.status_code == 200
    assert r_sample_fb.json()["satellite"]["detector_provenance"] == "CLASSICAL_DARK_SPOT_ML_FALLBACK"


def test_ml_metrics_available_remains_healthy_after_unavailable_simulation(monkeypatch):
    client = TestClient(app)
    # Simulate unavailability in-flight cleanly via reset
    detector_module.reset_ml_engine()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(detector_module, "TORCH_AVAILABLE", False)
        mp.setattr(onnx_engine_module, "ONNX_AVAILABLE", False)
        r_down = client.get("/api/ml/metrics")
        assert r_down.status_code == 200
        assert r_down.json()["metrics_available"] is False

    # After reset/recovery, subsequent check sees true metrics state cleanly
    detector_module.reset_ml_engine()
    r_up = client.get("/api/ml/metrics")
    assert r_up.status_code == 200
    assert isinstance(r_up.json()["metrics_available"], bool)
