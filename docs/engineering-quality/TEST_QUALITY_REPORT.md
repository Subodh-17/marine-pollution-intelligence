# Marine Pollution Intelligence: tests

| Suite | Result |
|---|---|
| Backend, whole suite | 1,542 passed, 61 skipped |
| Front end | 272 of 272 |
| Browser workflows (sign-in, analysis, report, restart recovery, phone sizes) | 5 of 5 |

Most skipped tests need a satellite dataset that is not in the repository, a PostgreSQL server or a Linux host. Detection accuracy on new real satellite passes was not measured in this work.

## Tests added or changed for each fix

| No. | Fault | Check |
|---|---|---|
| M1 | An anchored ship could outrank the ship that crossed the slick | backend/tests/test_slick_path_matching.py |
| M2 | The page named a "probable origin" that nobody knew | frontend/src/test/TimelineTab.test.jsx |
| M3 | Sea routes crossed land | backend/tests/test_maritime_routing.py |
| M4 | Old slicks never expired, and database faults looked like "no hazard" | backend/tests/test_maritime_routing.py |
| M5 | Model files were opened in a mode that can run hidden code | backend/tests/test_checkpoint_loading_is_safe.py |
| M6 | Archived reports described things that never existed | read against the code |
| M7 | Unused package and imports | full backend suite |

## Evidence and limits

Work of 26 December 2026, on the branch `fix/engineering-excellence`, starting from commit `7f5ae7c` and checked at `5c32c55`. Nothing was deployed.
