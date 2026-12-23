"""Deterministic SHA-256 verification tests for ONNX graphs & external weight shards."""

from __future__ import annotations

import json
import os
import shutil

import pytest

from app.ml.detector import (
    CHECKPOINT_DIR,
    MLDetectorEngine,
    _CLASSIFIER_ONNX_FILE,
    _SEGMENTER_ONNX_FILE,
)
from app.ml.onnx_engine import (
    MANIFEST_FILENAME,
    ONNX_AVAILABLE,
    OnnxBackend,
    OnnxLoadError,
    verify_onnx_artifacts,
)

CKPT_DIR = os.path.abspath(CHECKPOINT_DIR)
MANIFEST_PATH = os.path.join(CKPT_DIR, MANIFEST_FILENAME)

requires_onnx = pytest.mark.skipif(not ONNX_AVAILABLE, reason="onnxruntime not installed")
requires_artifacts = pytest.mark.skipif(
    not (
        os.path.exists(os.path.join(CKPT_DIR, _CLASSIFIER_ONNX_FILE))
        and os.path.exists(os.path.join(CKPT_DIR, _SEGMENTER_ONNX_FILE))
        and os.path.exists(MANIFEST_PATH)
    ),
    reason="ONNX artifacts missing",
)


@requires_onnx
@requires_artifacts
class TestOnnxExternalShardIntegrity:
    def test_valid_manifest_loads_and_reports_shard_hashes(self):
        backend = OnnxBackend(CKPT_DIR, _CLASSIFIER_ONNX_FILE, _SEGMENTER_ONNX_FILE)
        assert backend.classifier_loaded and backend.segmenter_loaded, backend.load_errors
        assert "classifier_real_best.onnx.data" in backend.external_data_checksums["classifier"]
        assert "spill_unet_real_best.onnx.data" in backend.external_data_checksums["segmenter"]
        # Calibration hash compatibility must stay bound to the .onnx graph digest
        info = backend.get_onnx_info()
        assert info["calibration"]["available"] is True
        assert info["checkpoint_checksums"]["classifier"].startswith("sha256:")
        assert info["external_data_checksums"]["classifier"]["classifier_real_best.onnx.data"].startswith("sha256:")

    def test_modified_onnx_graph_refused(self, tmp_path):
        staging = tmp_path / "ckpt"
        shutil.copytree(CKPT_DIR, staging)
        manifest = json.loads((staging / MANIFEST_FILENAME).read_text(encoding="utf-8"))
        manifest["models"][_SEGMENTER_ONNX_FILE]["onnx_sha256"] = "sha256:" + "0" * 64
        (staging / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")

        backend = OnnxBackend(str(staging), _CLASSIFIER_ONNX_FILE, _SEGMENTER_ONNX_FILE)
        assert not backend.segmenter_loaded
        assert any("SHA-256 mismatch" in e for e in backend.load_errors)

    def test_modified_external_data_shard_byte_flip_refused(self, tmp_path):
        staging = tmp_path / "ckpt"
        shutil.copytree(CKPT_DIR, staging)
        shard = staging / "classifier_real_best.onnx.data"
        data = bytearray(shard.read_bytes())
        data[len(data) // 2] ^= 0x01
        shard.write_bytes(data)

        backend = OnnxBackend(str(staging), _CLASSIFIER_ONNX_FILE, _SEGMENTER_ONNX_FILE)
        assert not backend.classifier_loaded
        assert any("classifier_real_best.onnx.data" in e and "SHA-256 mismatch" in e for e in backend.load_errors)

    def test_missing_external_data_shard_refused(self, tmp_path):
        staging = tmp_path / "ckpt"
        shutil.copytree(CKPT_DIR, staging)
        (staging / "spill_unet_real_best.onnx.data").unlink()

        backend = OnnxBackend(str(staging), _CLASSIFIER_ONNX_FILE, _SEGMENTER_ONNX_FILE)
        assert not backend.segmenter_loaded
        assert any("missing" in e.lower() for e in backend.load_errors)

    def test_unlisted_referenced_shard_refused(self, tmp_path):
        staging = tmp_path / "ckpt"
        shutil.copytree(CKPT_DIR, staging)
        manifest = json.loads((staging / MANIFEST_FILENAME).read_text(encoding="utf-8"))
        manifest["models"][_CLASSIFIER_ONNX_FILE]["external_data_shards"] = {}
        (staging / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")

        backend = OnnxBackend(str(staging), _CLASSIFIER_ONNX_FILE, _SEGMENTER_ONNX_FILE)
        assert not backend.classifier_loaded
        assert any("not listed" in e for e in backend.load_errors)

    def test_path_traversal_shard_declaration_refused(self, tmp_path):
        staging = tmp_path / "ckpt"
        shutil.copytree(CKPT_DIR, staging)
        with pytest.raises(OnnxLoadError, match="unsafe external weight shard"):
            verify_onnx_artifacts(
                str(staging),
                _CLASSIFIER_ONNX_FILE,
                {
                    "external_data_shards": {
                        "classifier_real_best.onnx.data": "sha256:" + "0" * 64,
                        "../escape.onnx.data": "sha256:" + "0" * 64,
                    }
                },
            )

    def test_engine_model_info_surfaces_external_shards(self):
        engine = MLDetectorEngine()
        info = engine.get_model_info()
        assert "external_data_checksums" in info
        assert "classifier_real_best.onnx.data" in info["external_data_checksums"]["classifier"]
