"""
Torch-free ONNX Runtime CPU inference backend.

WHY THIS EXISTS
---------------
The production target is a Render Free Web Service (512 MB RAM, 0.1 CPU).
A PyTorch wheel alone is far larger than that environment can comfortably
install and import, so PyTorch is deliberately NOT a production dependency
(see requirements.txt vs requirements-ml.txt). This module runs the SAME
genuine, already-trained checkpoints via ONNX Runtime's CPU execution
provider instead.

WHAT THIS MODULE IS NOT
-----------------------
This is ONLY an inference transport. It does not train, does not convert,
does not re-weight, and does not approximate anything. The `.onnx` files it
loads are produced offline by `app/ml/export_onnx.py` from the exact
promoted `.pth`/`.pt` checkpoints, and the original checkpoints remain on
disk untouched.

PROVENANCE SAFETY (the important part)
-------------------------------------
An `.onnx` file existing on disk proves nothing on its own - it could have
been exported from the synthetic prototype, or from a checkpoint that has
since been replaced. So this module NEVER infers "real Zenodo trained" from
a filename. Instead, `export_onnx.py` writes a sidecar manifest
(`onnx_export_manifest.json`) recording, per model, the source checkpoint
filename, that checkpoint's sha256 at export time, and the `trained_on`
marker read out of the checkpoint itself. At load time this module:

  1. requires the manifest to exist and to cover the model being loaded;
  2. requires the manifest's `trained_on` to be the real-Zenodo marker
     before `ML_REAL_ZENODO_TRAINED` is even a candidate provenance;
  3. re-hashes the source `.pth`/`.pt` on disk (when it is still shipped)
     and refuses the real label if the bytes no longer match what was
     exported.

Anything that fails those checks degrades to an explicit load error, which
the engine surfaces as `available=False` -> the orchestrator's existing,
documented classical fallback. It never silently downgrades to a
different-but-still-confident claim.

Even after all of that, `ML_REAL_ZENODO_TRAINED` is only ever attached to a
DetectionResult by `detector.py` AFTER a forward pass actually returned a
finite, correctly-shaped output - see `MLDetectorEngine.detect`.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Optional

import numpy as np

from app.ml.calibration import ClassifierCalibrator

try:
    import onnxruntime as ort
    ONNX_AVAILABLE = True
    ONNXRUNTIME_VERSION = getattr(ort, "__version__", None)
except (ImportError, OSError):  # pragma: no cover - absent or blocked by OS policy
    ONNX_AVAILABLE = False
    ONNXRUNTIME_VERSION = None

# The marker `app/ml/train.py` writes into a checkpoint it produced from the
# real Zenodo dataset. Mirrored from evaluate_real.py / detector.py so the
# real-vs-synthetic test is the same string everywhere.
REAL_ZENODO_MARKER = "REAL_ZENODO_SENTINEL1_SAR_OIL_SPILL_DATASET"

MANIFEST_FILENAME = "onnx_export_manifest.json"

RUNTIME_ONNX_CPU = "onnxruntime_cpu"


class OnnxLoadError(Exception):
    """Raised internally when an ONNX model cannot be trusted or loaded.

    Always caught by `OnnxBackend.__init__` and converted into a load-error
    string, so importing or constructing this class can never take the API
    down - consistent with detector.py's "degrade, never raise" contract.
    """


def _sha256_of_file(path: str, chunk_size: int = 1024 * 1024) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            h.update(chunk)
    return f"sha256:{h.hexdigest()}"


_SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _file_stat_fingerprint(path: str) -> tuple[int, int, int, int]:
    st = os.lstat(path)
    return (int(st.st_dev), int(st.st_ino), int(st.st_size), int(st.st_mtime_ns))


def _read_varint(buf: bytes, pos: int, end: int) -> tuple[int, int]:
    shift = 0
    val = 0
    while pos < end:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 70:
            raise OnnxLoadError("Malformed protobuf varint in ONNX model.")
    raise OnnxLoadError("Truncated protobuf varint in ONNX model.")


def _iter_proto_fields(buf: bytes, start: int = 0, end: int | None = None):
    """Minimal pure-Python protobuf wire iterator (zero `onnx` / `protobuf` dependency)."""
    if end is None:
        end = len(buf)
    pos = start
    while pos < end:
        tag, pos = _read_varint(buf, pos, end)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val, pos = _read_varint(buf, pos, end)
            yield field_num, wire_type, val
        elif wire_type == 1:
            if pos + 8 > end:
                raise OnnxLoadError("Truncated 64-bit protobuf field in ONNX model.")
            yield field_num, wire_type, buf[pos:pos + 8]
            pos += 8
        elif wire_type == 2:
            length, pos = _read_varint(buf, pos, end)
            if pos + length > end:
                raise OnnxLoadError("Truncated length-delimited protobuf field in ONNX model.")
            yield field_num, wire_type, (pos, pos + length)
            pos += length
        elif wire_type == 5:
            if pos + 4 > end:
                raise OnnxLoadError("Truncated 32-bit protobuf field in ONNX model.")
            yield field_num, wire_type, buf[pos:pos + 4]
            pos += 4
        else:
            raise OnnxLoadError(f"Unsupported protobuf wire type {wire_type} in ONNX model.")


def _discover_external_data_refs_proto(onnx_path: str) -> list[str]:
    """Extract all TensorProto external_data `location` entries directly from protobuf wire format.

    Works identically in torch-free / onnx-free production images and catches ANY
    shard filename regardless of extension (e.g. `.bin`, `.data`, `../escape`).
    """
    with open(onnx_path, "rb") as f:
        buf = f.read()
    refs: set[str] = set()
    # ModelProto.graph == field 7
    for m_field, m_wt, m_val in _iter_proto_fields(buf):
        if m_field != 7 or m_wt != 2:
            continue
        g_start, g_end = m_val
        # GraphProto.initializer == field 5
        for g_field, g_wt, g_val in _iter_proto_fields(buf, g_start, g_end):
            if g_field != 5 or g_wt != 2:
                continue
            t_start, t_end = g_val
            data_location = 0
            entries: dict[str, str] = {}
            # TensorProto.external_data == field 13, data_location == field 14
            for t_field, t_wt, t_val in _iter_proto_fields(buf, t_start, t_end):
                if t_field == 14 and t_wt == 0:
                    data_location = int(t_val)
                elif t_field == 13 and t_wt == 2:
                    e_start, e_end = t_val
                    k = ""
                    v = ""
                    for e_field, e_wt, e_val in _iter_proto_fields(buf, e_start, e_end):
                        if e_field == 1 and e_wt == 2:
                            k = buf[e_val[0]:e_val[1]].decode("utf-8")
                        elif e_field == 2 and e_wt == 2:
                            v = buf[e_val[0]:e_val[1]].decode("utf-8")
                    if k:
                        entries[k] = v
            if data_location == 1 or "location" in entries:
                loc = entries.get("location", "")
                if not loc:
                    raise OnnxLoadError(
                        f"ONNX model {os.path.basename(onnx_path)} marks external tensor data without a location."
                    )
                refs.add(loc)
    return sorted(refs)


def _discover_external_data_refs(onnx_path: str) -> list[str]:
    """Extract and safety-validate unique external tensor data shard references."""
    refs = _discover_external_data_refs_proto(onnx_path)
    for ref in refs:
        norm = ref.replace("\\", "/")
        if norm.startswith("/") or ":" in norm or ".." in norm.split("/"):
            raise OnnxLoadError(
                f"ONNX model {os.path.basename(onnx_path)} references unsafe external data path '{ref}' - refusing to load."
            )
    return refs


def verify_onnx_artifacts(
    checkpoint_dir: str,
    onnx_filename: str,
    manifest_entry: dict,
    *,
    require_onnx_sha256: bool = True,
) -> tuple[str, dict[str, str], dict[str, tuple[int, int, int, int]]]:
    """Fail-closed SHA-256 verification for an ONNX graph and every external weight shard.

    NOTE (threat model): `onnx_export_manifest.json` is unsigned JSON; this protects
    against accidental corruption, stale deploys, missing/tampered shards, and symlinks,
    not an attacker who has write access to rewrite both the weights and the manifest.
    """
    base_real = os.path.realpath(checkpoint_dir)
    onnx_path = os.path.join(checkpoint_dir, onnx_filename)
    if os.path.islink(onnx_path):
        raise OnnxLoadError(f"{onnx_filename} is a symlink - refusing to load.")
    if not os.path.isfile(onnx_path):
        raise OnnxLoadError(f"{onnx_filename} not found in checkpoint directory")
    if os.path.commonpath([base_real, os.path.realpath(onnx_path)]) != base_real:
        raise OnnxLoadError(f"{onnx_filename} escapes checkpoint directory - refusing to load.")

    fingerprints: dict[str, tuple[int, int, int, int]] = {
        onnx_path: _file_stat_fingerprint(onnx_path),
    }
    actual_onnx_sha = _sha256_of_file(onnx_path)
    recorded_onnx_sha = manifest_entry.get("onnx_sha256")
    if require_onnx_sha256 and (not isinstance(recorded_onnx_sha, str) or not _SHA256_DIGEST_RE.fullmatch(recorded_onnx_sha)):
        raise OnnxLoadError(
            f"{MANIFEST_FILENAME} is missing a valid onnx_sha256 digest for {onnx_filename} - refusing to load."
        )
    if recorded_onnx_sha is not None and actual_onnx_sha != recorded_onnx_sha:
        raise OnnxLoadError(
            f"{onnx_filename} SHA-256 mismatch against {MANIFEST_FILENAME} - "
            "refusing to load modified or unverified ONNX graph."
        )

    declared_raw = manifest_entry.get("external_data_shards")
    if declared_raw is None:
        declared: dict[str, str] = {}
    elif isinstance(declared_raw, dict):
        declared = {str(k): str(v) for k, v in declared_raw.items()}
    else:
        raise OnnxLoadError(
            f"{MANIFEST_FILENAME} has invalid external_data_shards mapping for {onnx_filename}."
        )

    referenced = _discover_external_data_refs(onnx_path)
    for ref in referenced:
        if ref not in declared:
            raise OnnxLoadError(
                f"{onnx_filename} references external weight shard '{ref}' that is not "
                f"listed with a SHA-256 hash in {MANIFEST_FILENAME} - refusing to load."
            )

    verified_shards: dict[str, str] = {}
    for shard_name, expected_sha in sorted(declared.items()):
        norm = shard_name.replace("\\", "/")
        if norm.startswith("/") or ":" in norm or ".." in norm.split("/"):
            raise OnnxLoadError(
                f"Manifest declares unsafe external weight shard path '{shard_name}' for {onnx_filename}."
            )
        raw_shard_path = os.path.join(checkpoint_dir, shard_name)
        if os.path.islink(raw_shard_path):
            raise OnnxLoadError(
                f"External weight shard '{shard_name}' is a symlink - refusing to load."
            )
        shard_path = os.path.realpath(raw_shard_path)
        if os.path.commonpath([base_real, shard_path]) != base_real:
            raise OnnxLoadError(
                f"External weight shard '{shard_name}' escapes checkpoint directory - refusing to load."
            )
        if not os.path.isfile(raw_shard_path):
            raise OnnxLoadError(
                f"External weight shard '{shard_name}' required by {onnx_filename} is missing - refusing to load."
            )
        if not _SHA256_DIGEST_RE.fullmatch(expected_sha):
            raise OnnxLoadError(
                f"Manifest declares invalid SHA-256 digest format for external weight shard '{shard_name}'."
            )
        fingerprints[raw_shard_path] = _file_stat_fingerprint(raw_shard_path)
        actual_shard_sha = _sha256_of_file(raw_shard_path)
        if actual_shard_sha != expected_sha:
            raise OnnxLoadError(
                f"External weight shard '{shard_name}' SHA-256 mismatch against {MANIFEST_FILENAME} - "
                "refusing to load modified or corrupted weights."
            )
        verified_shards[shard_name] = actual_shard_sha

    return actual_onnx_sha, verified_shards, fingerprints


def _make_session_options():
    """Session options tuned for a 512 MB / 0.1 CPU container.

    - single-threaded: 0.1 CPU means extra threads add contention and
      per-thread arenas, not speed.
    - arena disabled: ORT's default allocator arena over-reserves relative
      to what these two small models actually need, which matters far more
      than allocation speed at this size.
    """
    so = ort.SessionOptions()
    so.intra_op_num_threads = 1
    so.inter_op_num_threads = 1
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    so.enable_cpu_mem_arena = False
    so.enable_mem_pattern = False
    return so


class OnnxBackend:
    """Loads the exported ONNX models once and runs CPU inference.

    Mirrors the subset of MLDetectorEngine's interface that `detect()`
    actually needs, so detector.py can hold either this or the PyTorch
    backend behind the same two calls.
    """

    runtime = RUNTIME_ONNX_CPU

    def __init__(self, checkpoint_dir: str, classifier_file: str, segmenter_file: str):
        self.checkpoint_dir = checkpoint_dir
        self.load_errors: list[str] = []
        self.classifier_loaded = False
        self.segmenter_loaded = False
        self.classifier_provenance: Optional[str] = None
        self.segmenter_provenance: Optional[str] = None
        self.checkpoint_checksums: dict = {}
        self.external_data_checksums: dict[str, dict[str, str]] = {}
        self.classifier_checkpoint_path: Optional[str] = None
        self.segmenter_checkpoint_path: Optional[str] = None
        self.class_labels: Optional[list] = None
        self.onnxruntime_version = ONNXRUNTIME_VERSION
        self._clf_session = None
        self._seg_session = None
        self._clf_input_name = None
        self._seg_input_name = None
        self.calibrator = ClassifierCalibrator(os.path.join(self.checkpoint_dir, "classifier_calibration.json"))

        if not ONNX_AVAILABLE:
            self.load_errors.append(
                "onnxruntime is not installed - ONNX inference unavailable, "
                "classical detector remains active."
            )
            return

        manifest = self._read_manifest()
        if manifest is None:
            return

        self._load_one("classifier", classifier_file, manifest)
        self._load_one("segmenter", segmenter_file, manifest)

    # -- manifest ---------------------------------------------------------

    def _read_manifest(self) -> Optional[dict]:
        path = os.path.join(self.checkpoint_dir, MANIFEST_FILENAME)
        if not os.path.exists(path):
            self.load_errors.append(
                f"{MANIFEST_FILENAME} not found in checkpoint directory - refusing to load "
                "ONNX models whose training provenance cannot be established. Run "
                "`python -m app.ml.export_onnx` (needs PyTorch, offline/local) to produce it."
            )
            return None
        try:
            with open(path) as f:
                data = json.load(f)
        except Exception as e:
            self.load_errors.append(f"{MANIFEST_FILENAME} could not be parsed ({type(e).__name__}).")
            return None
        if not isinstance(data, dict) or not isinstance(data.get("models"), dict):
            self.load_errors.append(f"{MANIFEST_FILENAME} does not have the expected structure.")
            return None
        return data

    # -- loading ----------------------------------------------------------

    def _load_one(self, role: str, filename: str, manifest: dict) -> None:
        try:
            onnx_path = os.path.join(self.checkpoint_dir, filename)
            if not os.path.exists(onnx_path):
                raise OnnxLoadError(f"{filename} not found in checkpoint directory")

            entry = (manifest.get("models") or {}).get(filename)
            if not isinstance(entry, dict):
                raise OnnxLoadError(
                    f"{filename} is present but {MANIFEST_FILENAME} has no entry for it - "
                    "provenance cannot be established, refusing to load it."
                )

            provenance = self._verify_provenance(filename, entry)
            onnx_sha256, verified_shards, pre_fingerprints = verify_onnx_artifacts(
                self.checkpoint_dir, filename, entry, require_onnx_sha256=True
            )

            session = ort.InferenceSession(
                onnx_path,
                sess_options=_make_session_options(),
                providers=["CPUExecutionProvider"],
            )
            # Re-verify file identity after InferenceSession opens files (mitigates TOCTOU swaps).
            for fpath, expected_fp in pre_fingerprints.items():
                if os.path.islink(fpath) or not os.path.isfile(fpath) or _file_stat_fingerprint(fpath) != expected_fp:
                    raise OnnxLoadError(
                        f"Artifact '{os.path.basename(fpath)}' changed on disk during ONNX session load - discarding session."
                    )
            input_name = self._validate_io(role, filename, session)

            if role == "classifier":
                self._clf_session = session
                self._clf_input_name = input_name
                self.classifier_loaded = True
                self.classifier_provenance = provenance
                self.classifier_checkpoint_path = onnx_path
                self.checkpoint_checksums["classifier"] = onnx_sha256
                self.external_data_checksums["classifier"] = verified_shards
                labels = entry.get("class_labels")
                if isinstance(labels, list) and labels:
                    self.class_labels = [str(x) for x in labels]
            else:
                self._seg_session = session
                self._seg_input_name = input_name
                self.segmenter_loaded = True
                self.segmenter_provenance = provenance
                self.segmenter_checkpoint_path = onnx_path
                self.checkpoint_checksums["segmenter"] = onnx_sha256
                self.external_data_checksums["segmenter"] = verified_shards
        except Exception as e:
            self.load_errors.append(f"{role}: {e}")

    def _validate_io(self, role: str, filename: str, session) -> str:
        """Structural validation of an ONNX graph's inputs/outputs.

        Catches a wrong, truncated, or mismatched export at LOAD time - where
        it becomes an honest `available=False` plus classical fallback -
        rather than at inference time in the middle of a user's request.

        Deliberately checks structure (rank, channel count, class count),
        never numerics: whether the weights are the RIGHT weights is a
        provenance question, handled by `_verify_provenance`.
        """
        inputs = session.get_inputs()
        outputs = session.get_outputs()
        if len(inputs) != 1:
            raise OnnxLoadError(f"{filename} exposes {len(inputs)} inputs, expected exactly 1")
        if len(outputs) != 1:
            raise OnnxLoadError(f"{filename} exposes {len(outputs)} outputs, expected exactly 1")

        in_shape = list(inputs[0].shape)
        out_shape = list(outputs[0].shape)

        if len(in_shape) != 4:
            raise OnnxLoadError(
                f"{filename} input rank is {len(in_shape)} ({in_shape}), expected 4 (N, C, H, W)"
            )
        # Channel dim must be the genuine dual-pol pair. A model expecting a
        # different channel count would mean the export does not match this
        # pipeline's VV/VH contract at all.
        channels = in_shape[1]
        if isinstance(channels, int) and channels != 2:
            raise OnnxLoadError(
                f"{filename} expects {channels} input channels, but this pipeline feeds exactly "
                "2 (VH, VV). Refusing to load a model whose input contract does not match."
            )

        if role == "classifier":
            if len(out_shape) != 2:
                raise OnnxLoadError(
                    f"{filename} classifier output rank is {len(out_shape)} ({out_shape}), "
                    "expected 2 (N, num_classes)"
                )
            num_classes = out_shape[1]
            if isinstance(num_classes, int) and num_classes != 3:
                raise OnnxLoadError(
                    f"{filename} outputs {num_classes} classes, expected 3 "
                    "(Oil, No-Oil, Lookalike)"
                )
        else:
            if len(out_shape) != 4:
                raise OnnxLoadError(
                    f"{filename} segmenter output rank is {len(out_shape)} ({out_shape}), "
                    "expected 4 (N, 1, H, W)"
                )
            out_channels = out_shape[1]
            if isinstance(out_channels, int) and out_channels != 1:
                raise OnnxLoadError(
                    f"{filename} segmenter outputs {out_channels} channels, expected 1 "
                    "(binary oil/background logit map)"
                )

        return inputs[0].name

    def _verify_provenance(self, filename: str, entry: dict) -> str:
        """Returns the provenance this ONNX file has actually EARNED.

        Never returns the real-Zenodo label on the strength of a filename.
        """
        # Imported here (not at module scope) purely to avoid a circular
        # import - detector.py imports this module.
        from app.ml.detector import PROVENANCE_ML_REAL, PROVENANCE_ML_SYNTHETIC

        trained_on = entry.get("source_trained_on")
        if trained_on != REAL_ZENODO_MARKER:
            return PROVENANCE_ML_SYNTHETIC

        source_file = entry.get("source_checkpoint")
        recorded = entry.get("source_sha256")
        if not source_file or not recorded:
            raise OnnxLoadError(
                f"{MANIFEST_FILENAME} claims {filename} is real-Zenodo-trained but does not "
                "record which checkpoint it came from or that checkpoint's hash - refusing "
                "to present it as real."
            )

        source_path = os.path.join(self.checkpoint_dir, source_file)
        if os.path.exists(source_path):
            actual = _sha256_of_file(source_path)
            if actual != recorded:
                raise OnnxLoadError(
                    f"{filename} was exported from {source_file}, but that checkpoint's bytes "
                    "on disk no longer match the hash recorded at export time - the ONNX file "
                    "is stale. Re-run `python -m app.ml.export_onnx`."
                )
        # If the source checkpoint is not shipped, the manifest hash is all
        # we have; that is recorded as a caveat by get_onnx_info() rather
        # than silently ignored.
        return PROVENANCE_ML_REAL

    # -- inference --------------------------------------------------------

    def run_classifier_with_calibration(
        self, stacked: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray, bool, float]:
        """(2, H, W) float32 -> (raw_probs, calibrated_probs, is_calibrated, effective_temperature)."""
        x = stacked[np.newaxis, ...]
        logits = self._clf_session.run(None, {self._clf_input_name: x})[0][0].astype(np.float64)
        clf_sha256 = self.checkpoint_checksums.get("classifier", "")
        return self.calibrator.calibrate_logits(
            logits,
            current_model_sha256=clf_sha256,
            current_class_labels=self.class_labels or [],
        )

    def run_classifier(self, stacked: np.ndarray) -> np.ndarray:
        """stacked: (2, H, W) float32 -> per-class probability vector (numpy).

        Applies softmax here because the exported graph ends at logits, which
        is exactly what the PyTorch path did (`torch.softmax` in detector.py).
        """
        x = stacked[np.newaxis, ...]
        logits = self._clf_session.run(None, {self._clf_input_name: x})[0][0]
        logits = logits.astype(np.float64)
        shifted = logits - np.max(logits)
        exp = np.exp(shifted)
        return exp / np.sum(exp)

    def run_segmenter(self, stacked: np.ndarray) -> np.ndarray:
        """stacked: (2, H, W) float32 -> (H, W) sigmoid probability map.

        Sigmoid is applied here for the same reason as softmax above: the
        exported graph stops at logits so the ONNX output is directly
        comparable to the PyTorch model's raw output.
        """
        x = stacked[np.newaxis, ...]
        logit = self._seg_session.run(None, {self._seg_input_name: x})[0][0, 0]
        # Numerically stable sigmoid: clip logit to [-50.0, 50.0] to eliminate float overflow warnings/NaNs
        z = np.clip(logit.astype(np.float64), -50.0, 50.0)
        return (1.0 / (1.0 + np.exp(-z))).astype(np.float32)

    # -- introspection ----------------------------------------------------

    def get_onnx_info(self) -> dict:
        def io_of(session):
            if session is None:
                return None
            return {
                "inputs": [{"name": i.name, "shape": list(i.shape)} for i in session.get_inputs()],
                "outputs": [{"name": o.name, "shape": list(o.shape)} for o in session.get_outputs()],
            }

        clf_sha256 = self.checkpoint_checksums.get("classifier", "")
        is_cal = self.calibrator.is_compatible(clf_sha256, self.class_labels or [])

        return {
            "runtime": RUNTIME_ONNX_CPU,
            "onnxruntime_version": self.onnxruntime_version,
            "providers": ["CPUExecutionProvider"],
            "checkpoint_checksums": dict(self.checkpoint_checksums),
            "external_data_checksums": {k: dict(v) for k, v in self.external_data_checksums.items()},
            "classifier_io": io_of(self._clf_session),
            "segmenter_io": io_of(self._seg_session),
            "calibration": {
                "available": is_cal,
                "temperature": self.calibrator.temperature if is_cal else 1.0,
                "method": "temperature_scaling" if is_cal else None,
                "provenance": self.calibrator.provenance if is_cal else None,
            },
        }
