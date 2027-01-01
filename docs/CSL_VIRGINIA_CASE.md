# Check on a documented spill: CSL Virginia, 2018

One real spill, chosen before the app had been run on it. No model, threshold or setting was changed for it.
It is one event in one sea area, so it shows how the app behaves on a known case. It does not measure accuracy.

## What happened

On 7 October 2018 the ro-ro ship Ulysse struck the container ship CSL Virginia, which was at anchor north of Cap Corse. Heavy fuel leaked from
CSL Virginia, and the two ships stayed locked together until 11 October. So the source, its place and its date are known.

| Fact | Value | Source |
| :--- | :--- | :--- |
| Place | 43.2462° N, 9.4795° E | [REMPEC](https://www.rempec.org/en/our-work/pollution-preparedness-and-response/response/accident-map/2018-corsica-oil-spill) |
| Ships separated on 11 October; oil drifted north-west | | [Cedre](https://cedre.fr/en/resources/incident-information-sheets/csl-virginia) |
| Slick length | about 20 km, 35 km and 60 km on the three images below | [ESA](https://www.esa.int/ESA_Multimedia/Images/2018/10/Oil_spill_spread) |

## Result

`python scripts/csl_virginia_spill.py FOLDER` fetches the images, runs the whole app on them and prints this table (run on 1 January 2027).

| Image (UTC) | Verdict | Outlined | End to end | Published length | Slick's centre to the ship | Path traced back 24 h, to the ship |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 26 September 05:27, before the spill | **Not oil** (lookalike; oil score 1%) | none | | | | |
| 8 October 05:27 | **Oil** (85%) | 13 km² | 22 km | about 20 km | 12.8 km | 7.2 km (range ±58 km) |
| 8 October 17:21 | **Oil** (99%) | 49 km² | 28 km | about 35 km | 25.8 km | 14.3 km (±61 km) |
| 9 October 17:14, 80 km wide | **Missed** (lookalike; oil score 3%) | 97 km², much of it wrong | | about 60 km | | |
| 9 October 17:14, 31 km wide | **Oil** (99%) | 38 km² | 37 km | slick extends beyond this view | 4.0 km | 10.2 km (±64 km) |

**What worked**

- On the first image the outline follows the slick along its length and ends within 1 km of the ship.
- The same sea area before the spill gave no alarm.
- The traced path moved towards the ship on both 8 October images.

**What did not**

- **The wide 9 October view was missed.** ESA describes a large dark patch of calm water in it. That patch decided the verdict for the whole image, and part
  of it was outlined. The 31 km view was added after this result; it covers the same area as the 8 October morning image. Cut wide images down to the area of interest.
- **The patch of oil beside the ship was left out** on the evening of 8 October. That outline ends about 7 km from the ship.
- **The traced-back position is too uncertain to name a source.** Open-Meteo has no ocean currents for 2018, so the path uses wind only, and the shown
  range is about 60 km. The app says this in the result.
- **The length shown in the app is too short for a bent slick.** It is the long axis of the whole shape: 13 km on the first image, against 22 km from end to end.
- **The outlined area is smaller than a published one.** [Splash247](https://splash247.com/cleanup-operations-continue-in-the-mediterranean/), quoting an official report, gives
  88 km² for 8 October, without saying how it was measured. The app outlined 13 and 49 km².

**Not checked:** whether the app's list of nearby ships names CSL Virginia and Ulysse. It needs the server's Global Fishing Watch token. To see it, open the
Corsica sample on the website.

## The images

Sentinel-1A and 1B, IW mode, VV and VH, from the `sentinel-1-rtc` collection of
[Microsoft Planetary Computer](https://planetarycomputer.microsoft.com/dataset/sentinel-1-rtc) (CC BY 4.0). Contains modified Copernicus Sentinel data (2018).
Changes: cut out, converted to decibels and rounded to 0.1 dB. The product names are in the script.

These images are terrain-corrected gamma nought, while the models were trained on sigma nought. Over the sea the two differ by an offset that changes slowly
across the image, and the app rescales each image, so this should matter little. That was not tested separately.

`backend/data/sample_sar/csl_virginia_2018-10-08.tif` is the 8 October morning image with 30 m pixels. The app offers it as a sample, and
`backend/tests/test_csl_virginia_spill.py` checks it.
