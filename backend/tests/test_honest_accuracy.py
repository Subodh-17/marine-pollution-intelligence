"""Scores and accuracy must be described as what they are: measured on the whole app, not the model alone."""
import json
import os

import numpy as np
import pytest

from app.investigation.orchestrator import run_investigation
from app.ml.detector import CHECKPOINT_DIR, MLDetectorEngine, get_ml_engine
from app.reports.generator import generate_csv_report, generate_markdown_report

EVALUATION = os.path.join(CHECKPOINT_DIR, "full_pipeline_evaluation.json")


@pytest.fixture
def evaluation():
    with open(EVALUATION, encoding="utf-8") as f:
        return json.load(f)


def _detect(probabilities):
    """Run the real detector with the classifier's answer replaced."""
    engine = MLDetectorEngine()
    engine.calibrator = None
    engine._forward_classifier = lambda _x: np.array(
        [probabilities[label] for label in engine.class_labels], dtype=np.float32
    )
    scene = np.random.default_rng(0).uniform(0.1, 0.9, (256, 256)).astype(np.float32)
    return engine.detect(scene, scene)


def _probabilities(label, score):
    return {name: score if name == label else (1 - score) / 2 for name in ("Oil", "No-Oil", "Lookalike")}


def test_whole_app_figures_belong_to_the_shipped_model(evaluation):
    engine = get_ml_engine()
    assert evaluation["model_sha256"] == {k: engine.checkpoint_checksums[k] for k in ("classifier", "segmenter")}
    assert engine.get_evaluation_metrics()["full_pipeline"] == evaluation


def test_figures_from_another_model_are_not_shown():
    engine = MLDetectorEngine()
    engine.checkpoint_checksums = {**engine.checkpoint_checksums, "classifier": "sha256:other"}
    assert engine.get_evaluation_metrics()["full_pipeline"] is None


@pytest.mark.parametrize("content", ["not json", "[]", "{}"])
def test_damaged_results_file_does_not_stop_detection(tmp_path, content):
    (tmp_path / "full_pipeline_evaluation.json").write_text(content, encoding="utf-8")
    engine = MLDetectorEngine()
    engine.checkpoint_dir = str(tmp_path)
    scene = np.random.default_rng(0).uniform(0.1, 0.9, (256, 256)).astype(np.float32)
    result = engine.detect(scene, scene)
    assert result.success
    assert result.scene_classification["score_reliability"] is None


@pytest.mark.parametrize("label, score, expected", [
    ("Oil", 0.95, "58 of the 61 times"),
    ("Lookalike", 0.95, "33 of the 36 times"),
    ("Lookalike", 0.70, "42 of the 55 times"),
    ("No-Oil", 0.90, "84 of the 101 times"),
])
def test_score_comes_with_how_often_it_was_right(label, score, expected):
    reliability = _detect(_probabilities(label, score)).scene_classification["score_reliability"]
    assert expected in reliability
    assert f'"{label}"' in reliability
    assert ("false oil alerts" in reliability) == (label == "Oil")


def test_uncertain_score_makes_no_reliability_claim():
    result = _detect({"Oil": 0.4, "No-Oil": 0.3, "Lookalike": 0.3})
    assert result.scene_classification["oil_status"] == "UNCERTAIN"
    assert result.scene_classification["score_reliability"] is None


def test_detector_calls_it_a_model_score():
    scene = np.random.default_rng(0).uniform(0.1, 0.9, (256, 256)).astype(np.float32)
    result = get_ml_engine().detect(scene, scene)
    sc = result.scene_classification
    assert sc["is_calibrated"]
    assert sc["score_type_label"] == "Model score"
    words = " ".join([sc["reasoning"], *result.notes]).lower()
    assert "model score" in words
    assert "calibrated" not in words
    assert "probabilit" not in words


def test_model_limitations_state_whole_app_accuracy_and_small_areas(evaluation):
    text = " ".join(get_ml_engine().get_model_info()["limitations"])
    assert "72.1%" in text and "12 of 285" in text
    assert "32 of the 72" in text and "too large in 17" in text
    assert "81 of the 450 test scenes show the same radar picture as a training scene" in text
    assert "held-out" not in text


def test_report_uses_the_same_words_and_warns_about_area(tmp_path):
    from PIL import Image

    path = tmp_path / "scene.png"
    Image.fromarray(np.random.default_rng(0).integers(0, 255, (128, 128), dtype="uint8")).save(path)
    inv = run_investigation(mode="real_satellite", image_path=str(path), detector="classical")
    sc = _detect(_probabilities("Oil", 0.95)).scene_classification
    inv.satellite.update(
        detector_provenance="ML_REAL_ZENODO_TRAINED", confidence=0.95, scene_classification=sc,
        geolocation_is_assumed=False, model_provenance_info=get_ml_engine().get_model_info(),
        geometry={"area_km2": 1.5, "area_px": 900, "perimeter_km": 6.0, "length_km": 3.0, "width_km": 0.5,
                  "aspect_ratio": 6.0, "orientation_deg": 10.0, "centroid_lat": 19.0, "centroid_lon": 71.0},
    )
    report = generate_markdown_report(inv)
    assert "model score" in report
    assert "softmax" not in report
    assert "58 of the 61 times" in report
    assert "rough estimate, see model limitations" in report
    assert "72.1%" in report
    assert "confidence_wording,model score" in generate_csv_report(inv)
