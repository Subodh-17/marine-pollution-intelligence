"""Files in WGS 84 UTM (metres) get their true position and area.

The conversion is checked against facts that do not come from its own formula: a known landmark, the
length of the central meridian, and that the map preserves angles. A map that preserves angles and is
right on the central meridian is right everywhere."""
from __future__ import annotations

import math
import os

import numpy as np
import pytest
import tifffile
from fastapi.testclient import TestClient
from scipy.integrate import quad

import app.investigation.orchestrator as orch
from app.main import app
from app.satellite.geotiff_metadata import read_geotiff_metadata
from app.satellite.real_image import load_real_scene
from app.satellite.utm import utm_to_latlon

OIL = os.path.join(os.path.dirname(__file__), "..", "data", "sample_sar", "demo_oil_scene_03.tif")
A, F = 6378137.0, 1 / 298.257223563
E2 = F * (2 - F)


def _tags(epsg, x, y, size=10.0):
    keys = [1, 1, 0, 2, 1024, 0, 1, 1, 3072, 0, 1, epsg]
    return [(33550, "d", 3, (size, size, 0.0), True), (33922, "d", 6, (0, 0, 0, x, y, 0.0), True),
            (34735, "H", len(keys), keys, True)]


def _meridian_radius(lat):
    return A * (1 - E2) / (1 - E2 * math.sin(lat) ** 2) ** 1.5


def test_known_landmark():
    lat, lon = utm_to_latlon(32617, 630084, 4833438)  # CN Tower, Toronto: 43°38'33.24"N 79°23'13.7"W
    assert (lat, lon) == (pytest.approx(43.642567, abs=2e-5), pytest.approx(-79.387139, abs=2e-5))


@pytest.mark.parametrize("lat", [0.0, 12.6, 45.0, 60.0, 83.0])
def test_central_meridian_has_the_right_length(lat):
    northing = 0.9996 * quad(_meridian_radius, 0, math.radians(lat), epsabs=1e-6)[0]
    assert utm_to_latlon(32643, 500000, northing) == (pytest.approx(lat, abs=1e-8), pytest.approx(75.0, abs=1e-9))
    assert utm_to_latlon(32743, 500000, 1e7 - northing) == (pytest.approx(-lat, abs=1e-8), pytest.approx(75.0, abs=1e-9))


@pytest.mark.parametrize("east", [20000, 200000, 700000, 980000])
@pytest.mark.parametrize("north", [1000, 1400000, 5000000, 7500000])
def test_angles_are_preserved_and_distances_nearly(east, north):
    lat, _ = utm_to_latlon(32643, east, north)
    phi = math.radians(lat)

    def ground(de, dn):  # metres north and east on the ellipsoid for a step on the grid
        (a, b), (c, d) = utm_to_latlon(32643, east - de, north - dn), utm_to_latlon(32643, east + de, north + dn)
        across = A / math.sqrt(1 - E2 * math.sin(phi) ** 2) * math.cos(phi)
        return np.array([math.radians(c - a) * _meridian_radius(phi), math.radians(d - b) * across]) / 200

    right, up = ground(100, 0), ground(0, 100)
    assert abs(right @ up) < 1e-6
    assert np.linalg.norm(right) == pytest.approx(np.linalg.norm(up), abs=1e-6)
    assert right[1] > 0 and up[0] > 0
    assert np.linalg.norm(right) == pytest.approx(1, abs=0.004)


def test_utm_upload_gets_its_true_area_and_position(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(orch, "resolve_environment_conditions",
                        lambda lat, lon, *a, **k: asked.append((lat, lon)) or (_ for _ in ()).throw(RuntimeError("off")))
    path = tmp_path / "scene.tif"
    arr = np.ascontiguousarray(np.moveaxis(tifffile.imread(OIL).astype("float32"), -1, 0))
    tifffile.imwrite(path, arr, photometric="minisblack", planarconfig="separate", extratags=_tags(32643, 300000, 1400000))
    with open(path, "rb") as f:
        r = TestClient(app).post("/api/satellite/upload", files={"file": ("scene.tif", f, "image/tiff")},
                                 params={"observed_time": "2026-01-02T03:04Z", "channel_order": "VH,VV"})
    body = r.json()
    sat, geo = body["satellite"], body["satellite"]["geometry"]
    assert (r.status_code, sat["canonical_verdict"], sat["geolocation_is_assumed"]) == (200, "Oil", False)
    assert sat["geolocation_source"] == "embedded_geotiff_metadata"
    assert geo["area_km2"] == pytest.approx(geo["area_px"] * 100 / 1e6, abs=0.001)  # 10 m pixels
    corners = [utm_to_latlon(32643, x, y) for y in (1400000, 1394880) for x in (300000, 305120)]
    assert min(c[0] for c in corners) < geo["centroid_lat"] < max(c[0] for c in corners)
    assert min(c[1] for c in corners) < geo["centroid_lon"] < max(c[1] for c in corners)
    assert len(geo["polygon_latlon"]) > 10
    bounds = sat["scene_bounds"]
    assert bounds["north"] == pytest.approx((corners[0][0] + corners[1][0]) / 2)
    assert bounds["east"] == pytest.approx((corners[1][1] + corners[3][1]) / 2)
    assert asked == [(geo["centroid_lat"], geo["centroid_lon"])]
    assert sat["geotiff_metadata"]["crs_epsg"] == 32643
    assert any("drawn upright" in n for n in sat["detection_notes"])


def test_shrinking_a_large_scene_keeps_its_corners(tmp_path):
    path = str(tmp_path / "large.tif")
    arr = np.random.default_rng(0).uniform(0.1, 0.9, (1500, 3000)).astype("float32")
    tifffile.imwrite(path, arr, photometric="minisblack", extratags=_tags(32733, 600000, 7000000))
    scene = load_real_scene(path)
    h, w = scene.image.shape
    assert max(h, w) <= 1024 and scene.geolocation_is_assumed is False
    for row, col, east, north in ((0, 0, 600000, 7000000), (h, w, 630000, 6985000)):
        assert scene.geotransform.pixel_to_latlon(row, col) == pytest.approx(utm_to_latlon(32733, east, north), abs=1e-9)


@pytest.mark.parametrize("tags,usable", [
    (_tags(32643, 500000, 1400000), True),
    (_tags(32643, 500000, 300), True),  # northern zone reaching just over the equator
    (_tags(3857, 500000, 1400000), False),  # another projection
    (_tags(32661, 500000, 1400000), False),  # polar grid, not UTM
    (_tags(32643, 71.0, 45.0, 0.0002), False),  # degrees labelled as UTM
    (_tags(32643, 999900, 1400000), False),
    (_tags(32643, 500000, 9900000), False),
    (_tags(32601, 100000, 1400000), False),  # crosses the date line
], ids=["normal", "equator", "web mercator", "polar", "degrees", "too far east", "too far north", "date line"])
def test_only_plausible_utm_grids_are_used(tmp_path, tags, usable):
    path = str(tmp_path / "g.tif")
    tifffile.imwrite(path, np.zeros((64, 64), "float32"), photometric="minisblack", extratags=tags)
    meta = read_geotiff_metadata(path)
    assert meta.available is usable
    assert usable or meta.reason


def test_rotated_utm_is_refused(tmp_path):
    path = str(tmp_path / "r.tif")
    matrix = (8.66, 5.0, 0, 500000, 5.0, -8.66, 0, 1400000, 0, 0, 0, 0, 0, 0, 0, 1)
    tifffile.imwrite(path, np.zeros((64, 64), "float32"), photometric="minisblack",
                     extratags=[(34264, "d", 16, matrix, True), _tags(32643, 0, 0)[2]])
    assert read_geotiff_metadata(path).available is False
