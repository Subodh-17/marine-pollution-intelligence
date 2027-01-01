"""The bundled image of a documented spill: CSL Virginia, north of Corsica, 8 October 2018 (docs/CSL_VIRGINIA_CASE.md)."""
import math
import os

from fastapi.testclient import TestClient

from app.investigation.orchestrator import run_investigation
from app.main import app

NAME = "csl_virginia_2018-10-08.tif"
SAMPLE = os.path.join(os.path.dirname(__file__), "..", "data", "sample_sar", NAME)
SHIP = (43.246167, 9.4795)  # REMPEC's position of the accident


def _km(a, b):
    return math.hypot((a[0] - b[0]) * 111.1, (a[1] - b[1]) * 111.3 * math.cos(math.radians(a[0])))


def test_the_documented_spill_is_found_at_the_ship():
    scene = run_investigation(mode="real_satellite", image_path=SAMPLE, detector="ml", allow_fallback=False).to_dict()["satellite"]

    assert scene["scene_classification"]["label"] == "Oil"
    assert not scene["fallback_used"]
    assert scene["observed_time"] == "2018-10-08T05:27:42"
    assert not scene["geolocation_is_assumed"]

    outline = [tuple(point) for patch in scene["geometry"]["polygons_latlon"] for point in patch]
    assert min(_km(point, SHIP) for point in outline) < 1.5
    # ESA: about 20 km long on this image
    assert 16 < max(_km(a, b) for a in outline for b in outline) < 26


def test_the_sample_is_listed_with_its_source():
    item = {s["id"]: s for s in TestClient(app).get("/api/satellite/samples").json()}[NAME]
    assert item["is_real_sentinel1"] and not item["is_synthetic"]
    assert item["provenance"] == "planetary_computer_sentinel1_rtc"
    assert "Zenodo" not in item["sample_badge"]
    assert "modified Copernicus Sentinel data (2018)" in item["description"]
