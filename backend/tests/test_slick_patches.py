"""A slick often lies in several patches. Each one must be drawn, avoided and covered by the start of the drift."""
import math
import time

import numpy as np
import pytest

from app.ais.pipeline import haversine_km
from app.drift.ensemble import Ensemble
from app.routing import spill_provider
from app.routing.avoidance_engine import plan_maritime_route
from app.routing.geometry import distance_point_to_segment_nm, expand_polygon_buffer
from app.routing.models import GeoPoint
from app.satellite.characterization import characterize_slick
from app.satellite.synthetic import SceneGeoTransform

SCENE = SceneGeoTransform(19.6, 70.5, -0.001, 0.001)
START, END = GeoPoint(lat=18.94, lon=72.84), GeoPoint(lat=19.05, lon=70.4)  # the usual route runs along 19.05 N


def _mask(*boxes):
    mask = np.zeros((1000, 1000), bool)
    for row, col, height, width in boxes:
        mask[row:row + height, col:col + width] = True
    return mask


BIG_AWAY, SMALL_ON_THE_ROUTE = (50, 100, 60, 90), (545, 500, 10, 14)


def _case(geometry, monkeypatch, **changes):
    case = {"mode": "real_satellite", "satellite": {
        "geometry": {**geometry.to_dict(), **changes}, "attribution_gating": {"status": "ATTRIBUTION_PERMITTED"},
        "scene_classification": {"oil_status": "OIL"}, "detector_provenance": "ML_REAL_ZENODO_TRAINED"}}
    monkeypatch.setattr(spill_provider, "get_investigation", lambda _id: case)
    return spill_provider.resolve_active_spill_zones(investigation_id="case1")


def _distance_nm(route, outline):
    legs = zip(route.coordinates, route.coordinates[1:])
    return min(distance_point_to_segment_nm(*p, *a, *b) for a, b in legs for p in outline)


def test_the_route_avoids_the_smaller_patch_too(monkeypatch):
    slick = characterize_slick(_mask(BIG_AWAY, SMALL_ON_THE_ROUTE), 0.9, SCENE)
    zones = _case(slick, monkeypatch)
    assert [z.id for z in zones] == ["inv_case1", "inv_case1_patch2"]
    plan = plan_maritime_route(START, END, spill_buffer_nm=2.0, spill_zones=zones)
    assert plan.recommended_route_type == "spill_avoiding" and plan.baseline_route.intersects_spill
    assert all(_distance_nm(plan.spill_avoiding_route, z.polygon_latlon) >= 2.0 for z in zones)


def test_the_start_area_reaches_every_patch():
    slick = characterize_slick(_mask((500, 50, 20, 20), (500, 900, 20, 20)), 0.9, SCENE)
    farthest = max(haversine_km(slick.centroid_lat, slick.centroid_lon, lat, lon) for ring in slick.polygons_latlon for lat, lon in ring)
    assert farthest > 40 and slick.reach_km == pytest.approx(farthest, rel=0.01)
    start = Ensemble(slick.reach_km, 0.03, 15).offsets_km(1, 0, (0, 0))
    assert np.hypot(*start.T).max() > 0.98 * farthest


def test_a_slick_in_one_piece_keeps_its_values():
    slick = characterize_slick(_mask(BIG_AWAY), 0.9, SCENE)
    assert slick.polygons_latlon == [slick.polygon_latlon] and slick.component_count == 1
    ellipse = np.fromfunction(lambda r, c: ((r - 500) / 40) ** 2 + ((c - 500) / 120) ** 2 <= 1, (1000, 1000))
    slick = characterize_slick(ellipse, 0.9, SceneGeoTransform(0.5, 70.5, -0.001, 0.001))
    assert slick.reach_km == pytest.approx(slick.length_km / 2, rel=0.01)


def test_an_unknown_location_gives_no_outline_of_any_patch():
    slick = characterize_slick(_mask(BIG_AWAY, SMALL_ON_THE_ROUTE), 0.9, SCENE).without_location()
    assert (slick.polygon_latlon, slick.polygons_latlon, slick.reach_km) == ([], [], None)


def test_a_case_saved_before_this_field_still_gives_its_one_outline(monkeypatch):
    slick = characterize_slick(_mask(SMALL_ON_THE_ROUTE), 0.9, SCENE)
    [zone] = _case(slick, monkeypatch, polygons_latlon=None)
    assert zone.id == "inv_case1" and zone.polygon_latlon == slick.polygon_latlon and zone.area_km2 == slick.area_km2


def test_a_slick_in_many_patches_does_not_push_out_other_cases_or_take_long(monkeypatch):
    rng = np.random.default_rng(5)
    slick = characterize_slick(_mask(*[(r, c, 8, 9) for r, c in rng.integers(300, 800, (60, 2))]), 0.9, SCENE)
    assert slick.component_count > 40
    zones = _case(slick, monkeypatch)
    assert len(zones) == slick.component_count
    began = time.perf_counter()
    plan = plan_maritime_route(START, END, spill_buffer_nm=2.0, spill_zones=zones)
    assert time.perf_counter() - began < 5
    assert all(_distance_nm(plan.spill_avoiding_route, z.polygon_latlon) >= 2.0 for z in zones)

    cases = {f"case{n}": spill_provider.get_investigation("any") for n in range(3)}
    monkeypatch.setattr(spill_provider, "_STORE", cases)
    monkeypatch.setattr(spill_provider._db, "list_investigations", lambda **_: [])
    assert {z.id.split("_patch")[0] for z in spill_provider.resolve_active_spill_zones()} == {f"inv_{c}" for c in cases}


def test_the_buffer_is_as_wide_as_asked_all_around_a_long_thin_slick():
    for lat in (0.0, 19.0, 60.0):
        for angle in (0, 45, 90):
            a = math.radians(angle)
            slick = [[lat + (x * math.sin(a) + y * math.cos(a)) / 60, 71 + (x * math.cos(a) - y * math.sin(a)) / 60 / math.cos(math.radians(lat))]
                     for x, y in [(x, 0.2) for x in range(-10, 11)] + [(x, -0.2) for x in range(10, -11, -1)]]
            zone = expand_polygon_buffer(slick, 2.0)
            edges = list(zip(zone, zone[1:] + zone[:1]))
            assert min(distance_point_to_segment_nm(*p, *a, *b) for p in slick for a, b in edges) == pytest.approx(2.0, abs=0.05)


def test_the_export_and_a_chosen_slick_hold_every_patch():
    from fastapi.testclient import TestClient
    from app.investigation import orchestrator
    from app.main import app

    client = TestClient(app)
    inv = client.post("/api/spill/detect", json={"mode": "demo"}).json()
    slick = characterize_slick(_mask(BIG_AWAY, SMALL_ON_THE_ROUTE), 0.9, SCENE)
    orchestrator._STORE[inv["id"]].satellite["geometry"] = slick.to_dict()
    [feature] = client.get(f"/api/export/{inv['id']}/spill_polygon.geojson").json()["features"]
    assert feature["geometry"]["type"] == "MultiPolygon" and len(feature["geometry"]["coordinates"]) == 2
    assert all(ring[0] == ring[-1] for [ring] in feature["geometry"]["coordinates"])
    plan = client.post("/api/routes/plan", json={
        "origin": START.model_dump(), "destination": END.model_dump(), "investigation_id": inv["id"], "active_spill_ids": [f"inv_{inv['id']}"]}).json()
    assert len(plan["spill_zones"]) == 2 and plan["recommended_route_type"] == "spill_avoiding"
