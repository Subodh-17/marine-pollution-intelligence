# Engineering Upgrade Report (`audit/antigravity-excellence`)

**Base commit:** `2b41e25` (`fix/engineering-excellence` preserved untouched)  
**Upgrade branch:** `audit/antigravity-excellence` (local only; not pushed or merged)

## Surgical Changes Applied

| File | Change | Reason |
| --- | --- | --- |
| `backend/app/ais/adapters.py` | Pass `max_rows_scanned=MAX_CSV_ROWS_SCANNED` in both `MarineCadastreAISAdapter.read()` and `GenericCSVAISAdapter.read()` | Close Phase E DoS/OOM row-cap gap across all 3 `POST /api/ais/upload` consumers |
| `backend/app/main.py` | Always use strict allowlist in `_sanitize_public_artifact_summary()` regardless of `auth_enabled`; restrict `_public_artifact_warning()` `reason` passthrough to lowercase alphanumeric/underscore codes | Close Phase E public `/ready` & `/api/command-center` info-leak gap when `auth_enabled=False` |
| `backend/app/ais/pipeline.py` | Add `_to_utc_naive()`, guard empty `drift` with `ValueError`, treat JSON `"uncertainty_km": null` as `5.0`, wrap antimeridian longitude interpolation along shortest arc, guard `t1 == t0` | Fix edge-case crashes & 20,000 km antimeridian bug in Claude's `SlickPath` |
| `backend/app/scoring/attribution.py` | Guard `_trajectory_consistency_fraction()` and evidence bullet generation against `uncertainty_km` being `None` or `<= 0` | Prevent `ZeroDivisionError` / `TypeError` during candidate scoring |
| `backend/app/investigation/policy.py` | Update stale docstring `7%` → `4.0% [12 of 300]` | Match `full_pipeline_evaluation.json` and `MODEL_CARD.md` |
| `frontend/src/components/tabs/ReportTab.jsx` | Default missing `attribution_status` to `'Unknown'` instead of `'Evaluated'` | Avoid implying evaluation occurred when status is absent |
| `frontend/src/components/tabs/TimelineTab.jsx` | Replace leftover `'probable origin'` in empty state with `'oldest traced point'` | Complete Claude's `c703621` wording correction |
| `backend/tests/test_checkpoint_loading_is_safe.py` | Upgrade regex check to Python `ast.walk()` check asserting `weights_only=True` on every `torch.load` call (≥13 calls) | Eliminate regex blind spots |
| `backend/tests/test_antigravity_verification_regressions.py` | Add 6 backend regression tests covering CSV row cap, artifact summary allowlist, `SlickPath` edge cases, antimeridian wrapping, and zero/None uncertainty scoring | Prevent regressions |
| `frontend/src/test/antigravityVerification.test.jsx` | Add 2 frontend regression tests for `ReportTab` and `TimelineTab` wording | Prevent regressions |

## Verification After Upgrades

- **Affected backend tests (10 files):** `151 passed, 0 failed, 3 warnings` in `37.82s` (exit `0`).
- **Affected frontend tests (3 files):** `14 passed, 0 failed` in `26.11s` (exit `0`).
- **Frontend production rebuild (`npm run build`):** `751 modules transformed`, built in `253ms` (exit `0`).
