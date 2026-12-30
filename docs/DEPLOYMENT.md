# Deployment Guide

Deploying the React/Vite frontend to **Vercel** and the FastAPI backend to
**Render** (or any equivalent VPS/PaaS that runs a long-lived process -
Railway, Fly.io, a plain systemd unit on a VPS, etc. all work the same
way, since none of this depends on a Render-specific feature).

**Live setup.** The website runs on Vercel and builds from every commit on `main`. The API runs on
Render's free plan with an external PostgreSQL database; automatic deploys are off, so it is deployed
by hand after CI has passed. This differs from `render.yaml`, which describes a paid service with a disk.

If you don't need any of this - the demo runs entirely on localhost
with zero cloud dependency - see the root `README.md`'s "Run it on your computer"
instead. Nothing here is required for the local demo to work.

---

## 1. Architecture summary

```
 ┌─────────────────────┐        HTTPS         ┌──────────────────────────┐
 │  Vercel              │  ──────────────────▶ │  Render (or any VPS)     │
 │  React/Vite static   │   VITE_API_BASE_URL   │  FastAPI + uvicorn       │
 │  build (frontend/)   │ ◀──────────────────── │  (backend/)              │
 └─────────────────────┘     JSON responses     └────────────┬─────────────┘
                                                               │
                                                    DATABASE_URL (optional)
                                                               │
                                                               ▼
                                                  ┌──────────────────────┐
                                                  │  PostgreSQL          │
                                                  │  (Render/Neon/etc.)  │
                                                  │  - or SQLite file on │
                                                  │    Render's own disk │
                                                  │    if you skip this  │
                                                  └──────────────────────┘
```

Two independently-deployed services, talking over plain HTTPS/JSON - no
shared filesystem, no server-side rendering, no WebSocket dependency.

---

## 2. Backend on Render

### Build & start commands

| Setting | Value |
|---|---|
| Root directory | `backend` |
| Python runtime | `3.11` (`PYTHON_VERSION=3.11.11` in `render.yaml`, matching `.github/workflows/ci.yml`) |
| Build command | `pip install -r requirements.txt -r requirements-postgres.txt` (`requirements-dev.txt` separates `pytest` for dev/CI only). **Do not add `-r requirements-ml.txt`** - that installs PyTorch, which production does not need and Render Free cannot fit; ML inference runs on ONNX Runtime CPU from the base requirements - see §5 |
| Start command | `uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1` (**single-worker / single-instance only** while using SQLite; see §2 durability notes below) |
| Persistent disk (SQLite interim) | Mount `/var/data` (`2 GB`, `render.yaml` `disk:`) with `DATABASE_PATH=/var/data/app.db`, `ARTIFACTS_DIR=/var/data/artifacts`, `DATABASE_MANDATORY=true` |
| Health check path | `/health` |

`$PORT` is injected by Render (and most PaaS providers) at runtime - do
not hardcode a port. `--host 0.0.0.0` is required; the local-dev default
of binding only to `127.0.0.1` (see `vite.config.js`'s comment on this
exact IPv4/IPv6 distinction) would make the service unreachable from
Render's own load balancer.

### Environment variables

Copy the relevant lines from the repo root's `.env.example`. At minimum
for a working deployment:

| Variable | Example / recommended production value | Why |
|---|---|---|
| `APP_ENV` | `production` | Enforces fail-fast auth checks (`AUTH_ENABLED=true`, real `AUTH_SECRET_KEY`), disables demo-user auto-seeding, disables public self-registration by default, and strips `localhost` from CORS allowlists. |
| `PYTHON_VERSION` | `3.11.11` | Matches tested CI Python 3.11 toolchain. |
| `CORS_ALLOWED_ORIGINS` | `https://marine-pollution-intelligence.vercel.app,https://marine-pollution-intelligence-sih.vercel.app` | **Never include `*` or `localhost`/`127.0.0.1` in production** - see §4. Comma-separate explicit HTTPS origins only. |
| `DATABASE_ENABLED` | `true` | Keeps investigations across restarts/redeploys. |
| `DATABASE_MANDATORY` | `true` (in `render.yaml`) | Refuses silent ephemeral in-memory fallback in production if the DB volume is missing/unhealthy. |
| `DATABASE_PATH` | `/var/data/app.db` | Points SQLite at the Render persistent disk mount (`/var/data`), surviving redeploys. |
| `ARTIFACTS_DIR` | `/var/data/artifacts` | Stores decoupled PNG artifacts & lease state on the same local durable disk as SQLite. |
| `DATABASE_URL` | `postgresql://user:pass@host:5432/dbname` | Only if using separately validated PostgreSQL (§3) instead of single-instance SQLite on `/var/data`. |
| `AUTH_ENABLED` | `true` (default in `APP_ENV=production`) | Fails closed on private API, investigation, upload, imagery, and report routes. |
| `AUTH_SECRET_KEY` | Platform secret (`sync: false` in `render.yaml`) | **Mandatory** when `AUTH_ENABLED=true` in production; startup fails fast (`RuntimeError`) if missing, too short (<16 chars), or equal to the insecure default. |
| `AUTH_ALLOW_REGISTRATION` | `false` (default in `APP_ENV=production`) | Disables unapproved self-registration in production. |
| `MAX_UPLOAD_SIZE_MB` | `50` (default) or lower for a memory-constrained instance | See §7. |

Everything else in `.env.example` has a working default and does not need
to be set for a basic deployment.

**Production durability, SQLite single-instance constraint, bootstrap, off-instance backup, proxy trust, migration, and rollback:**
- **Persistent disk & off-instance backup blocker:** `render.yaml` attaches a Render persistent disk mounted at `/var/data` (`DATABASE_PATH=/var/data/app.db`, `ARTIFACTS_DIR=/var/data/artifacts`, `DATABASE_MANDATORY=true`). Render persistent disks do NOT support horizontal autoscaling (>1 instance) and a single attached disk does NOT protect against host/volume loss. **No external off-instance backup bucket/target is preconfigured in `render.yaml`**, so production off-instance backups remain **blocked/unconfigured** until an operator wires an off-instance destination (object storage + `/var/data/artifacts` sync).
- **Single-worker / single-instance rule:** Keep `--workers 1` and instance count `= 1` when running SQLite, local artifact file locks, and process-local login throttling (`render.yaml` sets `--workers 1`). Never mount `/var/data` over multi-host NFS/SMB.
- **Trusted proxy headers (fail closed by default):** `render.yaml` sets `TRUST_PROXY_HEADERS=false`. Only enable `TRUST_PROXY_HEADERS=true` together with an explicit `TRUSTED_PROXY_IPS` CIDR/IP allowlist verified for your Render/CDN edge and matching `TRUSTED_PROXY_HOPS`; an empty `TRUSTED_PROXY_IPS` fails closed and ignores forwarded headers.
- **First-time SQLite bootstrap (operator shell only):** Normal `APP_ENV=production` startup **never** creates a missing mandatory database even if `DATABASE_CREATE_IF_MISSING` lingers in the environment. On first deployment with an empty `/var/data` mount, open a one-off Render shell and run:
  `python -m app.persistence.bootstrap --confirm-path /var/data/app.db`
  This atomically creates `/var/data/app.db`, writes `/var/data/.app.db.bootstrap.json` plus internal `persistence_meta['bootstrap_state']`, and fails closed if run against an already-marked wiped disk or mismatched path.
- **Consistent backups, local staging vs off-instance durable backup & restore drill:** Use `python -m app.persistence.backup --dest <OFF_INSTANCE_DIR> --keep 7` (uses `sqlite3.Connection.backup()`, runs `PRAGMA integrity_check`, promotes atomically, and prunes old snapshots only after the new backup verifies). Writing backups onto the same disk/filesystem is **local staging only** and is refused by default unless `--allow-local-staging` is passed while staging before upload to external object storage (paired with `/var/data/artifacts`). Before upgrades or during periodic restore drills: verify restored copies with `PRAGMA integrity_check`, restore both database + matching `/var/data/artifacts` tree to a clean directory, and validate with `python -m app.persistence.bootstrap --confirm-path /var/data/app.db --adopt-existing` + `python -m app.persistence.audit --deep`.
- **Restart / rollback:** On redeploy/restart, `init_db()` validates schema + indexes + bootstrap metadata and `recover_interrupted_jobs()` reconciles any incomplete operations against committed investigations without losing completed results.
- **PostgreSQL option:** Kept as a separately validated migration target via `DATABASE_URL` + `requirements-postgres.txt` (do NOT add placeholder Postgres URLs to `render.yaml`; see `N6` note below regarding artifact retention under Postgres).
- **Legacy `anonymous` ownership release blocker:** Existing investigations created while `AUTH_ENABLED=false` carry `owner='anonymous'` and are intentionally blocked (`404`) once `AUTH_ENABLED=true` (`app/auth.py::check_ownership`). Do NOT enable production auth over pre-existing legacy rows without an approved operator ownership-assignment migration plan.

**SAR Imagery Artifacts on Render (`CP-01` / `CP-01.1`):** When `DATABASE_URL`
(PostgreSQL) is configured **without** an explicit durable `ARTIFACTS_DIR`
(note: the included `render.yaml` attaches no persistent disk), decoupling to
container-local disk is automatically disabled (`/ready` shows `STORED_IN_DATABASE`) so
persisted Postgres investigations retain inline PNG imagery across Render
redeploys rather than hitting dangling 404s. Only set `ARTIFACTS_DIR` alongside
`DATABASE_URL` when pointing at a mounted durable volume (or a future external
object-storage phase).

**Artifact Lease & Owner-Liveness Lock Scope (`CP-01.6C` / `CP-01.6D` / `CP-01.6E`):** The artifact
store uses same-host local OS file locks (`<ARTIFACTS_DIR>/.retention.lock`, `.leases.lock`, and
per-lease `.leases/<lease_id>.owner.lock` via `msvcrt.locking` on Windows and `fcntl.flock`
plus fork-safe child fd cleanup via `os.register_at_fork` on POSIX) to protect in-flight and
suspended lease owners across local worker processes. Multi-host nodes or network filesystems
(NFS/SMB) are **not** supported by file locking and are not claimed safe. During upgrades, all
worker processes sharing `ARTIFACTS_DIR` must be restarted together so every process runs a
compatible owner-liveness locking and `persistence_meta` write-sequence protocol. Mixed-version
rolling deployments where older workers commit without incrementing `persistence_meta['write_seq']`
must not overlap with pruning: whenever `persistence_meta` is missing, `get_persisted_db_write_seq()`
reports an explicit unavailable/degraded state `(None, False)` rather than a healthy `0`, and
`prune_artifacts()` defers deletion safely until explicit writable schema initialization runs and all
active workers support compatible sequence tracking. While an active owner process stays alive (even if
paused longer than TTL), its owner-liveness lock keeps committed/in-flight blobs protected;
`expires_at` governs abandoned cleanup after owner exit/crash and fail-closed `renew`/`extend`
expiry checks (`renew` preserves any higher existing expiry floor monotonically). Unowned
`.owner.lock` orphan cleanup unlinks a lock file only after an authoritative OS lock acquisition
succeeds (`OWNER_STATE_FREE`).

* **`OWNER_STATE_UNKNOWN` & `OWNER_STATE_MISSING` Semantics:** Permission errors (`EACCES`),
  unexpected I/O failures, non-regular/corrupt lock files (`OWNER_STATE_UNKNOWN`), **and** a missing
  `<lease_id>.owner.lock` while `<lease_id>.json` still exists (`OWNER_STATE_MISSING`) all **fail
  closed**: both the lease JSON and referenced images remain protected, `owner_lock_probe_errors`
  increments, and cleanup reports `DEGRADED_CLEANUP_ERRORS` rather than deleting potentially live
  data. PID fields are never trusted alone for liveness because OS PIDs can be recycled.
* **Windows vs. POSIX Filesystem Differences:** On Windows, Python opens `.owner.lock` without
  `FILE_SHARE_DELETE`, so external deletion fails while held (`WinError 32`), and `msvcrt.locking`
  contention raises CRT `PermissionError(13)` (`winerror=None`). On POSIX, another process can
  unlink `<lease_id>.owner.lock` while the live owner still holds its open fd + `fcntl.flock` on
  the unlinked inode — hence why `OWNER_STATE_MISSING` fails closed and requires explicit operator
  confirmation once the owner is known dead.

**Required Writer Ordering Protocol (`N5`):** Any code path introducing or updating
`imagery_artifacts` references MUST follow the 4-step order (never relying on filesystem
timestamps alone):
1. Acquire or extend an in-flight lease (`acquire_artifact_lease()` / `extend_artifact_lease()`).
2. Store verified PNG blobs via `store_png_bytes()` — or for already-decoupled refs inside
   `db.save_investigation()`, verify every existing SHA-256 digest and on-disk PNG content under
   the active lease (`verify_existing=True`).
3. Persist and commit the database reference (`investigations.data_json`), aborting cleanly
   without committing if referenced blobs are unavailable or corrupt.
4. Release the lease strictly after DB commit/rollback (`release_artifact_lease()`), removing
   `<lease_id>.json` before closing/unlinking `<lease_id>.owner.lock`. Post-`COMMIT` housekeeping
   failures log/warn without rolling back committed data.

**Long-Lived Owner Pin Observability, Rate Limiting & Recovery (`N4`):** The store deliberately
**never** auto-unlocks or force-expires a live owner's OS lock on age alone — data safety takes
precedence over disk retention caps while an owner process remains alive. Expired-but-live
pins past `ARTIFACT_LONG_LIVED_LEASE_WARNING_SECONDS` (default `1800` s) increment
`long_lived_owner_pins`, update `max_expired_live_pin_seconds`, and appear in operator diagnostics.
To avoid log floods on repeated `/ready` or prune scans, `artifact_long_lived_owner_lease_pin`
log warnings are rate-limited per lease (300 s cooldown) and re-emit immediately when a higher
escalation threshold (`2^k` multiples) or tightened config threshold is crossed, resetting on
lease release/cleanup.

**Public `/ready` vs. Authenticated Operator Diagnostics:** Public `GET /ready` never exposes
lease IDs, worker PIDs, filesystem paths, `offending_lease_file`, or raw warning text (with
`AUTH_ENABLED=true` or `false`); it surfaces only generic static status/warning indicators
(marking `"status": "not_ready"` when `DATABASE_MANDATORY=true` and persistence is unavailable).
Full operator diagnostics (lease filenames, internal warnings, `warnings` details) require
authenticated `GET /api/artifacts/audit`.

**Explicit Cleanup & Missing-Lock / Missing-Image Recovery (`CP-01.6E`):**
> **Important:** `python -m app.persistence.audit --deep` is **strictly read-only** — it verifies
> integrity and reports warnings, and **never** removes leases, `.owner.lock` files, or PNG blobs.
1. Inspect operator diagnostics via `GET /api/artifacts/audit` (or `python -m app.persistence.audit --deep`)
   and inspect `.leases/<pid>-<uuid>.json` (`"pid"` field) to determine the owning worker PID.
2. Verify via OS tools (`ps`/`top` or Task Manager) whether the worker PID is still active. If a
   worker is genuinely wedged/deadlocked, terminate it so the OS releases `.owner.lock`.
3. Run explicit pruning/cleanup **only** via `prune_artifacts()` or:
   `python -m app.persistence.audit --prune`
4. If an abandoned `<lease_id>.json` is stuck in `OWNER_STATE_MISSING` (for example after an
   external unlink on POSIX) and you have **verified the owning process is dead**, run explicit
   recovery:
   `python -m app.persistence.audit --recover-lease <lease_id> --confirm-owner-dead`
   (refuses while the OS lock is live or UNKNOWN), then re-run `python -m app.persistence.audit --prune --deep`.
5. If missing committed imagery (`missing_referenced_count > 0`) is reported, restore blobs from backup
   or re-ingest/re-save from verified inline source bytes (`save_investigation()` refuses committing
   references to missing/corrupt blobs).

**PostgreSQL Artifact Retention Limitations (`N6`):** PostgreSQL multi-worker artifact
decoupling (`DATABASE_URL` + shared durable `ARTIFACTS_DIR`) is **not** claimed production-ready.
The current `_db_change_signature()` fallback queries
`SELECT COUNT(*), MAX(created_at), SUM(LENGTH(data_json)) FROM investigations`:
1. **Same-length update blind spot:** A concurrent update across worker processes that swaps
   equal-length SHA-256 references without changing `COUNT(*)`, `MAX(created_at)`, or total
   JSON length leaves the signature unchanged (`seq` is process-local).
2. **Full-table scan under global lock:** Running that aggregate inside Phase 2 holds
   `.retention.lock`, stalling concurrent `store_png_bytes()` writers.
Full PostgreSQL multi-worker readiness requires an indexed 1-row monotonic transactional
version-counter table incremented on every `investigations` write, verified with live
PostgreSQL integration tests.

### Free plan: sleeping and waking

A free Render service stops after 15 minutes without requests, and starting again takes about a minute.
Since late 2026 the host may also hold back automated requests to a sleeping service (HTTP 429, with or
without `cf-mitigated: challenge`), including the website's own background requests. Opening `/health` in a browser
tab wakes it; the website shows visitors a button for that. Only a paid plan removes the sleep. A keep-alive
ping is deliberately not used: free hours are shared by all services in the account.

### Monitoring and going back

- **Uptime check:** `.github/workflows/uptime.yml` runs every six hours. It fails, and GitHub sends a
  notification, when the website is down or the API returns an error. A sleeping or held-back API
  is only a warning, so a green run with that warning does not confirm that the API is up.
  GitHub pauses scheduled checks after 60 days without repository activity.
- **Logs and memory:** the Render dashboard. Every request is logged with an id, status and duration.
- **Go back, API:** Render dashboard, the service, *Deploys*, choose the last good one, *Rollback*.
- **Go back, website:** Vercel dashboard, *Deployments*, choose the last good one, *Promote to Production*.
- Check `GET /ready` afterwards. If a release changed the database structure, read its pull request first.

### Back up and restore the database

The free database plan keeps six hours of history and no saved backup (checked 2026-12-30), so a mistake found the next
day can only be undone from a copy you made. Run this in `backend/`, on a computer with PostgreSQL tools at least as new
as the server, before every release that changes the database and once a week otherwise:

```bash
export DATABASE_URL='<direct address, without "-pooler">'
python -m app.persistence.pg_backup backup --dest <folder outside the repository>
```

Then prove that the copy works, by restoring it into an empty database that is not the live one:

```bash
export RESTORE_DATABASE_URL='postgresql://user:password@localhost:5432/restore_check'
python -m app.persistence.pg_backup restore --file <the .dump file>
```

`--encrypt` protects the copy with `BACKUP_ENCRYPTION_PASSPHRASE`; without that passphrase it cannot be opened again. The
copy holds accounts and password hashes, so keep it private. To go back, restore into a new empty database, point
`DATABASE_URL` at it, and check `GET /ready`.

### Health & readiness

Configure Render's health check to hit `GET /health` (liveness - "is the
process up at all", never blocked by ML/DB state). `GET /ready` is
available separately for your own monitoring/alerting if you want a
richer signal (it reports `ml_available` and a per-component `checks`
dict, including database connectivity, without ever marking the service
"not ready" just because an optional component like ML or the database is
degraded - see the comment above `/ready` in `app/main.py` for why that's
a deliberate choice, not an oversight).

---

## 3. PostgreSQL setup

Only needed if you want investigations to survive redeploys/restarts
without a Render persistent disk. Skip this entire section to run on
SQLite (the default) instead - nothing else about the deployment changes.

1. Create a Postgres instance - Render's own managed Postgres, or any
   provider (Neon, Supabase, a self-hosted server) that gives you a
   connection string.
2. Set `DATABASE_URL` on the backend service to that connection string
   (`postgresql://user:password@host:5432/dbname`).
3. Add `psycopg2-binary` to the build: either add
   `-r requirements-postgres.txt` to the build command, or
   `pip install -r requirements.txt -r requirements-postgres.txt`.
4. No manual migration step is needed - `init_db()` runs automatically at
   application startup (see `app/main.py`'s lifespan handler) and creates
   the schema (`CREATE TABLE IF NOT EXISTS ...`) if it doesn't already
   exist. This is idempotent and safe to run on every deploy.
5. A broken `DATABASE_URL` (wrong host/credentials/network) does **not**
   crash the app at startup - by this project's own design (see
   `app/persistence/db.py`'s module docstring), persistence failures
   degrade gracefully rather than taking down an otherwise-working demo.
   It DOES log a clear `database_unavailable_at_startup` error - check
   Render's deploy logs after any change to `DATABASE_URL`.

This was developed and tested against a real local PostgreSQL 16 server
(`backend/tests/test_persistence_postgres.py`, 7 tests covering round-trip
save/load, the `ON CONFLICT` upsert specifically, restart-survival, and a
deliberately-broken connection string) - it is not speculative code
written only against psycopg2's documentation.

---

## 4. Frontend on Vercel

### Build settings

| Setting | Value |
|---|---|
| Root directory | `frontend` |
| Framework preset | Vite |
| Build command | `npm run build` (Vercel's default for Vite) |
| Output directory | `dist` (Vercel's default for Vite) |

### Environment variables

| Variable | Value |
|---|---|
| `VITE_API_BASE_URL` | `https://your-backend.onrender.com/api` (your Render backend's URL, **including** the `/api` suffix) |

Set this under Vercel's Project Settings → Environment Variables, scoped
to at least the **Production** environment (add it to Preview too if you
want preview deployments to hit the same backend). This is read only at
**build** time - Vite inlines `import.meta.env.VITE_API_BASE_URL` into
the built JS bundle, so changing it in Vercel's dashboard requires a new
deployment (Vercel does this automatically on the next push; it will not
retroactively apply to an already-built deployment without one).

Leaving `VITE_API_BASE_URL` unset in a Vercel deployment is a supported
but **not recommended** configuration: the app falls back to a relative
`/api`, which resolves against Vercel's own domain (where nothing is
listening) and fails obviously in the browser's Network tab - a clearer
failure than silently defaulting to `localhost`, but still a
misconfiguration you'll want to fix by setting the variable above.

### CORS is bidirectional - remember to update the backend too

Setting `VITE_API_BASE_URL` alone is not sufficient: the Render backend
must also have `CORS_ALLOWED_ORIGINS` including your exact Vercel domain
(§2). A request that reaches the right URL but gets a CORS rejection
looks, from the browser, like "the app is broken" with no visible HTTP
error in the UI - always the first thing to check (browser DevTools →
Network tab → look for a CORS error specifically, distinct from a 4xx/5xx
response) if the deployed frontend can't reach the deployed backend.

---

## 5. ML inference in a cloud deployment (ONNX Runtime CPU)

This project never ships, downloads, or retrains model weights - see the
hard constraints in `MODEL_CARD.md` and the root `README.md`.

**Production does not need PyTorch.** The trained SpillUNet segmenter and
SceneClassifier are served through ONNX Runtime's CPU execution provider
(`app/ml/onnx_engine.py`). PyTorch remains an offline-only dependency
(`requirements-ml.txt`) used for training, evaluation, and the one-time
ONNX export - never for serving. This is what makes genuine ML inference
fit on a 512 MB / 0.1 CPU Render Free web service, where the default PyPI
`torch` wheel (which pulls in multiple GB of CUDA runtime dependencies even
for CPU-only use) does not fit at all.

### What is actually shipped

- The **real trained checkpoints** (`*_real_promoted.pth` / `.pt`), which
  were trained previously on the Zenodo Sentinel-1 SAR Oil Spill Dataset.
- The **exported ONNX graphs** (`classifier_real_best.onnx`,
  `spill_unet_real_best.onnx`) plus `onnx_export_manifest.json`.
- **Not** the Zenodo training dataset itself. It is never bundled,
  downloaded, or required at runtime (see `docs/DATASET_SETUP.md`).

### Producing the ONNX artifacts (one-time, local/CI, needs PyTorch)

```bash
pip install -r requirements.txt -r requirements-ml.txt
cd backend
python -m app.ml.export_onnx     # exports from the promoted checkpoints
python -m app.ml.verify_onnx     # ONNX CPU checks + torch-vs-ONNX parity
```

`export_onnx.py` reads the same checkpoint precedence list the runtime
uses, so it always exports whatever the engine would actually serve. It
does not modify the source `.pth`/`.pt` files. Commit the resulting
`.onnx` files and the manifest.

### Render configuration

- Build command stays `pip install -r requirements.txt`. **Do not** add
  `-r requirements-ml.txt` on Render - that is the PyTorch install, and it
  is neither needed nor affordable there.
- `onnxruntime` is in the base `requirements.txt` and is a small CPU-only
  wheel.

### Provenance is verified, not assumed

An `.onnx` file existing on disk proves nothing about how it was trained.
Before the runtime will report `ML_REAL_ZENODO_TRAINED`, it requires the
export manifest to record the real-Zenodo training marker AND re-hashes the
source checkpoint on disk to confirm it still matches the bytes that were
exported. A stale or unexplained ONNX file is refused outright and the
service falls back to the classical detector. `ML_REAL_ZENODO_TRAINED` is
only ever attached to a result after a forward pass actually returned a
finite, correctly-shaped output.

### Memory budget (measured, not estimated)

Peak resident memory for one forward pass through both models, measured
with a single-threaded, arena-disabled CPU session:

| Scene size | Peak RSS | Latency (fast dev CPU) |
|---|---|---|
| 256x256 | ~98 MB | ~130 ms |
| 512x512 | ~219 MB | ~700 ms |
| 768x768 | ~423 MB | ~1.3 s |
| 1024x1024 | ~709 MB | ~2.1 s |

Render Free caps at 512 MB for the whole container, so **1024x1024 scenes
will OOM-kill the service.** `ML_MAX_INFERENCE_PIXELS` (default
`262144`, i.e. 512x512) guards this: larger scenes are routed to the
documented classical fallback with an explicit reason rather than risking
an out-of-memory kill that would take down every other endpoint too. Raise
it (or set `0` to disable) only on a host with more RAM. Note 0.1 CPU is
heavily throttled - expect latencies well above the table above on Render
Free.

### Dual-polarization requirement is unchanged

Genuine ML inference requires real dual-pol VV + VH input. A single-band
upload is **not** channel-duplicated to fake a second polarization - it
uses the classical dark-spot detector and records why ML was unavailable.

### If ONNX is unavailable

Without `onnxruntime`, without the `.onnx` artifacts, or if a session fails
to load, the app runs correctly on the classical detector.
`GET /api/ml/status` honestly reports `available: false`, `runtime: null`,
and the specific load errors rather than pretending inference happened.
This is not a deployment failure mode to fix; it's the intended, safe
default.

### Segmentation threshold

`ML_SEGMENTATION_THRESHOLD` (default `0.5`) — the sigmoid decision boundary
for the binary oil/background mask. This is the one real, tunable
threshold this architecture has; see `README_ML_STATUS.md` for why no
lookalike-specific threshold was invented alongside it. **Never derive a
new value for this from the held-out test set** — that's the test-set
threshold-tuning the project's own rules prohibit; a validation-set
calibration experiment is still outstanding (documented, not silently
assumed done).

### Investigation provenance (Phase 21)

Every `real_satellite`-mode investigation now records, in
`Investigation.config_used`: `app_version`, `detector_version`,
`input_file_sha256` (streamed while the upload is written to disk — no
second read of the file), and, via `satellite.model_provenance_info`:
`inference_runtime` (`onnxruntime_cpu`/`pytorch`), `segmentation_threshold`,
checkpoint filenames + sha256, `preprocessing_version`, and `dataset_dois`.
The last two now populate correctly on the ONNX runtime path too — a real
gap found this round: `model_info` was silently `None` for them there
because the ONNX path never `torch.load()`s the raw checkpoint dict the
PyTorch path reads them from; fixed by falling back to the same sidecar
JSON (`spill_unet_real_model_metadata.json`) both paths already ship with.

### Runtime selection

`ML_RUNTIME=auto` (default) prefers ONNX and falls back to PyTorch when the
ONNX artifacts are absent - so a developer checkout that has never run the
export behaves exactly as it did before. `onnx` or `pytorch` force either
path explicitly.

### Checkpoint filename overrides

Inserting a real checkpoint under a filename other than the default
`*_real_promoted*` / `*_real_best.onnx` names it expects doesn't require
editing source - set the matching env var and it's tried first:

| Env var | Overrides |
|---|---|
| `ML_CLASSIFIER_CHECKPOINT` | classifier `.pth` filename (in `ML_CHECKPOINT_DIR`) |
| `ML_SEGMENTER_CHECKPOINT` | segmenter `.pt` filename |
| `ML_CLASSIFIER_ONNX` | classifier `.onnx` filename |
| `ML_SEGMENTER_ONNX` | segmenter `.onnx` filename |

All four are unset by default, which reproduces the exact original
`*_real_promoted*` / `*_real_best.onnx` precedence.

### Image size used for analysis

Both models were trained on whole 20 km scenes reduced to 256 pixels, so
uploads are reduced to the same level of detail (`ML_TRAINED_SCALE`, default
`true`): 256 pixels, or 512 for areas wider than about 30 km. Wider than about
60 km, the result asks for a smaller crop, because slicks can be missed.
A 1024x1024 scene took 0.5 s instead of 8.4 s with tiling, and a 2048x2048
scene peaked at 391 MB instead of 478 MB (whole process, development PC).

Set `ML_TRAINED_SCALE=false` to go back to tiling, described next. It was less
accurate on the validation scenes: 82.0% against 90.6% right verdicts.

### Large-scene inference (tiling, only with `ML_TRAINED_SCALE=false`)

Scenes above the direct-inference budget are tiled rather than refused -
see `app/ml/tiling.py`.

| Env var | Default | Meaning |
|---|---|---|
| `ML_MAX_INFERENCE_PIXELS` | `262144` (512x512) | scenes at/below this run in one direct pass, exactly as before tiling existed |
| `ML_TILING_ENABLED` | `true` | set `false` to restore the old behavior (refuse anything over the direct budget) |
| `ML_TILE_SIZE` | `256` | matches `ML_TRAIN_IMAGE_SIZE`; must be divisible by 4 |
| `ML_TILE_OVERLAP` | `32` | pixels of overlap between adjacent tiles, averaged at the seam |
| `ML_MAX_TILED_INFERENCE_PIXELS` | `16777216` (4096x4096) | outer ceiling even with tiling on - bounds total tile count/request time, not just per-tile memory; **estimated, not measured on Render** |

The classifier is never tiled (a scene-level Oil/No-Oil/Lookalike decision
can't be meaningfully averaged from tile-level answers) - above the direct
budget it instead classifies a block-mean-downsampled whole-scene view, and
the result's `notes` say so explicitly.

---

## 6. Authentication in production

In `APP_ENV=production`, `AUTH_ENABLED` **defaults to `true`**, `AUTH_ALLOW_REGISTRATION`
**defaults to `false`**, and demo account auto-seeding is **disabled** (`app/auth.py`).
Startup fails fast (`RuntimeError`) if `AUTH_SECRET_KEY` is missing, blank, shorter than
16 characters, or equal to the development placeholder.

The live demo sets `AUTH_ALLOW_REGISTRATION=true`: visitors create their own account in the sign-in window, always with
the role `user`. At most 10 sign-ups a minute are accepted from one address. Step 3 below is for installations that keep
it off.

### 6.1 Enable authentication securely

1. Generate a real random secret - do not use the `.env.example`
   placeholder value:
   ```bash
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```
2. Set `AUTH_ENABLED=true`, `AUTH_ALLOW_REGISTRATION=false`, and
   `AUTH_SECRET_KEY=<that value>` on the Render backend. Never commit this
   value or put it in `VITE_API_BASE_URL`-style frontend env vars (it must
   never reach the browser).
3. **First-user bootstrap (`M14` — `python -m app.auth_bootstrap`):**
   Because self-registration and demo auto-seeding are disabled in production,
   provision the first account once inside an authorized operator shell (e.g.,
   Render Shell):
   ```bash
   python -m app.auth_bootstrap \
     --username <lowercase_username> \
     --confirm-production \
     --expect-backend postgresql
   ```
   (Replace `postgresql` with `sqlite` when running on a persistent SQLite disk.
   For non-interactive piping from a password manager, add `--password-stdin` —
   there is deliberately no `--password` CLI flag.)

   **Prerequisites enforced (fail closed):**
   - `DATABASE_ENABLED=true` and `--expect-backend` matches the resolved DB backend.
   - `--confirm-production` is required when `APP_ENV=production` and rejected otherwise.
   - `AUTH_ENABLED=true`, strong non-default `AUTH_SECRET_KEY` (`>=16` chars), and
     `AUTH_ALLOW_REGISTRATION=false` in production.
   - Canonical lowercase ASCII username (`^[a-z][a-z0-9._-]{2,63}$`), rejecting
     reserved `"anonymous"`.
   - Password collected only via `getpass.getpass()` (double-confirmed, TTY required)
     or `--password-stdin`, minimum `16` chars (max `256`), rejecting whitespace-only,
     single-character repeats, username substrings, and deny-listed defaults.
   - Pure transactional `INSERT` only (never `UPDATE`/`UPSERT`): refuses non-empty
     `users` unless `--allow-additional-user` is explicitly passed, checks
     case-insensitive duplicates, handles PK races safely, and rolls back on error.
   - Emits secret-free structured audit logs only (never logs passwords, hashes,
     salts, DSNs, tokens, or `AUTH_SECRET_KEY`).

   **Exit codes:** `0` created, `1` config/input/policy error, `2` `users` table
   already populated, `3` duplicate username (exact or case-insensitive), `4` DB error.
4. **Least-privilege role assignment:** The `users` table has no `role` column,
   and `auth_bootstrap` never modifies environment variables. A newly bootstrapped
   account receives role `user` by default (sufficient for `/api/auth/me`,
   `/api/routes/spills`, `/api/command-center`, and `/api/investigations`). Only
   to allow store-wide deep artifact audits (`GET /api/artifacts/audit`),
   separately set `AUTH_OPERATOR_USERNAMES=<comma-separated-exact-usernames>` in
   the server environment.
5. **Rollback & recovery:**
   - If the wrong account was created, delete only that exact row inside a
     PostgreSQL/SQLite transaction (verifying `rowcount == 1`) after explicit
     operator confirmation.
   - If a bearer token is suspected leaked (tokens are stateless HMAC-SHA256,
     default TTL `120` minutes), rotate `AUTH_SECRET_KEY` and restart/redeploy
     to invalidate all active tokens globally.
   - No built-in password-reset or MFA flow exists yet; handle resets via a
     separate operator-approved procedure.
6. **Offline Artifact Compaction Runbook (`app.persistence.compact_artifacts`):** When migrating
   legacy inline PNGs out of SQLite `investigations.data_json`, **stop the API server / background workers first**
   to maintain a clean maintenance window, ensure a pre-compaction backup is created (the default), and verify
   health afterwards via `python -m app.persistence.audit --deep`. Active compaction also holds an auto-renewed
   pre-commit lease covering every stored SHA across `COMMIT`.
7. The frontend (`auth.js`, `useAuthenticatedMedia.js`, `AuthLoginModal.jsx`,
   `ReportTab.jsx`, `Header.jsx`) automatically prompts via `AuthLoginModal` on HTTP 401,
   ignores stale 401 responses from older tokens (`F-07`), stores the session token strictly in
   `sessionStorage` (`mpi_auth_token`, `mpi_auth_username`) + Bearer headers (never URLs or `localStorage`),
   renders protected SAR images and map overlays via authenticated blob fetches, supports authenticated
   PDF/CSV report downloads, and provides a header `Sign out` control.

For local development/demo convenience only, explicitly set `APP_ENV=development`
and `AUTH_ENABLED=false` (never in public production deployments).

---

## 7. Production safeguards already in place

- **Upload limits**: `MAX_UPLOAD_SIZE_MB` (default 50) is enforced by
  streaming byte count as the upload is read, not by trusting the
  client's `Content-Length` header - see `app/main.py`'s
  `_save_upload_with_size_limit`. Lower this for a memory-constrained
  instance.
- **File type/extension validation**: `ALLOWED_AIS_EXTENSIONS` /
  `ALLOWED_SATELLITE_EXTENSIONS`, plus content-level validation (a
  renamed non-image file fails at the PIL/tifffile read step with a
  clear 422, not a 500).
- **Request IDs**: every response includes an `X-Request-ID` header,
  and every log line for that request is tagged with it - useful for
  correlating a user-reported error with your platform's log viewer.
- **Rate limiting**: **not implemented** as a dedicated middleware/library
  in this codebase. For a supervised demo with a known, small
  audience this was judged out of scope (see "not over-engineering" in
  the upgrade brief this document was written against); if you deploy
  this somewhere genuinely public, put it behind a reverse proxy or CDN
  (Vercel/Cloudflare both offer this at the edge for free) rather than
  adding an in-app dependency for it.

---

## 8. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Frontend loads but every request fails, Network tab shows the request going to the *Vercel* domain instead of Render | `VITE_API_BASE_URL` wasn't set at build time | Set it in Vercel's dashboard and trigger a new deployment (§4) |
| Frontend request reaches the right backend URL but fails with a CORS error in DevTools | Backend's `CORS_ALLOWED_ORIGINS` doesn't include the exact Vercel domain | Update `CORS_ALLOWED_ORIGINS` on Render and redeploy (§2) - must match scheme+host exactly, including `https://` |
| Backend deploy "succeeds" on Render but `/health` never responds | Start command missing `--host 0.0.0.0`, or hardcoded a port instead of `$PORT` | Fix the start command (§2) |
| Investigations disappear after every redeploy | Using the SQLite default on an ephemeral filesystem | Set `DATABASE_URL` (§3) or attach a Render persistent disk |
| `database_unavailable_at_startup` in Render logs | Wrong `DATABASE_URL` credentials/host, or Postgres instance not yet reachable when the backend started | Verify the connection string; the app itself keeps running in degraded (non-persistent) mode either way, so this is a data-durability issue, not a demo-blocking one |
| `GET /api/ml/status` shows `torch_available: false` even though you deployed with checkpoints | `requirements-ml.txt` wasn't installed, or the instance ran out of memory/disk installing PyTorch's CUDA dependencies | Confirm the build log actually installed torch successfully; see §5 |
| Login fails immediately after enabling `AUTH_ENABLED=true` | `AUTH_SECRET_KEY` not set (or changed since tokens were issued) | Set a real secret (§6) - do this *before* any user logs in, since changing it invalidates all previously-issued tokens |
