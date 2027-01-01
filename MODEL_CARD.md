# Model card

What each part of the analysis does, how well it was measured, and what it cannot do. The measured figures come from
the JSON files in [`backend/data/ml_checkpoints/`](backend/data/ml_checkpoints/), except the right-hand column of the table under Detection,
which was calculated on 2026-12-28 (oil pixels: 2026-12-30).

| Part | Method | Learned from data? | What was measured |
| :--- | :--- | :--- | :--- |
| Scene class (oil, no oil, lookalike) | `SceneClassifierV2`, a small convolutional network | Yes | 450 test scenes, 81 of them not fully unseen (see below) |
| Slick outline | `SpillUNet`, a small U-Net, and a deeper one that sees nearly the whole scene; a pixel is oil when either says so | Yes | The same 450 test scenes |
| Single-band images | Classical dark-spot detection | No | Never above "needs human review" |
| Age | Rule from shape and wind | No | Not validated |
| Drift | 3% of wind plus surface current, with an ensemble for the origin regions | No | Not validated against real drift tracks |
| Ship score | Eight weighted rules | No | Behaviour tests only; no real cases with a known source |

## Detection

**Data.** The Zenodo Sentinel-1 SAR Oil Spill Dataset: 2,184 training and 386 validation scenes, and its Part III as the
test set (150 oil, 150 no oil, 150 lookalike). See [the dataset licence note](docs/DATASET_LICENSE.md).

**Some test scenes are not new to the models.** 81 of the 450 test scenes (66 oil, 5 no oil, 10 lookalike) show the same radar picture, in full or
in part, as a training scene. The overlap is in the dataset's own split. It was found by comparing the scenes' coordinates and then their pixels
(correlation above 0.5 where they overlap). The 32 refused scenes were not checked. The column without these 81 is the fairer estimate.

**The whole app** on the test scenes (`full_pipeline_evaluation.json`, 2026-12-28):

| Measure | All 450 scenes | Without the 81 shared scenes (369) |
| :--- | :--- | :--- |
| Right class; the 32 refused scenes count as wrong | 75.6% (95% interval 71.4% to 79.3%) | **72.1%** (67.3% to 76.4%) |
| Oil precision / recall | 91.6% / 87.3% | **85.7% / 85.7%** |
| Scenes without oil called oil | 4.0% (12 of 300) | **4.2%** (12 of 285) |
| Oil pixels outlined | 53.2% | **50.5%** |
| Outlined pixels that are oil | 90.8% | **93.1%** |
| Overlap of outline and real slick (IoU) | 50.5% | **48.7%** |
| Oil pixels outlined, slicks that fill more than 11% of the image | 40.2% | **39.5%** |
| Calibration error of the score (somewhat overconfident) | 0.071 | **0.083** |

Most of the shared scenes contain oil, so the right-hand column has a smaller share of oil scenes (84 of 369, against 150 of 450). That alone
lowers its oil precision somewhat.

**The second outline network** was added on 2026-12-30. Before, the app outlined 39.9% of the oil pixels, with 96.0% of the outline being oil and an IoU of 39.3%.
The gain in IoU is 9.4 points (95% range 6.6 to 13.0). The combination was chosen with copies of the networks on training regions those copies had not seen, and the conditions for using it were written
down before it was scored here. Two earlier outline models had already been scored on these scenes, so the figures may be slightly flattering. The area came out more
than a quarter too small in 14 of the 72 recognised oil scenes (32 before) and more than a quarter too large in 17 (8 before). On scenes without oil, 0.90% of the pixels
are marked (0.83% before); if such marks are shown, the result says that the scene was not judged to be oil.

**Each model alone**, on all test scenes including the shared ones. The classifier got 79.3% right with the ONNX files (78.4% in the PyTorch run). `SpillUNet` found
39.5% of all oil pixels, with IoU 0.358. An older figure of 89.6% recall counted scenes without any oil as perfect; do not use it.

**Limits**

- The test scenes were looked at during development, so this is not an independent validation.
- Training and validation scenes were split image by image, not by satellite pass. Neighbouring crops may be in both.
- The outline misses most of a very large slick. Area is then too small. For other slicks it can be off in either direction.
- Lookalikes such as algae, calm water and ship wakes are the main cause of errors.
- The result is a likely slick, not a confirmed one. It says nothing about thickness, volume or cause.

**Runtime.** The server runs ONNX files exported from the trained PyTorch checkpoints, after checking their recorded
SHA-256 values. If the models cannot be used, the classical method runs instead and the result says so. The commands for training,
evaluation, export and promotion are in [`backend/app/ml/README_ML_STATUS.md`](backend/app/ml/README_ML_STATUS.md).

**One documented spill.** The app was also run on images of the 2018 CSL Virginia spill, which has a known place, date and source:
[results and limits](docs/CSL_VIRGINIA_CASE.md). One event is not a validation.

## Classical detector on the bundled samples

`python -m app.evaluation.evaluate_samples` scores two generated oil scenes (F1 0.997) and one empty scene (0.076% false pixels).
These are clean, artificial images. On the real test set the classical method got only 45.1% of the scenes right.

## Drift

The slick's centre is moved with the surface current plus 3% of the wind, turned 15 degrees, in 30-minute steps: back 24 hours and
forward 48 hours. There is no coastline. Wave drift is not modelled separately, but Open-Meteo's current
already includes waves and tides, and 3% of the wind usually covers wave drift too, so part of it may be counted twice. The 1% to 4% range
of the wind factor below covers this. The turn is to the right of the wind north of the equator and to the left south of it.

**Origin regions.** 2,000 copies of the slick are moved with inputs that differ as in this table, and the map shows the regions that
hold 50% and 90% of them. The shown range (±km) is the distance from the main track that holds 90% of them; at the image time it is the
radius of the slick. Each copy keeps its values for the whole run. Wind and current are read at the slick's position in the image for every
hour, so changes along the track are not included.

| Input | Values | Basis |
| :--- | :--- | :--- |
| Wind factor | 1% to 4%, the same during one run | [NOAA GNOME](https://gnome.orr.noaa.gov/doc/pygnome/tech_notes.html) |
| Spreading (diffusion) | 10 m²/s | NOAA GNOME, for coastal water |
| Turn from the wind | 0° to 30° | Assumption |
| Error in the current | Standard deviation 0.10 m/s in each direction; 0.30 m/s for hours without a current of their own | Assumption |
| Error in the wind | Standard deviation 1.5 m/s in each direction | Assumption |
| Start position | Evenly over a circle as wide as the slick is long | Measured slick length |

`backend/tests/test_origin_regions.py` checks the calculation against cases with a known answer: steady wind and current, pure diffusion and
a constant current error. **The regions were not checked against real drifters, and against only one real spill, without currents ([CSL Virginia](docs/CSL_VIRGINIA_CASE.md)).** "90%" means 90% of the model runs, not a 90% chance.

**The time of release is unknown.** The "oldest traced point" is 24 hours before the image because the model stops there, not
because the oil was released then. Ships are therefore compared with the whole path.

## Ship score

`backend/app/scoring/attribution.py` compares each ship position with where the slick was at that same hour. Ships inside the search radius
are compared, and also ships inside the slick's own position range where that is wider. The distance is measured to the main track, while the
map shows regions that lean to one side, so a ship can be inside one and outside the other. The range used for the
score never exceeds 20 km and is never wider than it would be with currents for every hour, so not knowing the drift earns no points for
being inside it. A wide range can still add a few points in a rare case, because it lets more positions of a ship count (sharp turns, for example).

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
