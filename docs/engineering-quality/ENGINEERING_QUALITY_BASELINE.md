# Marine Pollution Intelligence: quality before the work

**68.5 of 100.** This is the newest code at the start (`7f5ae7c`), including open pull requests. The public main branch is older and has more faults.

| Dimension | Points | Score |
|---|---|---|
| Functional correctness | 20 | 11 |
| Security and privacy | 15 | 12 |
| Reliability and fault tolerance | 15 | 11.5 |
| Architecture and maintainability | 15 | 10 |
| Test quality and verification | 15 | 11.5 |
| Performance and resources | 10 | 7.5 |
| Simplicity (little AI slop) | 5 | 2.5 |
| Documentation and operation | 5 | 2.5 |

Points are given for behaviour that was seen to work, not because a test, document or library exists. Allow about 5 points either way.

## What was wrong

| No. | Severity | Finding | Files |
|---|---|---|---|
| M1 | Critical | An anchored ship could outrank the ship that crossed the slick | backend/app/ais/pipeline.py, backend/app/scoring/attribution.py |
| M2 | Critical | The page named a "probable origin" that nobody knew | backend/app/investigation/orchestrator.py, frontend/src/components/tabs/TimelineTab.jsx |
| M3 | High | Sea routes crossed land | backend/app/routing/maritime_graph.py, land.py, avoidance_engine.py |
| M4 | Medium | Old slicks never expired, and database faults looked like "no hazard" | backend/app/routing/spill_provider.py |
| M5 | Medium | Model files were opened in a mode that can run hidden code | backend/app/ml/*.py (13 loaders) |
| M6 | High | Archived reports described things that never existed | docs/reports/, reports/audit/, MODEL_CARD.md |
| M7 | Low | Unused package and imports | backend/requirements.txt, 27 Python files |
| M8 | Medium | Validation split and leakage check are weak | backend/app/ml/dataset.py |
| M9 | Low | Drift turns the wrong way south of the equator | backend/app/drift/model.py |
| M10 | Medium | Bundled samples do not show the whole chain | backend/data/sample_sar/ |
| M11 | Medium | Very large files | backend/app/persistence/db.py (3,282 lines), main.py (2,884), investigation/orchestrator.py |
| M12 | Medium | No licence | repository root |

Causes and results are in the [final report](ENGINEERING_QUALITY_FINAL_REPORT.md).

## Evidence and limits

Work of 26 December 2026, on the branch `fix/engineering-excellence`, starting from commit `7f5ae7c` and checked at `5c32c55`. Nothing was deployed.
