# Marine Pollution Intelligence: AI slop

**Before 40, after 32.5** (0 is clean, 100 is worst). AI slop means code, text or claims that add volume but no value.

| Part | Most possible | Before | After |
|---|---|---|---|
| Look and wording | 15 | 5 | 4.5 |
| Substance behind the claims | 25 | 9 | 6 |
| Code | 20 | 8 | 7 |
| Documents | 15 | 11 | 8.5 |
| Usefulness | 15 | 4.5 | 4.5 |
| Engineering habits | 10 | 2.5 | 2 |

## Findings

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

### M11. Very large files (Medium, open)

- **Files:** backend/app/persistence/db.py (3,282 lines), main.py (2,884), investigation/orchestrator.py
- **Cause:** Grew phase by phase.
- **Status:** Left alone: a split changes much and fixes nothing a user sees.

### M12. No licence (Medium, open)

- **Files:** repository root
- **Cause:** The owner has not chosen one.
- **Status:** Owner's decision.

Safety checks, validation, tests and useful documents were not removed to lower the score.

## Evidence and limits

Work of 26 December 2026, on the branch `fix/engineering-excellence`, starting from commit `7f5ae7c` and checked at `5c32c55`. Nothing was deployed. The score is a judgement; allow about 7 points either way. Unused imports were found with ruff.
