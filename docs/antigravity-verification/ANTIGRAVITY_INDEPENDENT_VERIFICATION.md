# Antigravity Independent Verification Report

**Repository worktree:** `E:\Projects_Archive\Historical_Workspaces\Marine_Pollution_Intelligence_SIH_FINAL\excellence`  
**Claude branch verified (untouched):** `fix/engineering-excellence` @ `2b41e25` (pre-Claude base `7f5ae7c`; note PR #26 merged `2b41e25` to `origin/main` as `7f1c4c4`)  
**Antigravity upgrade branch:** `audit/antigravity-excellence` (branched off `2b41e25`)  
**Date:** 2026-12-26  
**Safety compliance:** No push, merge, force-push, `git reset --hard`, `git clean -fd`, history rewrite, or deletion performed. Primary repo and `honest-core` were left read-only. All models and datasets preserved.

## Executive Summary

Claude's `7f5ae7c..2b41e25` changes are **substantially sound** and genuinely fixed the major domain bugs they targeted (slick-path AIS comparison, land-mask sea routing, `weights_only=True` PyTorch checkpoint loading, and `MODEL_CARD.md` factual alignment). Independent execution confirmed **100% pass rates** on all reported test counts (**1,542 passed / 61 skipped** backend, **272/272** frontend, **55/55** port pairs land-free, **10/10** PyTorch checkpoints loading safely under `weights_only=True`, **27/27** modules from `5c32c55` importing cleanly).

However, independent auditing found **real edge-case defects in Claude's `47cf8bb`**, **two unaddressed Phase E security/DoS gaps**, **two UI/wording leftovers**, a **stale scientific docstring**, and a **brittle regex test** in `test_checkpoint_loading_is_safe.py`. All confirmed P1/P2/safe P3 issues were fixed surgically on `audit/antigravity-excellence` with regression tests.

## Independent Verification Results

| Check | Command / Target | Exit Code | Result | Timing |
| --- | --- | ---: | --- | --- |
| Full backend `pytest` (Py 3.11.0, sequential) | `python -m pytest -ra --durations=10` | `0` | **1,542 passed, 61 skipped, 5 warnings** | `737.83s` (wall `740s`) |
| Full frontend Vitest (standalone) | `npx vitest run` | `0` | **41 files, 272 passed (272)** | `68.98s` (wall `76.83s`) |
| Frontend production build | `npm run build` | `0` | `751 modules`, **297.89 kB gzip JS (6 files)** | `2.29s` (wall `3.42s`) |
| Frontend dependency audit | `npm audit --json` | `0` | **0 vulnerabilities** (229 dependencies) | < 3s |
| All PyTorch checkpoints (`weights_only=True`) | Direct `torch.load(..., weights_only=True)` | `0` | **10/10 OK, 0 FAIL** | 9.7–83.4ms each |
| ONNX Runtime CPU load & inference | `MLDetectorEngine()` on 512×512 normalized `sample_sar` GeoTIFFs | `0` | **Load `0.124s`** (cold import+load `5.925s`), **detect `0.090–0.093s`** | 0.090–0.093s/image |
| `5c32c55` import sanity check | `importlib.import_module(...)` for all 27 files | `0` | **27/27 imported cleanly** | < 7s |
| Live Vercel frontend | `GET https://marine-pollution-intelligence-sih.vercel.app` | `0` | **HTTP 200** (`1,745 B`, title `Marine Pollution Intelligence`) | `0.28s` |
| Live Render `/health` | `GET .../health` | `0` | **HTTP 200** `{"status":"ok","version":"0.1.0","env":"production"}` | `0.25s` |
| Live Render `/ready` | `GET .../ready` | `0` | **HTTP 200** `ml_available: true`, `onnxruntime_cpu`, `database: ok`, `artifacts.status: EPHEMERAL_INLINE_FALLBACK` | `5.86s` |
| Live Render land check probe | `POST /api/routes/plan` inland `(18.5, 76.0)` → `(15.415, 73.79)` | `0` | **HTTP 422** `"The start is on land or in shallows..."` | < 4s |
| Affected backend regression run (post-fix) | `pytest` on 10 targeted test files | `0` | **151 passed, 0 failed, 3 warnings** | `37.82s` (wall `39.01s`) |
| Affected frontend regression run + rebuild (post-fix) | `npx vitest run` (3 files) + `npm run build` | `0` | **14 passed (14)**; rebuild OK | `26.11s` + `0.25s` |

### Skip Breakdown (61 Backend Skips)
- **27 skips:** Missing external CSIRO / DARTIS directories (`test_sar_12_non_zenodo_classification.py`)
- **19 skips:** Missing 6 external oil test images + DARTIS/CSIRO (`test_six_oil_images_regression.py`)
- **11 skips:** No PostgreSQL server / `TEST_POSTGRES_URL` (`test_persistence_postgres.py` ×9, `test_auth_bootstrap.py` ×1, `test_cp01_6m_atomicity_and_recovery.py` ×1)
- **2 skips:** Windows host limits (`test_cp01_2_remediation.py` symlink privilege, `test_cp01_6d_final_hardening.py` POSIX `fcntl.flock`/`fork`)
- **2 skips:** Shipped checkpoint replaced with real trained checkpoint (`test_ml_training_page.py`)

### Claims in Claude's Reports Checked Against Evidence
- **Test counts (`1,542 passed, 61 skipped`, `272/272`):** **VERIFIED EXACT.**
- **10/10 checkpoints load in `weights_only=True`:** **VERIFIED EXACT.**
- **`MODEL_CARD.md` numbers vs `full_pipeline_evaluation.json`:** **VERIFIED EXACT** (`75.6%` accuracy, `91.6%` / `87.3%` precision/recall, `4.0%` [12/300] false alarm rate, `42.4%` oil pixel recall, `30.3%` >11% slicks, `0.071` ECE, `45.1%` classical accuracy, exact SHA-256 digests).
- **Live Render status ("runs older code"):** **OUTDATED.** PR #26 merged `2b41e25` into `origin/main` as `7f1c4c4` and live Render now returns HTTP `422` for inland routing points.
- **Compressed JS bundle ("298 kB in five files"):** **MINOR INACCURACY.** Exact gzip JS sum is **297.89 kB across six files** (omits `0.44 kB` `rolldown-runtime` chunk).
- **CPU inference timing ("0.40 to 0.42 s"):** **CONSERVATIVE.** Our normalized 512×512 ONNX `detect()` runs in **0.090–0.093s** (median `0.092s`); Claude's figure likely reflects full pipeline overhead or laptop variance. Note: the bundled `demo_*` GeoTIFFs are synthetic, so the real-Zenodo ML model outputs `Lookalike (0.500)` on `demo_oil_scene_01.tif` and `No-Oil` on `demo_lookalike_scene_01.tif` / `demo_no_oil_scene_01.tif` — consistent with domain mismatch, zero fabricated oil probabilities.

### Backend Warnings Observed (Full Suite)
1. `StarletteDeprecationWarning` (`httpx` vs `httpx2` in `fastapi/testclient.py`)
2. `RuntimeWarning` in NumPy percentile/lerp (`test_band_normalization.py` intentional `±inf` tests ×2)
3. `UserWarning` / `DeprecationWarning` from PyTorch `torch.onnx.export(..., dynamic_axes=...)` in `export_onnx.py:171`
4. *(Post-AST test addition)* Two `DeprecationWarning: invalid escape sequence` in `backend/app/ml/dataset.py` docstrings (lines 1 and 780).

## Final Verdict

**Verified with surgical fixes applied.** Antigravity independently scores Claude's `2b41e25` at **75.0 / 100** (AI-slop **34.5 / 100**) vs Claude's self-score of **78.5 / 100** (AI-slop **32.5 / 100**). After closing the confirmed P1/P2 defects on `audit/antigravity-excellence`, the branch scores **78.5 / 100** (AI-slop **32.0 / 100**).
