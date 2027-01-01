# Marine Pollution Intelligence

**Finds possible oil slicks in Sentinel-1 radar images, estimates where they came from, and lists the ships worth a closer look.**

[![CI](https://github.com/Subodh-17/marine-pollution-intelligence/actions/workflows/ci.yml/badge.svg)](https://github.com/Subodh-17/marine-pollution-intelligence/actions/workflows/ci.yml)
[![Uptime](https://github.com/Subodh-17/marine-pollution-intelligence/actions/workflows/uptime.yml/badge.svg)](https://github.com/Subodh-17/marine-pollution-intelligence/actions/workflows/uptime.yml)

**Live app:** <https://marine-pollution-intelligence.vercel.app>

The server runs on a free plan and sleeps after 15 minutes without visitors. If the app says the server is not answering, click **Wake the server**, wait about a minute, and try again.

![Satellite page for the simulated demo scene: the radar image, the cleaned image and the outlined slick](docs/images/satellite.png)

*The simulated demo scene.*

## The problem

Oil released at sea is often noticed late, when the ship responsible may be long gone. Radar satellites see the sea day and night and through cloud, and oil shows up in their images as dark patches. So do calm water, algae and rain cells, which makes false alarms easy.

This project supports the person who has to decide. It finds the dark patch, says how far its verdict can be trusted, and shows the evidence. It is a research and decision-support tool: its results are leads to investigate, not proof that a ship is responsible.

## How it works

1. **Read the image.** A Sentinel-1 GeoTIFF is checked and read, with its location if the file has one.
2. **Detect.** Two neural networks judge the scene (oil, no oil or lookalike) and outline the slick. Single-band images use a classical dark-spot method instead and never get more than "needs human review".
3. **Measure.** Area, length, width and position, when the location is known.
4. **Trace the drift.** Wind and ocean currents are used to move the slick back 24 hours and forward 48 hours.
5. **Compare with ships.** Each ship position (AIS) is compared with where the slick was at that hour, and scored on eight visible factors such as distance, timing and heading. This runs in the simulated demo, and for your own image when you add a ship file (CSV) that covers the same place and time. If it does not, no ship is named and the app says why.
6. **Decide.** A person records whether they confirm the spill, reject it or want more checks. Their name and the time are kept with the case. It never changes the software's findings, and while sign-in is off the name is marked "not verified".
7. **Report.** The result is saved and can be downloaded as a PDF, CSV or GeoJSON file.

A separate **route planner** finds a route around known slicks and land, and estimates fuel use. It uses coarse land outlines and no depth data, so it is not for navigation.

| Dashboard (simulated demo scenario) | Route planner |
| :--- | :--- |
| ![Dashboard of the demo scenario with slick, drift track and simulated ships](docs/images/dashboard.png) | ![Route planner showing a voyage from Mumbai to Goa](docs/images/route-planner.png) |

**Run demo** starts a demo whose scene and ships are simulated, and the app labels them so. Uploaded images are never combined with simulated ships.

## Architecture

```mermaid
flowchart LR
  user([Visitor]) --> web["Website<br/>React, on Vercel"]
  web -->|JSON over HTTPS| api["API<br/>FastAPI, on Render"]
  api --> ml["Detection<br/>ONNX Runtime, CPU"]
  api --> met["Wind and currents<br/>Open-Meteo, MET Norway"]
  api --> db[("Investigations<br/>PostgreSQL or SQLite")]
```

| Folder | What is in it |
| :--- | :--- |
| `backend/app/` | The API: `satellite/` (images), `ml/` (models), `drift/`, `environment/` (weather), `ais/` and `scoring/` (ships), `routing/`, `reports/`, `persistence/` (database and jobs) |
| `backend/data/` | Trained models and small sample scenes |
| `backend/tests/` | Backend tests |
| `frontend/src/` | The website |
| `frontend/e2e/` | Browser tests |
| `scripts/` | Secret scan, smoke test and benchmarks |
| `docs/` | Deployment and dataset guides, and [older reports](docs/reports/historical/README.md) |

More detail: [ARCHITECTURE.md](ARCHITECTURE.md) and [DATA_PIPELINE.md](DATA_PIPELINE.md).

**Built with:** Python 3.11, FastAPI, NumPy, SciPy, ONNX Runtime and ReportLab; React 19, Vite, Leaflet and Recharts; PostgreSQL or SQLite; pytest, Vitest and Playwright; GitHub Actions.

## Run it on your computer

You need Python 3.11 and Node.js 22 (the versions used in CI).

**1. Start the API**

```bash
cd backend
python -m venv .venv
.venv\Scripts\activate          # Windows
# source .venv/bin/activate     # Linux and macOS
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

Check it at <http://localhost:8000/health>. The interactive API documentation is at <http://localhost:8000/docs>.

**2. Start the website** in a second terminal

```bash
cd frontend
npm ci
npm run dev
```

Open <http://localhost:5173>. Click **Run demo**, or **Analyze satellite image** and choose one of the bundled samples. No account, key or dataset is needed.

## Settings

The API reads environment variables; without any, it runs with the defaults below. [`.env.example`](.env.example) lists more. Never commit a real `.env` file.

| Variable | Default | What it does |
| :--- | :--- | :--- |
| `APP_ENV` | `development` | `production` turns on stricter start-up checks |
| `DATABASE_PATH` | `backend/data/app.db` | SQLite file |
| `DATABASE_URL` | not set | Use PostgreSQL instead, for example `postgresql://USER:PASSWORD@HOST:5432/DBNAME` (also install `requirements-postgres.txt`) |
| `AUTH_ENABLED` | on in production, otherwise off | Require sign-in |
| `AUTH_SECRET_KEY` | none for production | Long random value that signs sign-in tokens: `<YOUR_RANDOM_SECRET>` |
| `CORS_ALLOWED_ORIGINS` | local addresses | Website addresses allowed to call the API |
| `ENV_PROVIDER` | `auto` in production, `synthetic` locally | Weather source. Set `auto` locally to get real weather, and so drift, for your own images |
| `MAX_UPLOAD_SIZE_MB` | `50` | Largest upload |
| `MAX_CONCURRENT_INFERENCE` | `1` | Analyses at the same time; each can need about 400 MB |

The website has one: `VITE_API_BASE_URL`, the API address ending in `/api`, read when the site is built.

## API

The full, always current list is at `/docs` on a running server. The main addresses:

| Address | Purpose |
| :--- | :--- |
| `GET /health`, `GET /ready` | Is the server up, and is everything it needs working |
| `POST /api/jobs/investigation` | Start an analysis in the background |
| `GET /api/jobs/{id}`, `POST /api/jobs/{id}/cancel` | Follow or stop it |
| `POST /api/satellite/upload`, `POST /api/satellite/sample` | Analyse your own image or a bundled sample |
| `GET /api/investigations`, `GET /api/spill/{id}` | Saved results |
| `POST /api/spill/{id}/decisions` | Record a person's decision on a result |
| `GET /api/spill/{id}/nearby-ships` | Real ships that were in the area of a confirmed slick (needs `GFW_API_TOKEN`) |
| `GET /api/vessels/ranking` | Ships ranked for a result |
| `GET /api/report/{id}?fmt=pdf` | The report (`pdf`, `csv` or `markdown`) |
| `POST /api/routes/plan` | Plan a route around slicks |
| `GET /api/ml/status` | Which models are loaded |

## Models and accuracy

- **Models:** a scene classifier (`SceneClassifierV2`) and two networks that outline the slick (`SpillUNet` and a deeper one; a pixel counts as oil when either says so), run with ONNX Runtime on a normal processor. Their files are checked against recorded fingerprints before they are loaded.
- **Training data:** the [Sentinel-1 SAR Oil Spill dataset](https://doi.org/10.5281/zenodo.8346860) by Trujillo-Acatitla et al., licence CC BY 4.0. It is not included here; see [DATASET_SETUP.md](docs/DATASET_SETUP.md) and [DATASET_LICENSE.md](docs/DATASET_LICENSE.md).
- **Input:** both channels (VV and VH) are needed for an oil verdict. If the file does not name them, the app asks for the order.

**What the whole app achieved on 369 test scenes** (84 oil, 140 lookalike, 145 no oil). The 81 test scenes found to overlap the training data are left out. The 32 scenes the app refused to judge count as wrong and were not checked for overlap:

| Question | Result |
| :--- | :--- |
| How often is the verdict right? | **72.1%** (266 of 369) |
| When it says "Oil", how often is it oil? | **85.7%** (72 of 84) |
| How many oil scenes does it recognise? | **85.7%** (72 of 84) |
| How many scenes without oil does it call "Oil"? | **4.2%** (12 of 285) |
| How much of the oil area does it outline? | **50.5%** of all oil pixels; 93.1% of what it outlines is oil |

Source: [`full_pipeline_evaluation.json`](backend/data/ml_checkpoints/full_pipeline_evaluation.json), measured on 28 December 2026; the outline figures on 30 December 2026, after the second outline network was added. Two earlier outline models had been scored on these scenes before, so the outline figures may be slightly flattering. The app refuses images that are more than half empty; the 32 such scenes count as wrong and were not checked for overlap.

**81 scenes are left out.** The full test set has 450 scenes, but 81 show the same radar picture as a training scene. With them, the verdict is right 75.6% of the time (340 of 450) and the app outlines 53.2% of the oil. See the [model card](MODEL_CARD.md).

### Scientific validation status

**Not independently validated.** The test scenes come from the same dataset as the training scenes, and they were looked at during development. No independent dataset has been available so far; [this guide](docs/INDEPENDENT_DATASET_INTAKE.md) explains how to supply one.

The two models score higher when tested on their own (for example, 96.3% oil precision for the classifier). Those numbers are in the [model card](MODEL_CARD.md) and should not be quoted as the accuracy of the app.

**One documented spill.** On images of the 2018 CSL Virginia spill off Corsica, the app found the oil on both 8 October images and gave no alarm on the same area before the spill. It missed the slick in a wide view of 9 October that also showed a large calm patch. [Results and limits](docs/CSL_VIRGINIA_CASE.md).

## Known limits

- **False alarms in real use will be more common than above.** A third of the test scenes contain oil; real sea images rarely do.
- **Large slicks are outlined only partly:** about 39% of the oil pixels where a slick covers more than 11% of the image.
- **Lookalikes are the weakest class.** Check them by eye.
- **A model score is not the chance of being right.** The app shows the measured hit rate next to each score.
- **Location** is read from GeoTIFFs in latitude/longitude or WGS 84 UTM. Without it there is no area, drift or ship comparison.
- **The drift model is simple:** current plus 3% of the wind speed. It is not a full particle simulation.
- **No live ship feed is connected.** For a real scene you must add your own ship file. Only ships in that file are compared, and a high place is a lead, not proof. The ranking has not been checked against known polluters.
- **Routes are for planning only,** not for navigation.
- **Hosting:** the free server has 512 MB of memory, sleeps when unused and handles one analysis at a time.

## Tests

```bash
# Backend, from the backend folder
pip install -r requirements-dev.txt
python -m app.ml.verify_onnx     # checks the model files
pytest tests

# Website, from the frontend folder
npm run lint
npm test
npm run build
npx playwright install chromium  # once
npm run test:e2e                 # real browser, against a temporary database
```

Some backend tests are skipped unless PyTorch, the dataset or a test PostgreSQL server (`TEST_POSTGRES_URL`) is available. CI runs everything above on each pull request, with PostgreSQL.

## Deployment

Vercel builds the website from every commit on `main`. The API runs on Render and is deployed by hand after CI has passed. [DEPLOYMENT.md](docs/DEPLOYMENT.md) explains the setup, monitoring and how to go back to an earlier version. `render.yaml` describes a paid setup with a disk; the live server is on the free plan.

## Security

- **The live site is a public demo.** Anyone can create an account, and each account sees only its own results. Email addresses are not asked for and forgotten passwords cannot be reset. Do not upload confidential images.
- For any real use, set `APP_ENV=production` and `AUTH_ENABLED=true` with your own `AUTH_SECRET_KEY`. New accounts are off in production unless `AUTH_ALLOW_REGISTRATION=true`.
- Uploads are limited in size, type and dimensions, and the website sends a strict content security policy. CI scans every change for secrets.
- Found a security problem? Open an issue that only asks for a private contact. Leave out the details.

## Contributing

1. Create a branch from `main`.
2. Add a test that fails without your change.
3. Run the checks under [Tests](#tests).
4. Open a pull request. The backend and website checks must pass before it can be merged.

Do not commit datasets, `.env` files or databases, and do not change accuracy figures without the evaluation file that supports them.

## Licence

No licence has been chosen for this code yet, so all rights are reserved by its author. The dataset has its own licence, CC BY 4.0. Map data © OpenStreetMap contributors.
