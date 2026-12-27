# Regression and Security Report

## Phase E Residual Gaps Audit

| Residual Item | Status on `2b41e25` (Claude) | Status on `audit/antigravity-excellence` | Evidence |
| --- | --- | --- | --- |
| `_sanitize_public_artifact_summary` when `auth_enabled=False` (`backend/app/main.py:410-429`) | **OPEN (P2 Security)** — Used a denylist (`pop("offending_lease_file")`, `pop("warnings")`), leaking `offending_investigation_id`, `referenced_count`, `referenced_bytes`, `unreferenced_count`, `total_bytes`, `max_mb`, `corrupt_count`, `missing_referenced_count`, `pending_lease_refs`, `lease_protected_count`, `owner_liveness_skips`, `max_expired_live_pin_seconds`, `long_lived_lease_warning_seconds`, `audit_ms`, and arbitrary `reason` strings via `_public_artifact_warning`. | **FIXED** — Always returns the strict allowlist regardless of `auth_enabled`, and `_public_artifact_warning` only passes through lowercase alphanumeric/underscore `reason` tokens. | `test_public_artifact_summary_uses_allowlist_when_auth_disabled` (PASS) + existing `test_bug02_authz_hardening.py` (32/32 PASS) & `test_cp01_6e_integrity_hardening.py` (10/10 PASS) |
| `POST /api/ais/upload` / `GenericCSVAISAdapter.read()` row cap (`backend/app/ais/adapters.py:111-121`) | **OPEN (P1 DoS/OOM)** — Neither `GenericCSVAISAdapter.read()` nor `MarineCadastreAISAdapter.read()` passed `max_rows_scanned=MAX_CSV_ROWS_SCANNED`. Three production callers (`orchestrator.py:1093`, `main.py:2411`, `main.py:2570`) read files uploaded via `POST /api/ais/upload` with no row limit. | **FIXED** — Both adapters now pass `max_rows_scanned=MAX_CSV_ROWS_SCANNED` (`250,000`). Raises `_CSVRowLimitExceeded` (subclass of `ValueError`, already mapped to HTTP `400` in `main.py`). | `test_csv_adapters_enforce_row_cap` (PASS) + `test_ships_from_file.py` (20/20 PASS) |
| `ReportTab.jsx:170` missing `attribution_status` fallback | **OPEN (P2 Misleading UI)** — Defaulted to `'Evaluated'` when `ais_summary.attribution_status` was missing/null. | **FIXED** — Now defaults to `'Unknown'`. | `antigravityVerification.test.jsx` (PASS) |
| `DashboardTab.jsx:732` `CONFIRMED_OIL_ATTRIBUTION` badge check | **INTENTIONAL LEGACY ALIAS (Not a bug)** — Confirmed as documented legacy synonym for `ATTRIBUTION_PERMITTED` across `policy.py:323`, `spill_provider.py:45`, `navigationHazard.js:16`, and tested in `navigationHazard.test.jsx:36`. | Preserved untouched to maintain backwards compatibility with older persisted rows. | Source & test cross-check |

## Additional Regressions & Edge Cases Found in Claude's Changes

| ID | Severity | Location | Issue | Resolution |
| --- | --- | --- | --- | --- |
| AG-1 | P1 | `backend/app/ais/pipeline.py` | `SlickPath.from_drift({})` raised `IndexError` on empty drift dicts | Raises `ValueError("Drift data contains no positions to build a slick path.")` |
| AG-2 | P1 | `backend/app/ais/pipeline.py` | Mixed naive and timezone-aware timestamps raised `TypeError` | Added `_to_utc_naive()` normalizing aware timestamps to naive UTC (matching `adapters.py`) |
| AG-3 | P1 | `backend/app/ais/pipeline.py` + `scoring/attribution.py` | `uncertainty_km=0` caused `ZeroDivisionError`; explicit JSON `"uncertainty_km": null` caused `TypeError` | Defaulted `None` to `5.0` in `from_drift()`; added safe `unc is None or unc <= 0` guards in `attribution.py` |
| AG-4 | P2 | `backend/app/ais/pipeline.py` | Antimeridian longitude interpolation returned `0.00°` between `179.5°` and `-179.5°` | Wrapped longitude delta along shortest arc (`±180°`) |
| AG-5 | P2 | `frontend/src/components/tabs/TimelineTab.jsx:24` | Empty-state copy still read `"probable origin"` | Updated to `"oldest traced point"` |
| AG-6 | P2 | `backend/app/investigation/policy.py:11` | Stale docstring cited `"7%"` false alarm rate instead of measured `4.0% (12 of 300)` | Updated docstring to match `full_pipeline_evaluation.json` and `MODEL_CARD.md` |
| AG-7 | P3 | `backend/tests/test_checkpoint_loading_is_safe.py` | Brittle regex could miss `torch.load(...)` calls not preceded by `=` or `(` | Replaced with `ast.walk()` enforcing `weights_only=True` keyword literal on every `torch.load` call (≥13 calls checked) |

## Remaining Open Risks (Deferred / Out of Scope)
- **Live Render durability:** `/ready` reports `EPHEMERAL_INLINE_FALLBACK` (`DATABASE_URL` without durable `ARTIFACTS_DIR`). Infrastructure configuration issue, not code.
- **ML validation split (M8):** Image-level rather than satellite-pass split; requires dataset re-split and retraining.
- **Southern Hemisphere drift sign (M9):** Fixed wind deflection sign; documented for Northern Hemisphere / Indian waters.
- **Coarse land mask:** Only 5 hand-drawn polygons; small islands and bathymetry absent.
- **Monolith file size (M11):** `db.py` (3,282 LOC), `artifacts.py` (2,925 LOC), `main.py` (2,880 LOC), `orchestrator.py` (2,086 LOC).
- **Missing `LICENSE` (M12):** Owner decision required.
- **Python dependency advisory:** Claude reported Pillow 13.0.0 (`GHSA-rr9w-vmjp-9cg9`, moderate, `ImageMath`, unused). Not independently re-queried against OSV in this run.
- **Minor race condition:** `spill_provider.py:786-788` returns 503 if an investigation row is deleted between `list_investigations` and `load_investigation`.
- **Minor UI/UX note:** `avoidance_engine.py:400` keeps `recommended_route_type="spill_avoiding"` even when `intersects_spill=True` (when origin/destination sits inside a slick).
- **Test suite speed & React warnings:** One lease-atomicity test takes `281.25s`; several Vitest tests emit `not wrapped in act(...)` warnings.
