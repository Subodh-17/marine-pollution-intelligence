# Standalone ML Research & Diagnostic Scripts

These scripts were moved out of `backend/app/ml/` because they have **zero runtime imports**, **zero test imports**, **zero CI invocations**, and **zero doc/script references**. Placing them here keeps the runtime `app.ml` package clean and prevents `test_spatial_infill_strategies.py` from looking like a pytest module inside `app/`.

## Moved Scripts

| Script | Purpose |
|---|---|
| `diagnose_lookalike_false_alarms.py` | Phase 4.3B diagnostic analyzing lookalike false alarms on the validation split |
| `evaluate_consulted_test_candidate.py` | Exploratory generalization check of `size_gated_closure_100_25` on Part III |
| `evaluate_real_comparative.py` | Phase 4.3A single-scale vs boundary-preserved multiscale comparison |
| `experiment_lookalike_strategies.py` | Phase 4.3B validation experiment comparing multiscale infill strategies |
| `test_spatial_infill_strategies.py` | Validation experiment testing size-gating, distance-bounding, and closure |

Directory depth relative to `backend/` matches `backend/app/ml/` (`../..` resolves to `backend/`), so relative checkpoint paths continue to work unchanged. Run with `PYTHONPATH=backend`.

## Retained in `backend/app/ml/` (Reference Map)

- **Runtime modules:** `architectures.py`, `calibration.py`, `dataset.py`, `detector.py`, `onnx_engine.py`, `paths.py`, `tiling.py`
- **Referenced CLI / test / CI scripts:**
  - `verify_onnx.py` — invoked in `.github/workflows/ci.yml`
  - `train.py` — referenced by 10 tests and 39 docs/scripts
  - `promote.py` — referenced by 2 tests and 12 docs/scripts
  - `evaluate_real.py` — referenced by 3 tests and 10 docs/scripts
  - `evaluate_classifier.py` — referenced by 2 tests and 2 docs/scripts
  - `evaluate_multiscale_comparison.py` — referenced by 2 tests
  - `evaluate_validation_candidate.py` — referenced by `scripts/verify_release_gate.py`
  - `export_onnx.py` — referenced by 1 test and 5 docs/scripts
  - `fit_classifier_calibration.py` — referenced by 5 docs/scripts

## Verified Duplicate Checkpoint & Manifest Audit (Retained Intentionally)

| File | Size | SHA-256 | Why Retained |
|---|---:|---|---|
| `backend/data/ml_checkpoints/spill_unet_real_best.pt` | 499,049 B | `AF725B2587BAED621B6EE264598A44DEA008DC7214CCF454CCADC2FDD50E4361` | Referenced by `promote.py`, eval scripts, tests, and release-gate reports |
| `backend/data/ml_checkpoints/spill_unet_real_promoted.pt` | 499,049 B | `AF725B2587BAED621B6EE264598A44DEA008DC7214CCF454CCADC2FDD50E4361` | Byte-identical copy loaded at runtime by `app/ml/detector.py:153` and `onnx_export_manifest.json` |
| `backend/data/ml_checkpoints/classifier_real_dataset_manifest.json` | 1,204 B | `8DF7E162327E8DA9D4D074B58821EE1277460B39E310F10D44092FD859B2A7F4` | Referenced by `evaluate_classifier.py`, `README_ML_STATUS.md`, `test_train_augmentation_and_class_weights.py`, `scripts/sanitize_metadata_paths.py` |
| `backend/data/ml_checkpoints/spill_unet_real_dataset_manifest.json` | 1,204 B | `8DF7E162327E8DA9D4D074B58821EE1277460B39E310F10D44092FD859B2A7F4` | Byte-identical copy asserted by `backend/tests/test_ml_training_pipeline.py:121` and `scripts/sanitize_metadata_paths.py` |

Note: `backend/data/ml_checkpoints/v2_seed2026/classifier_real_dataset_manifest.json` is distinct (1,193 B, SHA-256 `B039C46715B79CAEBD22CE6FE42BC85477D1C77846B7B1746C338B8756FF2D70`).
