"""A scene whose map position or pixel size could not be read has no area in km², no coordinates,
no drift and no route hazard: those numbers would only describe the default position."""
from __future__ import annotations

import math
import os

import numpy as np
import pytest
import tifffile
from fastapi.testclient import TestClient

import app.investigation.orchestrator as orch
from app.main import app
from app.routing.spill_provider import classify_navigation_hazard
from app.satellite.geotiff_metadata import read_geotiff_metadata

OIL = os.path.join(os.path.dirname(__file__), "..", "data", "sample_sar", "demo_oil_scene_03.tif")
MEASURES = ("area_km2", "perimeter_km", "length_km", "width_km", "orientation_deg", "centroid_lat", "centroid_lon")


def _keys(model, epsg):
    values = [1, 1, 0, 2, 1024, 0, 1, model, 3072 if model == 1 else 2048, 0, 1, epsg]
    return (34735, "H", len(values), values, True)


def _scale_and_tie(size, x, y):
    return [(33550, "d", 3, (size, size, 0.0), True), (33922, "d", 6, (0, 0, 0, x, y, 0.0), True)]


LATLON = [*_scale_and_tie(0.0002, 71.0, 45.0), _keys(2, 4326)]
MERCATOR = [*_scale_and_tie(10.0, 500000.0, 1400000.0), _keys(1, 3857)]


def _write(path, tags, arr=None):
    arr = tifffile.imread(OIL).astype("float32") if arr is None else arr
    if arr.ndim == 3:
        tifffile.imwrite(path, np.ascontiguousarray(np.moveaxis(arr, -1, 0)), photometric="minisblack",
                         planarconfig="separate", extratags=tags)
    else:
        tifffile.imwrite(path, arr, photometric="minisblack", extratags=tags)
    return str(path)


def _upload(path):
    client = TestClient(app)
    with open(path, "rb") as f:
        r = client.post("/api/satellite/upload", files={"file": ("scene.tif", f, "image/tiff")},
                        params={"channel_order": "VH,VV"})
    assert r.status_code == 200
    return client, r.json()


@pytest.fixture(params=[[], MERCATOR], ids=["no position", "Web Mercator"])
def unlocated(request, tmp_path, monkeypatch):
    def no_weather(*args, **kwargs):
        raise AssertionError("weather must not be looked up at a made-up position")
    monkeypatch.setattr(orch, "resolve_environment_conditions", no_weather)
    return _upload(_write(tmp_path / "scene.tif", request.param))


def test_unlocated_slick_has_no_map_measurements(unlocated):
    _, body = unlocated
    sat, drift = body["satellite"], body["drift"]
    assert (sat["canonical_verdict"], sat["geolocation_is_assumed"]) == ("Oil", True)
    assert sat["geometry"]["area_px"] > 1000 and sat["geometry"]["aspect_ratio"] >= 1
    assert {k: sat["geometry"][k] for k in MEASURES} == dict.fromkeys(MEASURES)
    assert (sat["geometry"]["polygon_latlon"], sat["geometry"]["bbox_latlon"], sat["scene_bounds"]) == ([], [], None)
    assert (sat["age_estimate"], body["environment"]) == (None, None)
    assert drift["drift_status"] == "LOCATION_UNKNOWN"
    assert (drift["observed"], drift["probable_origin"], drift["backward_track"], drift["forward_track"]) == (None, None, [], [])
    assert any("location" in n.lower() for n in drift["notes"])
    assert any("location" in n.lower() for n in sat["detection_notes"])
    assert "location" in body["data_sources"]["drift_method"]


def test_unlocated_slick_names_no_vessels(unlocated):
    _, body = unlocated
    gating = body["satellite"]["attribution_gating"]
    assert body["candidates"] == []
    assert (gating["gated"], gating["status"]) == (True, "ABSTAINED_NO_AIS_DATA")
    assert gating["evidence_provenance"]["observed_location_verified"] is False


def test_reports_and_exports_explain_the_unknown_location(unlocated):
    client, body = unlocated
    text = client.get(f"/api/report/{body['id']}", params={"fmt": "markdown"}).json()["markdown"]
    assert "None" not in text.split("## 4.")[1].split("## 10.")[0]
    assert "no slick was" not in text.lower() and "environmental data unavailable" not in text.lower()
    assert f"{body['satellite']['geometry']['area_px']} pixels" in text
    assert client.get(f"/api/report/{body['id']}", params={"fmt": "pdf"}).status_code == 200
    for r in (
        client.get(f"/api/export/{body['id']}/spill_polygon.geojson"),
        client.post("/api/ais/analyze", params={"investigation_id": body["id"]}),
        client.post(f"/api/attribution/analyze?investigation_id={body['id']}", json={"spatial_proximity": 50}),
    ):
        assert r.status_code == 409
        assert "location" in r.json()["detail"].lower() and "no slick" not in r.json()["detail"].lower()
    assert client.get("/api/routes/spills", params={"investigation_id": body["id"]}).json() == []
    assert client.get("/api/command-center").status_code == 200


def test_projected_file_says_how_to_get_a_location(tmp_path):
    _, body = _upload(_write(tmp_path / "scene.tif", MERCATOR))
    note = " ".join(body["satellite"]["detection_notes"])
    assert "EPSG:3857" in note and "EPSG:4326" in note


def test_located_slick_keeps_its_true_area_and_position(tmp_path):
    _, body = _upload(_write(tmp_path / "scene.tif", LATLON))
    geo = body["satellite"]["geometry"]
    side = 0.0002 * 111.32
    assert geo["area_km2"] == pytest.approx(geo["area_px"] * side * side * math.cos(math.radians(45)), rel=0.01)
    assert 44.89 < geo["centroid_lat"] < 45 and 71 < geo["centroid_lon"] < 71.11
    assert body["satellite"]["scene_bounds"]["north"] == pytest.approx(45.0)
    assert body["satellite"]["attribution_gating"]["evidence_provenance"]["observed_location_verified"] is True
    assert body["drift"]["drift_status"] != "LOCATION_UNKNOWN"


def _affine(a, b, d, e, x=71.0, y=20.0):
    return [(34264, "d", 16, (a, b, 0, x, d, e, 0, y, 0, 0, 0, 0, 0, 0, 0, 1), True), _keys(2, 4326)]


C, S_ = 0.0004 * math.cos(math.radians(30)), 0.0004 * math.sin(math.radians(30))


@pytest.mark.parametrize("tags,usable", [
    (_affine(0.0004, 0, 0, -0.0004), True),
    (_affine(0.0004, 1e-9, 1e-9, -0.0004), True),  # rounding, far below one pixel
    (_affine(C, S_, S_, -C), False),
    (_affine(0.0004, float("nan"), 0, -0.0004), False),
    (_affine(0.0, 0, 0, -0.0004), False),
    ([*_scale_and_tie(0.0, 71.0, 20.0), _keys(2, 4326)], False),
    ([*_scale_and_tie(10.0, 71.0, 20.0), _keys(2, 4326)], False),  # metres labelled as degrees
    ([(33550, "d", 3, (0.0004, 0.0004, 0.0), True),
      (33922, "d", 12, (0, 0, 0, 71.0, 20.0, 0, 50, 0, 0, 71.05, 20.01, 0), True), _keys(2, 4326)], False),
], ids=["straight", "rounding", "rotated", "nan", "zero width", "zero size", "leaves the globe", "several tie points"])
def test_only_a_straight_plausible_grid_counts_as_a_location(tmp_path, tags, usable):
    meta = read_geotiff_metadata(_write(tmp_path / "g.tif", tags, np.zeros((64, 64), "float32")))
    assert meta.available is usable
    assert usable or meta.reason


def test_saved_results_with_an_assumed_location_are_not_route_hazards():
    sat = {"attribution_status": "ABSTAINED_NO_AIS_DATA", "scene_classification": {"oil_status": "LIKELY_OIL"},
           "detector_provenance": "ML_REAL_ZENODO_TRAINED"}
    assert classify_navigation_hazard({"mode": "real_satellite", "satellite": sat})[0] == "CONFIRMED_OIL"
    assert classify_navigation_hazard({"mode": "real_satellite", "satellite": {**sat, "geolocation_is_assumed": True}})[0] is None
