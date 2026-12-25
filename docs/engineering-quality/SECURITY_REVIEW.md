# Marine Pollution Intelligence: security review

Threats considered: a hostile upload, a tampered model file, one user reading another user's case, and password guessing.

- Uploads are checked for type and size; cases belong to their owner; sign-in attempts are limited.
- Model files are opened only in PyTorch's safe mode, and a test keeps it that way.
- No secret was found in tracked files. Pattern matches were made-up test values and image data.
- 43 pinned Python packages were checked against the OSV database. One advisory applies: Pillow 13.0.0 (GHSA-rr9w-vmjp-9cg9, moderate) in ImageMath, which the app does not use. No fixed version is published yet.
- npm audit: 0 known issues.

## Findings

### M5. Model files were opened in a mode that can run hidden code (Medium, fixed)

- **Files:** backend/app/ml/*.py (13 loaders)
- **Cause:** torch.load was called with weights_only=False.
- **Fix:** All loaders use the safe mode. All ten bundled files load in it.
- **Check:** backend/tests/test_checkpoint_loading_is_safe.py

## Evidence and limits

Work of 26 December 2026, on the branch `fix/engineering-excellence`, starting from commit `7f5ae7c` and checked at `5c32c55`. Nothing was deployed. This was a code review with tests, not a penetration test. Nothing was attacked in production.
