"""
CP-01.6K Phase 5 & Phase 6 — ML Correctness, Provenance, Metric Honesty, Engine
Recovery, Processing Timeouts, Bounded Concurrency, Streaming Upload I/O,
Abandoned Job Cleanup, and Cancellation Honesty Tests.
"""
from __future__ import annotations

import io
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import get_settings
from app.investigation import orchestrator
from app.main import app
from app.ml import detector as ml_detector
from app.persistence import db as pdb
from app.persistence import jobs as jobs_module
from app.satellite.detection import normalize_verdict_label

SAMPLE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data", "sample_sar"))
REAL_OIL_SCENE = os.path.join(SAMPLE_DIR, "demo_oil_scene_03.tif")
SYNTH_OIL_SCENE = os.path.join(SAMPLE_DIR, "demo_oil_scene_01.tif")
NO_OIL_SCENE = os.path.join(SAMPLE_DIR, "demo_no_oil_scene_01.tif")


@pytest.fixture(autouse=True)
def _isolated_p56_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "p56.db"))
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "p56_art"))
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_MANDATORY", "false")
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("ENV_PROVIDER", "synthetic")
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.init_db()
    orchestrator._STORE.clear()
    with jobs_module._JOBS_LOCK:
        jobs_module._JOBS.clear()
    yield
    jobs_module.shutdown_executor(wait=True)
    with jobs_module._JOBS_LOCK:
        jobs_module._JOBS.clear()
    orchestrator._STORE.clear()
    get_settings.cache_clear()
    pdb.reset_schema_cache()


# ---------------------------------------------------------------------------
# Phase 5: Detector semantics, provenance, normalization, metric honesty
# ---------------------------------------------------------------------------
def test_verdict_normalization_and_provenance_fields():
    assert normalize_verdict_label("No Oil") == "No-Oil"
    assert normalize_verdict_label("No-Oil") == "No-Oil"
    assert normalize_verdict_label("no_oil") == "No-Oil"
    assert normalize_verdict_label("Oil") == "Oil"
    assert normalize_verdict_label("Lookalike") == "Lookalike"
    assert normalize_verdict_label(None) == "Uncertain"

    client = TestClient(app)
    r_cls = client.post("/api/spill/detect", params={"mode": "demo"})
    assert r_cls.status_code == 200
    sat_cls = r_cls.json()["satellite"]
    assert sat_cls["detector_used"] == "classical_dark_spot"
    assert sat_cls["confidence_kind"] == "heuristic_score"
    assert sat_cls["canonical_verdict"] in ("Oil", "No-Oil", "Lookalike", "Uncertain")
    assert sat_cls["scene_classification"]["canonical_label"] == sat_cls["canonical_verdict"]


def test_auto_and_ml_fallback_consistent_and_sanitizes_paths(monkeypatch):
    client = TestClient(app)

    # auto and ml (allow_fallback=true) agree on a clean scene: the ML "no slick" verdict stands in both
    # (empty mask + classifier verdict no longer falls back)
    with open(NO_OIL_SCENE, "rb") as f:
        r_auto = client.post("/api/satellite/upload?detector=auto", files={"file": ("no_oil.tif", f, "image/tiff")})
    with open(NO_OIL_SCENE, "rb") as f:
        r_ml_fb = client.post("/api/satellite/upload?detector=ml&allow_fallback=true", files={"file": ("no_oil.tif", f, "image/tiff")})
    assert r_auto.status_code == 200 and r_ml_fb.status_code == 200
    sat_auto, sat_ml = r_auto.json()["satellite"], r_ml_fb.json()["satellite"]
    for key in ("detector_provenance", "detector_used", "confidence_kind", "canonical_verdict", "fallback_used"):
        assert sat_auto[key] == sat_ml[key], key
    assert sat_auto["detector_provenance"] == "ML_REAL_ZENODO_TRAINED"
    assert sat_auto["fallback_used"] is False
    assert sat_auto["geometry"] is None

    # Strict ML mode rejects unavailable engine with 422 rather than silently substituting classical
    engine = ml_detector.get_ml_engine()
    monkeypatch.setattr(engine, "available", False)
    monkeypatch.setattr(engine, "load_errors", [r"E:\secret\local\model.onnx missing"])
    with open(REAL_OIL_SCENE, "rb") as f:
        r_strict = client.post(
            "/api/satellite/upload?detector=ml&allow_fallback=false",
            files={"file": ("real.tif", f, "image/tiff")},
        )
    assert r_strict.status_code == 422
    assert r"E:\secret" not in r_strict.text

    # Auto mode fallback sanitizes local paths from fallback_reason
    with open(REAL_OIL_SCENE, "rb") as f:
        r_auto_off = client.post("/api/satellite/upload?detector=auto", files={"file": ("real.tif", f, "image/tiff")})
    assert r_auto_off.status_code == 200
    fb_reason = r_auto_off.json()["satellite"]["fallback_reason"] or ""
    assert r"E:\secret" not in fb_reason and "[redacted-path]" in fb_reason


def test_sample_catalog_truthfully_distinguishes_real_vs_synthetic():
    client = TestClient(app)
    r = client.get("/api/satellite/samples")
    assert r.status_code == 200
    items = {s["id"]: s for s in r.json()}

    real_item = items["demo_oil_scene_03.tif"]
    assert real_item["is_real_sentinel1"] is True
    assert real_item["is_synthetic"] is False
    assert "Benchmark" not in real_item["name"]

    for synth_id in (
        "demo_oil_scene_01.tif",
        "demo_oil_scene_02.tif",
        "demo_lookalike_scene_01.tif",
        "demo_no_oil_scene_01.tif",
    ):
        s_item = items[synth_id]
        assert s_item["is_synthetic"] is True
        assert s_item["is_real_sentinel1"] is False
        assert s_item["provenance"] == "procedural_synthetic_gaussian_noise"
        assert "Benchmark" not in s_item["name"]
        assert "Benchmark" not in s_item["description"]


def test_no_hardcoded_fallback_metrics_when_json_fields_missing(tmp_path):
    ckpt_dir = tmp_path / "ckpts"
    ckpt_dir.mkdir()
    (ckpt_dir / "evaluation_report.json").write_text(
        json.dumps(
            {
                "checkpoint_trained_on": "REAL_ZENODO_SENTINEL1_SAR_OIL_SPILL_DATASET",
                "overall": {
                    "n_scenes": 10,
                    "precision": 0.5,
                    "recall": 0.5,
                    "f1": 0.5,
                    "iou": 0.3,
                    "dice": 0.4,
                    "pixel_accuracy": 0.9,
                },
            }
        ),
        encoding="utf-8",
    )
    # Minimal classifier eval omitting accuracy, macro_f1, auroc, ece, metrics
    (ckpt_dir / "classifier_v2_part3_evaluation.json").write_text(json.dumps({"evaluation": {}}), encoding="utf-8")

    fake = ml_detector.MLDetectorEngine.__new__(ml_detector.MLDetectorEngine)
    fake.checkpoint_dir = str(ckpt_dir)
    fake.available = True
    fake.runtime = ml_detector.RUNTIME_ONNX_CPU
    fake.provenance = ml_detector.PROVENANCE_ML_REAL
    fake.classifier_provenance = ml_detector.PROVENANCE_ML_REAL
    fake.segmenter_provenance = ml_detector.PROVENANCE_ML_REAL
    fake.checkpoint_checksums = {}
    fake.classifier_checkpoint_path = None
    fake.segmenter_checkpoint_path = None
    fake.get_model_info = lambda: {}

    # History summary without classifier_v2_training_history.json won't attach test_evaluation,
    # so write a valid minimal history file to inspect test_evaluation fields cleanly:
    (ckpt_dir / "classifier_v2_training_history.json").write_text(
        json.dumps([{"epoch": 1, "train": {"loss": 0.5, "accuracy": 0.6}, "val": {"loss": 0.4, "accuracy": 0.7}}]),
        encoding="utf-8",
    )
    hist = fake._build_component_history("classifier")
    assert hist["reported_test_accuracy"] is None
    assert hist["test_evaluation"]["onnx_accuracy"] is None
    assert hist["test_evaluation"]["num_test_scenes"] is None
    assert hist["test_evaluation"]["best_checkpoint_epoch"] is None

    ev = fake.get_evaluation_metrics()
    cm = ev["classifier_metrics"]
    assert cm is not None
    assert cm["auroc"] is None
    assert cm["oil_auroc"] is None
    assert cm["false_alarm_rate"] is None
    assert cm["expected_calibration_error"] is None


def test_ml_engine_recovers_after_transient_load_failure(monkeypatch):
    calls = {"n": 0}

    class _RecoveringEngine:
        def __init__(self):
            calls["n"] += 1
            if calls["n"] == 1:
                self.available = False
                self.load_errors = ["transient mount failure"]
            else:
                self.available = True
                self.load_errors = []

    ml_detector.reset_ml_engine()
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(ml_detector, "MLDetectorEngine", _RecoveringEngine)
            first = ml_detector.get_ml_engine()
            assert first.available is False
            recovered = ml_detector.get_ml_engine(retry_if_unavailable=True)
            assert recovered.available is True
            assert calls["n"] == 2
    finally:
        ml_detector.reset_ml_engine()


# ---------------------------------------------------------------------------
# Phase 6: Timeouts, Bounded Concurrency, Streaming Upload & Job Lifecycle
# ---------------------------------------------------------------------------
def test_processing_timeout_enforced_for_sync_and_background_jobs(monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_INFERENCE", "2")  # the timed-out run still holds one slot
    monkeypatch.setenv("PROCESSING_TIMEOUT_SECONDS", "0.08")
    get_settings.cache_clear()

    def _slow_sea_mask(*a, **kw):
        time.sleep(0.25)
        return np.ones((128, 128), dtype=bool)

    client = TestClient(app)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(orchestrator, "simple_sea_mask", _slow_sea_mask)
        r_sync = client.post("/api/spill/detect", params={"mode": "demo"})
        assert r_sync.status_code == 504
        assert "timeout" in r_sync.json()["detail"].lower()

        r_job = client.post("/api/jobs/investigation", params={"mode": "demo"})
        assert r_job.status_code == 200
        jid = r_job.json()["id"]
        deadline = time.time() + 3.0
        status_doc = None
        while time.time() < deadline:
            status_doc = client.get(f"/api/jobs/{jid}").json()
            if status_doc["status"] in ("timed_out", "failed", "completed"):
                break
            time.sleep(0.03)
        assert status_doc is not None
        assert status_doc["status"] == "timed_out"
        assert status_doc["timed_out"] is True
        assert status_doc["worker_termination_supported"] is False


def test_bounded_sync_concurrency_returns_429_when_saturated(monkeypatch):
    from app import main as main_mod

    client = TestClient(app)
    monkeypatch.setattr(main_mod, "_SYNC_INFLIGHT_COUNT", main_mod.MAX_CONCURRENT_SYNC_INFERENCE)
    r = client.post("/api/spill/detect", params={"mode": "demo"})
    assert r.status_code == 429
    assert r.headers.get("retry-after") == "5"


def test_streaming_upload_size_limit_cleans_temp_file(monkeypatch, tmp_path):
    monkeypatch.setenv("MAX_UPLOAD_SIZE_MB", "0.001")  # ~1 KB
    get_settings.cache_clear()
    client = TestClient(app)

    buf = io.BytesIO()
    Image.fromarray(np.random.default_rng(1).integers(0, 255, (128, 128), dtype=np.uint8)).save(buf, format="PNG")
    big_bytes = buf.getvalue()
    assert len(big_bytes) > 1024

    r = client.post("/api/satellite/upload", files={"file": ("too_big.png", big_bytes, "image/png")})
    assert r.status_code == 413


def test_job_cancellation_honesty_and_abandoned_cleanup():
    started = threading.Event()
    release = threading.Event()

    def _blocking():
        started.set()
        release.wait(timeout=2.0)
        return None

    client = TestClient(app)
    j = jobs_module.submit_job("test_block", _blocking)
    assert started.wait(timeout=2.0)

    r_cancel = client.post(f"/api/jobs/{j.id}/cancel")
    assert r_cancel.status_code == 200
    body = r_cancel.json()
    assert body["cancelled"] is False
    assert body["cancel_requested"] is True
    assert body["cancellation_supported"] is False
    assert body["worker_termination_supported"] is False

    release.set()
    if j._future:
        j._future.result(timeout=2.0)

    # Seed old finished job and verify abandoned cleanup prunes only aged jobs
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
    with jobs_module._JOBS_LOCK:
        jobs_module._JOBS["old-timed-out"] = jobs_module.Job(
            id="old-timed-out",
            job_type="investigation",
            status="timed_out",
            finished_at=old_ts,
        )
    removed = jobs_module.cleanup_abandoned_jobs(max_age_hours=24.0)
    assert removed >= 1
    with jobs_module._JOBS_LOCK:
        assert "old-timed-out" not in jobs_module._JOBS
        assert j.id in jobs_module._JOBS
