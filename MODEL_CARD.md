# Model card

What each part of the analysis does, how well it was measured, and what it cannot do. The measured figures come from
the JSON files in [`backend/data/ml_checkpoints/`](backend/data/ml_checkpoints/); if a number is not there, it was not measured.

| Part | Method | Learned from data? | What was measured |
| :--- | :--- | :--- | :--- |
| Scene class (oil, no oil, lookalike) | `SceneClassifierV2`, a small convolutional network | Yes | 450 held-out scenes |
| Slick outline | `SpillUNet`, a small U-Net | Yes | 450 held-out scenes |
| Single-band images | Classical dark-spot detection | No | Never above "needs human review" |
| Age | Rule from shape and wind | No | Not validated |
| Drift | 3% of wind plus surface current | No | Not validated against real drift tracks |
| Ship score | Eight weighted rules | No | Behaviour tests only; no real cases with a known source |

## Detection

**Data.** The Zenodo Sentinel-1 SAR Oil Spill Dataset: 2,184 training and 386 validation scenes, and its Part III as the
test set (150 oil, 150 no oil, 150 lookalike). See [the dataset licence note](docs/DATASET_LICENSE.md).

**The whole app** on the 450 test scenes (`full_pipeline_evaluation.json`, 2026-12-23):

| Measure | Result |
| :--- | :--- |
| Right class | 75.6% (95% interval 71.4% to 79.3%); 32 refused scenes count as wrong |
| Oil precision / recall | 91.6% / 87.3% |
| Scenes without oil called oil | 4.0% (12 of 300) |
| Oil pixels outlined | 42.4%; only 30.3% for slicks that fill more than 11% of the image |
| Calibration error of the score | 0.071, somewhat overconfident |

**Each model alone.** The classifier got 79.3% right with the ONNX files (78.4% in the PyTorch run). The outline model found
39.5% of all oil pixels, with IoU 0.358. An older figure of 89.6% recall counted scenes without any oil as perfect; do not use it.

**Limits**

- The test scenes were looked at during development, so this is not an independent validation.
- Training and validation scenes were split image by image, not by satellite pass. Neighbouring crops may be in both.
- The outline misses most of a very large slick. Area is then too small.
- Lookalikes such as algae, calm water and ship wakes are the main cause of errors.
- The result is a likely slick, not a confirmed one. It says nothing about thickness, volume or cause.

**Runtime.** The server runs ONNX files exported from the trained PyTorch checkpoints, after checking their recorded
SHA-256 values. If the models cannot be used, the classical method runs instead and the result says so. The commands for training,
evaluation, export and promotion are in [`backend/app/ml/README_ML_STATUS.md`](backend/app/ml/README_ML_STATUS.md).

## Classical detector on the bundled samples

`python -m app.evaluation.evaluate_samples` scores two generated oil scenes (F1 0.997) and one empty scene (0.076% false pixels).
These are clean, artificial images. On the real test set the classical method got only 45.1% of the scenes right.

## Drift

The slick's centre is moved with the surface current plus 3% of the wind, turned 15 degrees, in 30-minute steps: back 24 hours and
forward 48 hours. There is no spreading, no waves and no coastline. The turn is to the right of the wind north of the equator and to the left south of it. The shown range
(0.8 km plus 0.55 km per hour) is a rule of thumb, not a measured error.

**The time of release is unknown.** The "oldest traced point" is 24 hours before the image because the model stops there, not
because the oil was released then. Ships are therefore compared with the whole path.

## Ship score

`backend/app/scoring/attribution.py` compares each ship position with where the slick was at that same hour.

| Factor | Weight |
| :--- | ---: |
| Distance to the slick's position at that time | 24 |
| Time inside the traced drift period | 20 |
| Track inside the slick's estimated position range | 12 |
| Behaviour flags (slow-down, sharp turn, loitering, AIS gap) | 10 |
| Continuous AIS signal | 10 |
| Course towards the slick on approach | 8 |
| Low speed at the closest point | 8 |
| Complete AIS data | 8 |

Every factor after the first counts only in proportion to how well the place and time fit. A slow or well-recorded ship far from the
slick therefore gets almost nothing for it.

The score orders ships for a closer look. It is **not** a probability of guilt, and it has not been checked against real
cases. Only recorded positions are compared, so a file with one position per hour can miss a close pass. Ships without AIS never appear.

## Route planner

Shortest path over about 50 fixed sea waypoints, with a check against coarse land outlines drawn by hand (10 to 30 km inside the real
coast). It knows nothing about depth, shoals, small islands or traffic rules. Not for navigation.
