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
    _discover_external_data_refs_proto,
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


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _len_field(field_num: int, payload: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(payload)) + payload


def _varint_field(field_num: int, val: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(val)


@requires_onnx
@requires_artifacts
class TestOnnxExternalShardIntegrity:
    def test_valid_manifest_loads_and_reports_shard_hashes(self):
        backend = OnnxBackend(CKPT_DIR, _CLASSIFIER_ONNX_FILE, _SEGMENTER_ONNX_FILE)
        assert backend.classifier_loaded and backend.segmenter_loaded, backend.load_errors
        assert "classifier_real_best.onnx.data" in backend.external_data_checksums["classifier"]
        assert "spill_unet_real_best.onnx.data" in backend.external_data_checksums["segmenter"]
        info = backend.get_onnx_info()
        assert info["calibration"]["available"] is True

    def test_deleted_onnx_sha256_fails_closed(self, tmp_path):
        staging = tmp_path / "ckpt"
        shutil.copytree(CKPT_DIR, staging)
        manifest = json.loads((staging / MANIFEST_FILENAME).read_text(encoding="utf-8"))
        del manifest["models"][_CLASSIFIER_ONNX_FILE]["onnx_sha256"]
        (staging / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")

        backend = OnnxBackend(str(staging), _CLASSIFIER_ONNX_FILE, _SEGMENTER_ONNX_FILE)
        assert not backend.classifier_loaded
        assert any("missing a valid onnx_sha256" in e for e in backend.load_errors)

    def test_proto_decoder_catches_arbitrary_extension_shard(self, tmp_path):
        entry = _len_field(1, b"location") + _len_field(2, b"custom_weights.bin")
        tensor = _len_field(13, entry) + _varint_field(14, 1)
        graph = _len_field(5, tensor)
        model = _len_field(7, graph)
        fake_onnx = tmp_path / "arbitrary.onnx"
        fake_onnx.write_bytes(model)

        assert _discover_external_data_refs_proto(str(fake_onnx)) == ["custom_weights.bin"]

        with pytest.raises(OnnxLoadError, match="not listed"):
            verify_onnx_artifacts(
                str(tmp_path),
                "arbitrary.onnx",
                {"external_data_shards": {}},
                require_onnx_sha256=False,
            )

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
                require_onnx_sha256=False,
            )

    def test_symlink_check_refused(self, tmp_path, monkeypatch):
        staging = tmp_path / "ckpt"
        shutil.copytree(CKPT_DIR, staging)
        real_islink = os.path.islink
        monkeypatch.setattr(
            os.path,
            "islink",
            lambda p: True if str(p).endswith("classifier_real_best.onnx.data") else real_islink(p),
        )
        backend = OnnxBackend(str(staging), _CLASSIFIER_ONNX_FILE, _SEGMENTER_ONNX_FILE)
        assert not backend.classifier_loaded
        assert any("symlink" in e.lower() for e in backend.load_errors)

    def test_engine_model_info_surfaces_external_shards(self):
        engine = MLDetectorEngine()
        info = engine.get_model_info()
        assert "external_data_checksums" in info
        assert "classifier_real_best.onnx.data" in info["external_data_checksums"]["classifier"]
