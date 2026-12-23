# Marine Pollution Intelligence

**Satellite-Based Marine Pollution Detection & Vessel Attribution Platform**

[![CI](https://github.com/Subodh-17/marine-pollution-intelligence/actions/workflows/ci.yml/badge.svg)](https://github.com/Subodh-17/marine-pollution-intelligence/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11-blue.svg)](https://www.python.org/)
[![React](https://img.shields.io/badge/react-19.2-cyan.svg)](https://react.dev/)
[![ONNX Runtime](https://img.shields.io/badge/inference-ONNX%20Runtime%20CPU-yellowgreen.svg)](https://onnxruntime.ai/)

An end-to-end maritime surveillance and intelligence pipeline: Sentinel-1 Synthetic Aperture Radar (SAR) oil-slick detection → geometric characterisation → oceanographic/meteorological drift hindcasting → probable spill origin → historic AIS traffic reconstruction → spatio-temporal vessel attribution scoring → comprehensive investigation reports.

An intuitive, dark/light nautical console interface ties the entire investigation workflow together with an interactive Leaflet map, multi-component diagnostics, 3-step imagery overlays, and explainable attribution evidence.

---

## Live Deployments & Status

- **Web Application (Vercel — `200 OK`):** [https://marine-pollution-intelligence-sih.vercel.app](https://marine-pollution-intelligence-sih.vercel.app)
- **API Backend (Render — timed out on `2026-12-07` probe):** `https://marine-pollution-intelligence-api.onrender.com` (`/health` timed out after `25s`; service unavailable/sleeping pending separate deployment review)
- **Canonical Repository:** [https://github.com/Subodh-17/marine-pollution-intelligence](https://github.com/Subodh-17/marine-pollution-intelligence)
- **Authentication Caveat:** `AUTH_ENABLED` defaults to `false` on `main` (`backend/app/config.py`) and `render.yaml` for demo convenience; do not expose to untrusted traffic without enabling JWT authentication (`AUTH_ENABLED=true`) and setting a non-default `AUTH_SECRET_KEY`.

---

## Core Capabilities

1. **Dual-Polarization SAR Detection:** Real-time deep learning segmentation (`SpillUNet`) and scene classification (`SceneClassifierV2`) powered by ONNX Runtime CPU.
2. **Transparent 3-Way Detector Routing:** Automatic routing (`Auto`) that selects deep learning models for dual-polarization (VV+VH) rasters and classical dark-spot heuristics for single-band inputs, with explicit detector provenance.
3. **Fail-Closed Attribution Safety Gating:** Centralized policy safeguards that automatically abstain from vessel attribution when dark spots are classified as natural lookalikes or when masks are empty, preventing false vessel accusations.
4. **Hydrodynamic Drift Hindcasting & Forecasting:** Physics-based advection modeling incorporating ocean surface currents and wind leeway vectors to trace the slick back to its release origin.
5. **Explainable AIS Vessel Correlation:** Multi-criteria trajectory scoring that ranks candidate vessels based on distance to hindcast origin, speed consistency, heading anomaly, and data completeness.
6. **Spill-Aware Maritime Route Optimization & Fuel Intelligence:** Tactical shortest-path maritime navigation avoiding detected oil slick polygons with configurable environmental safety buffers (NM), Admiralty cubic power-speed propulsion physics, Specific Fuel Oil Consumption (SFOC) modeling, interactive Fuel Indication Gauges, and SOLAS Chapter V advisory compliance.
7. **Production-Grade Design System:** Complete light, dark, and system themes targeting WCAG 2.2 AA contrast standards, responsive layouts, and tabular numerals.

---

## System Architecture

```
marine-pollution-intelligence/
├── backend/app/
│   ├── satellite/        SAR raster decoding (GeoTIFF/PNG), downsampling, Lee speckle filtering,
│   │                     adaptive dark-spot detection, geometric analysis, PNG overlay rendering
│   ├── ml/               Deep learning models (SceneClassifierV2 & SpillUNet), ONNX Runtime engine,
│   │                     dataset manifests, evaluation gates, and offline PyTorch training pipelines
│   ├── environment/      Metocean wind/current adapters (Open-Meteo, MET Norway, and cached fallbacks)
│   ├── drift/            Physics-based Lagrangian drift advection (hindcast & forward forecast)
│   ├── ais/              MarineCadastre schema normalization, spatial-temporal filtering,
│   │                     trajectory interpolation, and behavioral anomaly detection
│   ├── scoring/          Explainable weighted multi-criteria vessel attribution engine
│   ├── investigation/    Central orchestrator wiring pipeline stages and enforcing safety gating
│   ├── persistence/      SQLite investigation store, background thread-pool job runner, and schema
│   ├── reports/          Automated Markdown and PDF executive investigation report generation
│   ├── routing/          Spill-aware shortest-path maritime navigation, geodesic geometry,
│   │                     hydrodynamic SFOC fuel physics engine, and preset port waypoints
│   └── main.py           FastAPI REST application, dependency injection, and endpoint routing
│
├── frontend/src/
│   ├── components/       Header, Sidebar, InteractiveMap, ClassificationScorecard, KpiCards,
│   │                     VesselDetailDrawer, FuelIndicationMeter, UploadSatelliteModal, UploadAisModal
│   ├── components/tabs/  Dashboard, Satellite, AIS, Ranking, Timeline, Report, ML Training, Route Planner
│   ├── styles/           Design tokens (tokens.css), shell layout, and responsive components
│   └── api.js            Axios API client with background job polling and error handling
```

---

## Machine Learning & Evaluation Evidence

Production inference runs via **ONNX Runtime CPU** (`CPUExecutionProvider`) without requiring a heavyweight PyTorch or GPU environment, ensuring memory safety within 512 MB cloud container limits.

### Verified Model Artifacts
- **Scene Classifier:** `backend/data/ml_checkpoints/classifier_real_best.onnx` (Lightweight CNN SceneClassifierV2, Dual-Pol VV/VH, 256x256).
- **Spill Segmenter:** `backend/data/ml_checkpoints/spill_unet_real_best.onnx` (4-level SpillUNet with skip connections, epoch 18).
- **Preprocessing:** `sar_percentile_1_99_minmax_v1` (1st to 99th percentile backscatter normalization).

### Accuracy on the 450 Held-Out Zenodo Test Scenes
Measured on the published test split (Part III) of the Zenodo Sentinel-1 SAR Oil Spill Dataset (150 Oil, 150 Lookalike, 150 No-Oil scenes).

**What users get: the whole app** (default detector setting):

| Question | Result |
| :--- | :--- |
| How often is the verdict right (Oil / No-Oil / Lookalike)? | **75.6%** (340 of 450); **81.3%** of the 418 images it accepted |
| When it says "Oil", how often is it oil? | **91.6%** (131 of 143) |
| How many oil scenes does it recognise? | **87.3%** (131 of 150) |
| How many scenes without oil does it call "Oil"? | **4.0%** (12 of 300) |
| How much of the oil area does it outline? | **42.4%** of all oil pixels; 75.6% where the slick covers 1 to 11% of the image, but only 30.3% where it covers more |

Please read these with their limits:
- They were measured on 2026-12-23 at revision `c3cc66f`. The app refuses images that are more than half no-data; 32 of the 450 are, and they count as wrong unless stated otherwise.
- The same scenes were looked at during development, so this is **not independent validation**. No independent dataset has been available. The analysis size was chosen on the validation scenes only.
- A third of the test scenes contain oil. Real sea images contain far less, so a larger share of "Oil" results will be false alarms.
- Source: `backend/data/ml_checkpoints/full_pipeline_evaluation.json`.

**The models on their own** (each fed its training-size input, without the app around it) score higher. Do not quote these as the accuracy of the app:

| Model / Detector | Task | Evaluation Metric | Measured Value | Sample Size | Dataset Provenance |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **SceneClassifierV2** | Scene Classification | Overall Accuracy | **79.33%** | 450 scenes | Zenodo Part III Test Split |
| **SceneClassifierV2** | Scene Classification | Macro Precision / Recall / F1 | **81.1% / 79.3% / 78.8%** | 450 scenes | Zenodo Part III Test Split |
| **SceneClassifierV2** | Oil Scene Detection | Oil Precision / Recall / F1 | **96.3% / 86.7% / 91.2%** | 150 oil scenes | Zenodo Part III Test Split |
| **SceneClassifierV2** | False Alarm Control | False Positive Rate on Non-Oil | **1.7%** (5/300) | 300 non-oil scenes | Zenodo Part III Test Split |
| **SpillUNet (Real)** | Slick Segmentation | Macro Oil-Scene Precision / Recall | **93.22% / 68.86%** | 150 oil scenes | Zenodo Part III Test Split |
| **SpillUNet (Real)** | Slick Segmentation | Macro F1 (Dice) / Mean IoU | **73.82% / 63.24%** | 150 oil scenes | Zenodo Part III Test Split |
| **SpillUNet (Real)** | Slick Segmentation | Pixel-Pooled IoU / Dice | **35.77% / 52.69%** | 29.5M pixels | Zenodo Part III Test Split |
| **Classical SAR** | Scene Classification (single-band images and fallback) | Accuracy / Oil Precision | **45.1% / 51.3%** (guessing would give 33.3%) | 450 scenes | Zenodo Part III Test Split |
| **Classical SAR** | Dark-Spot Detection | Synthetic Benchmark IoU / F1 | **99.39% / 99.69%** | 2 oil scenes | Bundled Benchmark Samples |

> [!IMPORTANT]
> **A model score is not the chance of being right.**
> On the held-out scenes, the app was right 111 of the 114 times it said "Oil" with a score of 90% or more (97%), but only 89 of the 106 times it said "No-Oil" that strongly (84%). The app shows the matching figure next to each result. The score also changes with image size. The API value `calibrated_probability` only means the score was temperature-scaled on validation scenes.

### Known Scientific Limitations
1. **Quartile Q4 Under-Segmentation:** On very large slicks covering >11% of the scene frame (Q4 quartile), the segmenter alone has a mean recall of ~33.5% and captures ~26% of the true spill extent due to receptive field limits; through the whole app about 30% of the oil pixels in such scenes were outlined. High precision (~99%) confirms the model under-segments rather than hallucinates.
2. **Dual-Polarization Requirement:** The deep learning model strictly requires dual-polarization (VV+VH) inputs. The two channels can be in either order: the app reads their names from the file, asks for the order when there are none, and refuses the file rather than guess. Single-band rasters are routed to classical heuristics and are never converted into fake dual-pol data.

---

## Quick Start & Local Development

### Prerequisites
- Python 3.10 or 3.11
- Node.js 18+ and npm

### 1. Backend Setup

```bash
cd backend
python -m venv .venv

# Windows
.venv\Scripts\activate
# Linux / macOS
source .venv/bin/activate

pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

Verify backend health at `http://localhost:8000/health`.

### 2. Frontend Setup

```bash
cd frontend
npm install
npm run dev
```

Open `http://localhost:5173` in your browser. The Vite development server automatically proxies `/api` requests to port `8000` (see [`frontend/README.md`](frontend/README.md) and [`frontend/.env.example`](frontend/.env.example)).

### Canonical Documentation

- [`ARCHITECTURE.md`](ARCHITECTURE.md) · [`DATA_PIPELINE.md`](DATA_PIPELINE.md) · [`MODEL_CARD.md`](MODEL_CARD.md)
- [`docs/README.md`](docs/README.md) · [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) · [`backend/app/ml/README_ML_STATUS.md`](backend/app/ml/README_ML_STATUS.md)
- [`docs/reports/historical/`](docs/reports/historical/) · [`reports/audit/`](reports/audit/) (historical phase and audit reports)

---

## Automated Test Suites

### Backend Tests & ONNX Verification
```bash
PYTHONPATH=backend python -m app.ml.verify_onnx   # verifies ONNX Runtime production inference
pytest backend/tests -v                           # 641 passed, 76 skipped in CI when PyTorch/Zenodo dataset absent
```
All offline backend tests pass in GitHub Actions CI (`641 passed, 76 skipped` when offline PyTorch/external Zenodo `DATASET_ROOT` fixtures are absent).

### Frontend Tests (Vitest & Lint)
```bash
cd frontend
npm run lint    # oxlint: 0 warnings, 0 errors
npm run test    # vitest: 87 passed across 16 suites
npm run build   # vite production client build
```

---

## Configuration & Environment Variables

Copy `.env.example` to `.env` to customize settings. All variables have safe production defaults:

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `DATABASE_ENABLED` | `true` | Enables SQLite persistence for investigation history. |
| `DATABASE_URL` | `sqlite:///./data/app.db` | Database connection string. |
| `AUTH_ENABLED` | `false` | When true, enforces JWT bearer tokens on write endpoints. |
| `MAX_IMAGE_DIMENSION_PX` | `8000` | Decompression-bomb defense limit. |
| `MAX_IMAGE_UPLOAD_MB` | `50` | Maximum allowed upload file size. |
| `CORS_ALLOWED_ORIGINS` | `http://localhost:5173,...` | Comma-separated list of permitted CORS origins. |
| `ENV_PROVIDER` | `auto` | Metocean weather/current provider (`auto`, `open_meteo`, `synthetic`). |

---

## Scientific & Legal Disclaimer

Marine Pollution Intelligence is a decision-support, research, and investigative attribution platform. Spatial-temporal correlation between vessel trajectories and slick drift hindcasts provides probabilistic ranking and investigative leads; it does not constitute standalone legal proof of liability.

---

## Contributing & License

- **Contributing:** Run `PYTHONPATH=backend python -m app.ml.verify_onnx`, `pytest backend/tests`, and `npm --prefix frontend run lint && npm --prefix frontend test && npm --prefix frontend run build` before opening a pull request. Preserve existing open PR branches.
- **License & Dataset Attribution:** No root software `LICENSE` file is currently committed on `main`. External Sentinel-1 SAR dataset citations and terms are documented in [`docs/DATASET_LICENSE.md`](docs/DATASET_LICENSE.md).
