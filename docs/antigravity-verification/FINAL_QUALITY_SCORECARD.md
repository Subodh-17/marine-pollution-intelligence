# Final Quality Scorecard

Independent rubric scoring (0–100, higher is better) and AI-slop scoring (0–100, lower is better). Antigravity scores were computed independently from direct code inspection and test execution — not copied from Claude's report.

| Dimension | Max | Claude Self-Score (`2b41e25`) | Antigravity Verified (`2b41e25`) | Antigravity Upgraded (`audit/antigravity-excellence`) | Basis |
| --- | ---: | ---: | ---: | ---: | --- |
| Functional correctness | 20 | 15.5 | 14.5 | 15.5 | `47cf8bb` physics & 55/55 routing verified, minus `SlickPath`/uncertainty/antimeridian edge bugs & wording leftovers (fixed → +1.0). M8/M9/coarse coastline remain. |
| Security and privacy | 15 | 13.0 | 12.0 | 13.0 | 10/10 checkpoints load safely, `npm audit` 0 issues. Deducted for open CSV row cap & `auth_enabled=False` artifact summary leak (both fixed → +1.0). |
| Reliability and fault tolerance | 15 | 13.0 | 12.5 | 13.0 | Strong atomicity, recovery, 7-day hazard TTL & 503 on DB fault. Edge-case crashes fixed (+0.5); minor `list`/`load` race remains. |
| Architecture and maintainability | 15 | 10.0 | 9.5 | 9.5 | Clean package boundaries and 27/27 module imports, but 4 monolith files (2,086–3,282 LOC) and 281s single test remain. |
| Test quality and verification | 15 | 13.0 | 12.5 | 13.0 | 1,542 backend + 272 frontend verified passing. Upgraded regex checkpoint test to AST + added 8 regression tests (+0.5). |
| Performance and resources | 10 | 7.5 | 8.0 | 8.0 | Independent ONNX `detect()` is `0.090–0.093s` (load `0.124s` post-import), build `2.29s` (`297.89 kB` gzip JS / 6 files), live `/health` `0.25s`, `/ready` `5.86s`. |
| Simplicity (little AI slop) | 5 | 3.0 | 3.0 | 3.0 | `networkx` and unused imports cleanly removed, crisp 83-line `MODEL_CARD.md`; monoliths & milestone test sprawl remain. |
| Documentation and operation | 5 | 3.5 | 3.0 | 3.5 | `MODEL_CARD.md` matches evaluation JSON verbatim; minor outdated live-deploy claim in Claude docs, stale `policy.py` `7%`, `'Evaluated'`/`'probable origin'` leftovers (code/UI fixed → +0.5). No `LICENSE` (M12). |
| **Total** | **100** | **78.5** | **75.0** | **78.5** | |

## AI-Slop Score (0–100, lower is better)

| Evaluator / State | AI-Slop Score | Notes |
| --- | ---: | --- |
| Claude baseline (`7f5ae7c`, claimed) | 40.0 | Not independently re-scored at `7f5ae7c` |
| Claude post-work (`2b41e25`, claimed) | 32.5 | Self-assessed |
| **Antigravity independent (`2b41e25`)** | **34.5** | Adjusted upward for missed `'Evaluated'`/`'probable origin'` copy, stale `7%` docstring, regex-only test, `"five files"` vs 6 JS chunks, outdated live-deploy note |
| **Antigravity upgraded (`audit/antigravity-excellence`)** | **32.0** | Misleading fallbacks, stale docstring, and brittle regex check removed with minimal code delta |
