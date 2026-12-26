# Marine Pollution Intelligence: architecture review

FastAPI back end with ONNX Runtime, React and Leaflet front end, SQLite or PostgreSQL storage.

**Good:** detection, drift, ships, scoring and routing are separate packages. Saving is atomic, and interrupted jobs are recovered.

**Weak:** run_investigation is one function of about 1,100 lines, and db.py, artifacts.py and main.py have 2,800 to 3,300 lines each. The land check uses a simplified coastline and will miss small islands.

## Findings

### M4. Old slicks never expired, and database faults looked like "no hazard" (Medium, fixed)

- **Files:** backend/app/routing/spill_provider.py
- **Cause:** Missing age limit, and errors were swallowed.
- **Fix:** Slicks older than 7 days are left out; an unreadable database returns 503.
- **Check:** backend/tests/test_maritime_routing.py

### M11. Very large files (Medium, open)

- **Files:** backend/app/persistence/db.py (3,282 lines), main.py (2,884), investigation/orchestrator.py
- **Cause:** Grew phase by phase.
- **Status:** Left alone: a split changes much and fixes nothing a user sees.

## Evidence and limits

Work of 26 December 2026, on the branch `fix/engineering-excellence`, starting from commit `7f5ae7c` and checked at `5c32c55`. Nothing was deployed.
