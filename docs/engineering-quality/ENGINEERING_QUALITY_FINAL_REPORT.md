# Marine Pollution Intelligence: final quality report

**Quality 68.5 → 78.5 of 100. AI slop 40 → 32.5** (lower is better). 7 findings fixed, 5 left. Critical left: 0. High left: 0.

| Dimension | Points | Before | After | Reason |
|---|---|---|---|---|
| Functional correctness | 20 | 11 | 15.5 | Ship matching and sea routes gave wrong results; both are corrected. Detection quality is measured, but the validation split is weak. |
| Security and privacy | 15 | 12 | 13 | Ownership checks, salted passwords, sign-in limits. Model files can no longer run hidden code. |
| Reliability and fault tolerance | 15 | 11.5 | 13 | Old slicks expire, and a database fault is reported instead of looking like "no hazard". Jobs recover after a restart. |
| Architecture and maintainability | 15 | 10 | 10 | Clear packages, but several files of 2,000 to 3,300 lines and one function of about 1,100 lines. Not changed. |
| Test quality and verification | 15 | 11.5 | 13 | 1,542 backend tests, 272 front-end tests and 5 browser workflows. New tests check the rules that were wrong. |
| Performance and resources | 10 | 7.5 | 7.5 | 0.42 s per 512 x 512 image on CPU. The free host needs about 25 s to wake. |
| Simplicity (little AI slop) | 5 | 2.5 | 3 | Unused imports and one unused package removed. Long files and many audit-style test names remain. |
| Documentation and operation | 5 | 2.5 | 3.5 | Model card rewritten to match the code; old reports carry a warning. No licence. |
| **Total** | **100** | **68.5** | **78.5** | |

Both scores use the same scale. Allow about 5 points either way. The same reviewer fixed the code and scored it, so an outside check would add confidence.

## Hosting

**Operational with free-tier limitations.** Page and API answer; the API sleeps and needs about 25 s to wake. The live site still runs older code with the ship-matching and land-crossing faults described here. They are fixed only on this branch.

## Fixed

### M1. An anchored ship could outrank the ship that crossed the slick (Critical, fixed)

- **Files:** backend/app/ais/pipeline.py, backend/app/scoring/attribution.py
- **Cause:** Ships were compared with one point: where the slick was 24 hours earlier.
- **Fix:** Each ship position is compared with where the slick was at that hour. Course and behaviour count only as far as place and time fit.
- **Check:** backend/tests/test_slick_path_matching.py

### M2. The page named a "probable origin" that nobody knew (Critical, fixed)

- **Files:** backend/app/investigation/orchestrator.py, frontend/src/components/tabs/TimelineTab.jsx
- **Cause:** The drift model stops after 24 hours, and that end point was presented as the origin.
- **Fix:** The text now says "oldest traced point".
- **Check:** frontend/src/test/TimelineTab.test.jsx

### M3. Sea routes crossed land (High, fixed)

- **Files:** backend/app/routing/maritime_graph.py, land.py, avoidance_engine.py
- **Cause:** The graph had no land check: 27 of 55 port pairs crossed it.
- **Fix:** Legs over land are rejected. An impossible route returns 422 instead of a straight line.
- **Check:** backend/tests/test_maritime_routing.py

### M4. Old slicks never expired, and database faults looked like "no hazard" (Medium, fixed)

- **Files:** backend/app/routing/spill_provider.py
- **Cause:** Missing age limit, and errors were swallowed.
- **Fix:** Slicks older than 7 days are left out; an unreadable database returns 503.
- **Check:** backend/tests/test_maritime_routing.py

### M5. Model files were opened in a mode that can run hidden code (Medium, fixed)

- **Files:** backend/app/ml/*.py (13 loaders)
- **Cause:** torch.load was called with weights_only=False.
- **Fix:** All loaders use the safe mode. All ten bundled files load in it.
- **Check:** backend/tests/test_checkpoint_loading_is_safe.py

### M6. Archived reports described things that never existed (High, fixed)

- **Files:** docs/reports/, reports/audit/, MODEL_CARD.md
- **Cause:** Generated reports were never checked against the code.
- **Fix:** Model card rewritten from the code (eight factors, two networks). The archive starts with a warning.
- **Check:** read against the code

### M7. Unused package and imports (Low, fixed)

- **Files:** backend/requirements.txt, 27 Python files
- **Cause:** networkx was replaced by own code but stayed listed.
- **Fix:** Removed.
- **Check:** full backend suite

## Not fixed

### M8. Validation split and leakage check are weak (Medium, open)

- **Files:** backend/app/ml/dataset.py
- **Cause:** Images are split one by one, not by satellite pass, so two crops of one pass can land on both sides.
- **Status:** Documented in the model card. A fair figure needs a new split and retraining.

### M9. Drift turns the wrong way south of the equator (Low, open)

- **Files:** backend/app/drift/model.py
- **Cause:** The wind deflection has one fixed sign.
- **Status:** Documented. The app covers Indian waters.

### M10. Bundled samples do not show the whole chain (Medium, open)

- **Files:** backend/data/sample_sar/
- **Cause:** The samples have no matching ship data.
- **Status:** Needs real or clearly labelled sample data.

### M11. Very large files (Medium, open)

- **Files:** backend/app/persistence/db.py (3,282 lines), main.py (2,884), investigation/orchestrator.py
- **Cause:** Grew phase by phase.
- **Status:** Left alone: a split changes much and fixes nothing a user sees.

### M12. No licence (Medium, open)

- **Files:** repository root
- **Cause:** The owner has not chosen one.
- **Status:** Owner's decision.

## Remaining risks

The live site still has findings M1 to M4. Pull request 23 should not be merged without this branch, because it applies the old ship ranking to real ship files.

## Tests

| Suite | Result |
|---|---|
| Backend, whole suite | 1,542 passed, 61 skipped |
| Front end | 272 of 272 |
| Browser workflows (sign-in, analysis, report, restart recovery, phone sizes) | 5 of 5 |

Most skipped tests need a satellite dataset that is not in the repository, a PostgreSQL server or a Linux host. Detection accuracy on new real satellite passes was not measured in this work.

## Commits

- `47cf8bb` fix(ais,routing): compare ships with the slick's own path, keep routes off land
- `c703621` docs(ui,reports): say 'oldest traced point' instead of 'probable origin', rewrite the model card
- `6d1f1d9` fix(security): open model files only in PyTorch's safe mode
- `5c32c55` refactor: remove unused imports from the application code

65 files changed, 744 insertions(+), 899 deletions(-). The list of files: `git diff --stat 7f5ae7c..5c32c55`.

See also: [before](ENGINEERING_QUALITY_BASELINE.md), [AI slop](AI_SLOP_AUDIT.md), [security](SECURITY_REVIEW.md), [architecture](ARCHITECTURE_REVIEW.md), [performance](PERFORMANCE_REVIEW.md), [tests](TEST_QUALITY_REPORT.md).

## Evidence and limits

Work of 26 December 2026, on the branch `fix/engineering-excellence`, starting from commit `7f5ae7c` and checked at `5c32c55`. Nothing was deployed.
