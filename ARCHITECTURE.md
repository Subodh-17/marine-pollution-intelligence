# ARCHITECTURE

## Pipeline (Section 4 of the brief)

```
Uploaded Sentinel-1 GeoTIFF, or the synthetic demo scene
        │  app/satellite/real_image.py, app/satellite/synthetic.py
        ▼
Preprocessing (Lee-filter despeckle, normalize, sea/land mask)
        │  app/satellite/preprocessing.py
        ▼
Dark-spot detection + morphological cleanup + false-positive filtering
        │  app/satellite/detection.py
        ▼
Segmentation (connected-component mask)         → same module
        ▼
Geometric characterisation (area, length, width, orientation, centroid, polygon)
        │  app/satellite/characterization.py
        ▼
Single-scene age heuristic (explicitly low-confidence)
        │  app/satellite/age.py
        ▼
Environment conditions (wind/current/wave) — Real→Cached→Synthetic fallback
        │  app/environment/adapters.py
        ▼
Backward hindcast → probable origin + probable origin time
Forward forecast → predicted future positions
        │  app/drift/model.py
        ▼
AIS ingestion (MarineCadastre / generic CSV / synthetic demo fleet)
        │  app/ais/adapters.py, app/demo/scenario.py
        ▼
Cleaning → spatial filter → temporal filter → trajectory reconstruction
        │  app/ais/pipeline.py
        ▼
Behavioural anomaly detection (speed/course changes, loitering, AIS gaps)
        │  app/ais/behavior.py
        ▼
Explainable weighted attribution scoring → ranked candidates
        │  app/scoring/attribution.py
        ▼
Investigation object (app/investigation/orchestrator.py ties all of the above together)
        │  saved to PostgreSQL or SQLite — app/persistence/db.py
        ▼
REST API (app/main.py)  ──▶  React console (frontend/src)
        │  sign-in: app/auth.py (on by default when APP_ENV=production)
        │  background jobs: app/persistence/jobs.py
        ▼
Markdown/PDF investigation report (app/reports/generator.py)
```

`investigation/orchestrator.py` is intentionally the *only* module that imports from every
other stage. Every stage module (`satellite/`, `environment/`, `drift/`, `ais/`, `scoring/`)
has no dependency on the orchestrator or on FastAPI, so each is independently unit-testable
(see `backend/tests/`) and independently reusable (e.g. in a batch/offline job, a notebook, or
a different API).

**Detector selection (real satellite uploads only).** The default is `detector=auto`: images with both
channels (VV and VH) go to the trained models (`app/ml/detector.py`, a classifier and a U-Net segmenter run
with ONNX Runtime); single-band images go to the classical dark-spot detector, whose results never get more
than "needs human review". `detector=ml` and `detector=classical` force one of them. The orchestrator decides,
per request, which detector's output becomes the result, and labels every substitution
(`CLASSICAL_DARK_SPOT_ML_FALLBACK`). See `MODEL_CARD.md`'s "ML → Classical fallback" section and
`app/investigation/orchestrator.py` for the exact decision logic.

**Evaluation (offline, not on the request path).** `app/evaluation/` is a standalone utility that
scores the classical detector against the bundled sample scenes' real ground-truth masks
(`python -m app.evaluation.evaluate_samples` from `backend/`). It has no dependency on, and is not
called by, the orchestrator or API — it exists purely for `MODEL_CARD.md`'s "Evaluation" section
and for anyone extending this project to plug in the real Zenodo dataset later.

## Extension points (where a production/real-data build would plug in)

| Extension point | Current implementation | To go live |
|---|---|---|
| Sentinel-1 images | **Implemented** for GeoTIFF uploads (`app/satellite/real_image.py`) | Reading a full Sentinel-1 SAFE product, or fetching scenes from an archive, is not implemented. |
| Embedded GeoTIFF georeferencing | **Implemented** (`app/satellite/geotiff_metadata.py`) for latitude/longitude (EPSG:4326) and WGS 84 UTM, read with `tifffile` (no GDAL/rasterio dependency) | Other projections are reported but not converted. Files with many tie points (rubber-sheeted) are out of scope. |
| Detection model | **Implemented**: classifier and U-Net trained on the Zenodo Sentinel-1 dataset, with a classical dark-spot method (`detection.py`) for single-band images | Validate on independent data (`docs/INDEPENDENT_DATASET_INTAKE.md`). |
| Weather and currents | **Implemented**: Open-Meteo and MET Norway (`app/environment/`), chosen by `ENV_PROVIDER`; if they cannot be reached the result says so | A higher-resolution ocean model for coastal waters. |
| `CachedEnvironmentAdapter` | Raises (no cache bundled) | Bundle a small GRIB/NetCDF snapshot and read it here for offline-but-real conditions. |
| `MarineCadastreAISAdapter` | Fully implemented against the documented CSV schema, reads any file dropped in `backend/data/sample_ais/` | Point it at a real MarineCadastre bulk-download extract — no code change needed. |
| `LiveAISProvider` | **Partially implemented**: attempts a real HTTP call (timeout/retry, timestamp normalization, de-duplication, invalid-coordinate/sentinel-value filtering) when `AIS_LIVE_PROVIDER_URL` is configured (`app/ais/live_provider.py`), reachable via `mode="live_ais"` | Same caveat as `RealWeatherOceanAdapter` above: unvalidated against any real AIS provider from this sandbox. Point `AIS_LIVE_PROVIDER_URL` at a real one and confirm its response shape matches `_parse_and_clean()`'s expectations. |
| Land/sea mask | Heuristic brightness threshold (`simple_sea_mask`) | Reproject an authoritative coastline layer (GSHHG / Natural Earth) onto the scene grid. |
| Spill-age model | Single-scene aspect-ratio/wind heuristic, explicitly low-confidence | Multi-temporal (repeat-pass) comparison, or a calibrated weathering model fit against ground truth. |
| Drift model | Simplified advection (current + 3% wind, single deflection angle) | A full particle-tracking model (e.g. OpenDrift/GNOME) with turbulent diffusion and Stokes drift. |
| Persistence | **Implemented**: SQLite by default, PostgreSQL when `DATABASE_URL` is set (`app/persistence/db.py`) | More than one server at a time is not supported; see `docs/DEPLOYMENT.md`. |
| Authentication | **Implemented**: `app/auth.py` (PBKDF2/HMAC) and a sign-in window in the website; on by default when `APP_ENV=production` | OAuth/OIDC for a real multi-tenant deployment. |

## Frontend architecture

State lives in `App.jsx` (no external state library — the investigation object from a single
API call is the source of truth for every tab). Tabs are plain conditional renders keyed by an
`activeTab` string, not a router, since the whole app is a single investigation console with
no deep-linkable routes in this prototype.

```
App.jsx
├── Header            — brand, investigation id, analysis, upload and report actions
├── Sidebar            — tab navigation (disabled until an investigation exists)
├── ProgressChecklist  — staged reveal of the pipeline's own progress_log during a run
├── tabs/DashboardTab   — KPI cards, data-source indicator, InteractiveMap
├── tabs/SatelliteTab   — original/processed/detection-overlay images, geometry, age
├── tabs/AisTab         — live radius/time-window filter controls, funnel, map, candidate list
├── tabs/RankingTab     — full candidate table
├── tabs/TimelineTab    — drift-stage timeline + vessel closest-approach axis
├── tabs/ReportTab      — rendered Markdown report + PDF download
├── VesselDetailDrawer  — full explainable evidence breakdown for one candidate
└── UploadAisModal      — custom AIS CSV upload flow
```

`InteractiveMap.jsx` is shared between the Dashboard and AIS tabs (different default layer
visibility per tab) and renders every layer named in Section 23 of the brief: satellite scene,
slick polygon/centroid, hindcast track + origin + uncertainty circles, forecast track +
uncertainty corridor, AIS candidate tracks, and the spatial search radius — all toggleable.

## Known non-goals of this prototype

- **Accounts are deliberately simple**: username and password, with each account limited to its own
  investigations. With `AUTH_ENABLED=false` there are no accounts and every visitor sees every result.
- **One server, one analysis at a time.** Jobs, file locks and sign-in limits assume a single process.
- Basemap tiles (OpenStreetMap, with an automatic Wikimedia fallback) require internet; the
  investigation pipeline itself does not.
