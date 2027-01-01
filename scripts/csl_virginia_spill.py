"""Check the app on a documented oil spill: CSL Virginia, north of Corsica, October 2018.

    python scripts/csl_virginia_spill.py FOLDER

Fetches four Sentinel-1 images into FOLDER (about 130 MB, no account needed), runs the whole app on them and prints a table.
Results and sources: docs/CSL_VIRGINIA_CASE.md. Wind comes from Open-Meteo's archive.
Images: Microsoft Planetary Computer, collection sentinel-1-rtc (CC BY 4.0). Contains modified Copernicus Sentinel data (2018).
"""
import io
import math
import os
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import tifffile

URL = ("https://planetarycomputer.microsoft.com/api/data/v1/item/bbox/{box}/{w}x{h}.tif?collection=sentinel-1-rtc&item={item}_rtc"
       "&assets=vv&assets=vh&asset_as_band=true&coord_crs=epsg:32632&dst_crs=epsg:32632&resampling=average&return_mask=false")
SHIP = (43.246167, 9.4795)  # where REMPEC places the accident; CSL Virginia stayed there
SAMPLE = Path(__file__).resolve().parents[1] / "backend/data/sample_sar/csl_virginia_2018-10-08.tif"
# name: (Sentinel-1 product, west and north edge in metres of UTM zone 32N, width and height in pixels, metres per pixel)
SCENES = {
    "2018-09-26_before": ("S1A_IW_GRDH_1SDV_20180926T052742_20180926T052807_023865_029AC2", 513500, 4809720, 3072, 3072, 10),
    "2018-10-08_morning": ("S1A_IW_GRDH_1SDV_20181008T052742_20181008T052807_024040_02A081", 513500, 4809720, 3072, 3072, 10),
    "2018-10-08_evening": ("S1B_IW_GRDH_1SDV_20181008T172145_20181008T172210_013064_01822C", 509500, 4813720, 3072, 3072, 10),
    "2018-10-09_evening": ("S1A_IW_GRDH_1SDV_20181009T171427_20181009T171452_024062_02A131", 488000, 4828000, 4000, 3000, 20),
}


def _quarter(item: str, west: int, north: int, w: int, h: int, step: int) -> np.ndarray:
    """One part of a scene. The service shrinks anything wider than 2048 pixels without saying so."""
    url = URL.format(box=f"{west},{north - h * step},{west + w * step},{north}", w=w, h=h, item=item)
    request = urllib.request.Request(url, headers={"User-Agent": "marine-pollution-intelligence/1.0"})
    with urllib.request.urlopen(request, timeout=300) as r:
        part = np.squeeze(tifffile.imread(io.BytesIO(r.read())))
    part = part if part.shape[0] == 2 else np.moveaxis(part, -1, 0)
    if part.shape != (2, h, w):
        raise RuntimeError(f"asked for {(2, h, w)}, got {part.shape}")
    return part


def _write(target: Path, linear: np.ndarray, item: str, west: float, north: float, step: float) -> None:
    """Backscatter in decibels, VV then VH, with place and time. 0.1 dB steps are far below the speckle and halve the file. No data is NaN."""
    db = 10 * np.log10(linear, out=np.full(linear.shape, np.nan, np.float32), where=linear > 0)
    geo = (1, 1, 0, 3, 1024, 0, 1, 1, 1025, 0, 1, 1, 3072, 0, 1, 32632)
    names = "".join(f'<Item name="DESCRIPTION" sample="{i}" role="description">{band}</Item>' for i, band in enumerate(("VV", "VH")))
    about = f'<GDALMetadata><Item name="ACQUISITION_START_TIME">{item[17:32]}</Item>{names}</GDALMetadata>'
    tifffile.imwrite(target, np.round(db, 1), photometric="minisblack", planarconfig="separate", compression="deflate", metadata=None,
                     software="Contains modified Copernicus Sentinel data (2018)", extratags=[
        (33550, "d", 3, (float(step), float(step), 0.0), True), (33922, "d", 6, (0.0, 0.0, 0.0, float(west), float(north), 0.0), True),
        (34735, "H", len(geo), geo, True), (42112, "s", 0, about, True)])


def fetch(name: str, folder: Path) -> Path:
    item, west, north, width, height, step = SCENES[name]
    target = folder / f"{name}.tif"
    if not target.exists():
        w, h = width // 2, height // 2
        rows = [np.concatenate([_quarter(item, west + x * w * step, north - y * h * step, w, h, step) for x in (0, 1)], axis=2) for y in (0, 1)]
        linear = np.concatenate(rows, axis=1)
        _write(target, linear, item, west, north, step)
        if name == "2018-10-08_morning":  # the sample in the app: the same area, 30 m pixels
            _write(SAMPLE, linear.reshape(2, height // 3, 3, width // 3, 3).mean(axis=(2, 4)), item, west, north, step * 3)
        if name == "2018-10-09_evening":  # the part that the 8 October morning image shows
            _, west2, north2, size, _, step2 = SCENES["2018-10-08_morning"]
            row, col, n = (north - north2) // step, (west2 - west) // step, size * step2 // step
            _write(folder / f"{name}_close.tif", linear[:, row:row + n, col:col + n], item, west2, north2, step)
    return target


def _km(a: tuple, b: tuple) -> float:
    return math.hypot((a[0] - b[0]) * 111.1, (a[1] - b[1]) * 111.3 * math.cos(math.radians(a[0])))


def check(path: Path) -> str:
    from app.investigation.orchestrator import run_investigation

    result = run_investigation(mode="real_satellite", image_path=str(path), detector="auto").to_dict()
    scene, slick, drift = result["satellite"], result["satellite"]["geometry"], result["drift"] or {}
    verdict = scene["scene_classification"]
    row = f"| {path.stem} | {verdict['label']} ({verdict['probabilities']['Oil']:.1%} oil) |"
    if not slick:
        return row + " none | | | |"
    outline = [tuple(p) for patch in slick["polygons_latlon"] for p in patch]
    origin = drift.get("probable_origin")
    traced = f"{_km((origin['lat'], origin['lon']), SHIP):.1f} km (±{origin['uncertainty_km']:.0f})" if origin else "no weather data"
    return (f"{row} {slick['area_km2']:.0f} km² | {max(_km(a, b) for a in outline for b in outline):.0f} km |"
            f" {_km((slick['centroid_lat'], slick['centroid_lon']), SHIP):.1f} km | {traced} |")


if __name__ == "__main__":
    folder = Path(sys.argv[1]).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda n: fetch(n, folder), SCENES))

    os.environ.update(DATABASE_ENABLED="false", ENV_PROVIDER="open_meteo", LOG_LEVEL="WARNING", ARTIFACTS_DIR=str(folder / "results"))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
    print("| Image | Verdict | Outlined | End to end | Slick's centre to ship | 24 h back to ship |\n| :--- | :--- | :--- | :--- | :--- | :--- |")
    for image in sorted(folder.glob("2018-*.tif")) + [SAMPLE]:
        print(check(image), flush=True)
