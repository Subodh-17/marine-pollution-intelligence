# Claude Change Audit (`7f5ae7c..2b41e25`)

Every commit and functional file group introduced by Claude on `fix/engineering-excellence` was inspected against `7f5ae7c`.

## Commit Classification

| Commit | Summary | Classification | Independent Assessment |
| --- | --- | --- | --- |
| `47cf8bb` | Compare ships with the slick's own path (`SlickPath`), gate secondary factors by place/time, add `land.py` & hazard TTL/503 | **REAL FIX — WITH EDGE-CASE GAPS** | Major genuine improvement to attribution physics and sea routing. However, introduced/left edge-case crashes (`from_drift({})`, mixed naive/aware timestamps, `uncertainty_km=0/None`, antimeridian midpoint `0.0°`), and missed Phase E residual gaps. |
| `c703621` | Say "oldest traced point" instead of "probable origin", rewrite `MODEL_CARD.md`, drop `networkx`, add historical archive banner | **REAL FIX — MINOR LEFTOVER** | `MODEL_CARD.md` shrunk ~470 lines and matches `full_pipeline_evaluation.json` exactly. Missed `TimelineTab.jsx:24` empty-state `"probable origin"` and `ReportTab.jsx:170` `"Evaluated"`. |
| `6d1f1d9` | Enforce `weights_only=True` across 13 `torch.load` call sites + add `test_checkpoint_loading_is_safe.py` | **REAL FIX — WEAK GUARD TEST** | All 10/10 bundled `.pt`/`.pth` checkpoints genuinely load cleanly under `weights_only=True`. Guard test used a brittle regex instead of AST parsing. |
| `5c32c55` | Remove unused imports across 27 Python files | **SAFE CLEANUP** | 27/27 modified modules import cleanly with zero broken runtime, lazy, or re-export imports. |
| `2b41e25` | Add 7 reports under `docs/engineering-quality/` | **MOSTLY ACCURATE — MINOR DRIFT** | Accurate test counts and factual findings. Minor issues: JS chunk count (`5` vs actual `6`), live deployment statement outdated post-PR #26 merge, and Phase E residual gaps not flagged. |

## Deep-Dive Audits

### 1. Slick-Path AIS Comparison (`47cf8bb`: `pipeline.py`, `attribution.py`, `adapters.py`, `orchestrator.py`, `main.py`)
- **Geodesic math & units:** Uses WGS84 spherical `haversine_km` (km) and `initial_bearing_deg` (deg). Correct units and great-circle distance.
- **Temporal ordering & gating:** Investigation window is `[path.start - window_hours, path.end]`, excluding post-image vessels (physically sound: ships arriving after capture cannot have caused the observed slick). Secondary factors are gated by `prox_frac` (temporal) and `prox_frac * temp_frac` (other 6 factors), preventing anchored ships far away from outranking passing ships.
- **Approach heading:** Measures bearing before closest approach (`_APPROACH_HOURS = 2.0`), skipping stationary vessels (`< 1.0 kn`). Sound geometry.
- **Confirmed bugs found & fixed on `audit/antigravity-excellence`:**
  1. `SlickPath.from_drift({})` raised `IndexError` instead of `ValueError`.
  2. Mixed naive + timezone-aware timestamps raised `TypeError` during `sorted()` / comparison (whereas `adapters.py:_parse_timestamp` always returns naive UTC).
  3. `"uncertainty_km": null` in JSON bypassed `p.get("uncertainty_km", 5.0)` and returned `None`, crashing `_trajectory_consistency_fraction` with `TypeError`.
  4. `uncertainty_km=0` crashed `_trajectory_consistency_fraction` with `ZeroDivisionError`.
  5. Antimeridian interpolation between `179.5°` and `-179.5°` returned `0.00°` instead of `±180.00°` (~20,000 km error).
  6. Residual note (unmodified, low risk): `match_ships` passes `path.points[-1][1:3]` as detection location; on legacy cases lacking `observed`, that falls back to the oldest point.

### 2. Land-Mask Maritime Routing (`47cf8bb`: `land.py`, `maritime_graph.py`, `avoidance_engine.py`, `spill_provider.py`, `db.py`)
- **Exhaustive port-pair check:** **55/55** port pairs routed cleanly with **0 land crossings** and **0 unexpected failures**; **0 ports** lie inside land polygons.
- **Polygon intersection:** `segment_intersects_polygon` checks both `point_in_polygon` (endpoints) and edge intersections, with length-scaled collinearity tolerance (`1e-9`).
- **Coast-hugging spill bypass:** Tested Mumbai→Goa with a coastal slick + 5 NM buffer; cleanly raised `NoSeaRoute` → HTTP `422` instead of drawing a line over land. Both `/api/routes/plan` and `/api/routes/compare` return `422`.
- **Origin/destination inside slick:** Excluded from `avoidable` graph removal, while `_build_route_summary` still checks against full `buffered_polygons` / `raw_polygons`, so `intersects_spill=True` and `safety_buffer_maintained_nm=0.0` are reported honestly. (Minor P3 note: `recommended_route_type` still reports `"spill_avoiding"` even when `intersects_spill=True`.)
- **Known limitation (documented):** `land.py` holds 5 hand-drawn coarse polygons (South Asia/Malay Peninsula, Arabian Peninsula, Sri Lanka, Adam's Bridge, Sumatra). Small islands (e.g., Lakshadweep, Maldives, Andamans, Socotra) and bathymetry are not represented.
- **Hazard TTL & DB errors:** 7-day `MAX_HAZARD_AGE` and `HazardDataUnavailable` → HTTP `503` work properly. (Minor P3 race: if a row is deleted between `list_investigations` and `load_investigation`, `inv_data is None` returns 503.)

### 3. PyTorch `weights_only=True` (`6d1f1d9`)
Directly loaded all **10/10** bundled checkpoints in `backend/data/ml_checkpoints/`:
- `classifier_checkpoint.pth` (307,929 B) — OK (83.4 ms)
- `classifier_real_best.pth` (105,111 B) — OK (11.7 ms)
- `classifier_real_last.pth` (105,111 B) — OK (9.7 ms)
- `classifier_real_promoted.pth` (1,205,941 B) — OK (14.3 ms)
- `spill_unet.pt` (499,010 B) — OK (16.2 ms)
- `spill_unet_real_best.pt` (499,049 B) — OK (15.6 ms)
- `spill_unet_real_last.pt` (499,049 B) — OK (16.6 ms)
- `spill_unet_real_promoted.pt` (499,049 B) — OK (15.0 ms)
- `v2_seed2026/classifier_real_best.pth` (3,597,037 B) — OK (27.6 ms)
- `v2_seed2026/classifier_real_last.pth` (3,597,037 B) — OK (45.8 ms)

No checkpoint loading regression was introduced. `test_checkpoint_loading_is_safe.py` was upgraded from regex to AST parsing on `audit/antigravity-excellence`.

### 4. UI & Model Card Wording (`c703621`)
- All outputs remain strictly model/detector-driven; human-review separation is intact.
- `CONFIRMED_OIL_ATTRIBUTION` in `DashboardTab.jsx:732` is an intentional, documented legacy alias for `ATTRIBUTION_PERMITTED` (confirmed in `policy.py:323`, `spill_provider.py:45`, `navigationHazard.js:16`, and `navigationHazard.test.jsx:36`).
- Missed leftovers fixed: `ReportTab.jsx:170` (`'Evaluated'` → `'Unknown'`), `TimelineTab.jsx:24` (`'probable origin'` → `'oldest traced point'`), and `policy.py:11` docstring (`7%` → `4.0% [12 of 300]`).
