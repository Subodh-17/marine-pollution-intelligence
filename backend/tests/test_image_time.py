"""Weather, drift and age belong to the moment the image was taken, never to the moment it was uploaded.
Without that moment they are withheld; area and position do not depend on it and stay."""
from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
import tifffile
from fastapi.testclient import TestClient

import app.drift.model as drift_model
import app.investigation.orchestrator as orch
from app.environment.adapters import EnvironmentDataUnavailable, SyntheticEnvironmentAdapter
from app.environment.met_norway import MetNorwayWeatherAdapter
from app.main import app
from app.reports.generator import generate_csv_report, generate_markdown_report, generate_pdf_report
from app.routing.spill_provider import classify_navigation_hazard
from app.satellite.image_time import parse_image_time, time_from_name
from app.satellite.real_image import load_real_scene

OIL = os.path.join(os.path.dirname(__file__), "..", "data", "sample_sar", "demo_oil_scene_03.tif")
POSITION = [(33550, "d", 3, (0.0002, 0.0002, 0.0), True), (33922, "d", 6, (0, 0, 0, 71.0, 19.0, 0.0), True),
            (34735, "H", 12, (1, 1, 0, 2, 1024, 0, 1, 2, 2048, 0, 1, 4326), True)]
S1_NAME = "S1A_IW_GRDH_1SDV_20190101T051233_20190101T051258_025276_02CB9F_4F1C.tif"
NAME_TIME = datetime(2019, 1, 1, 5, 12, 33)


def _gdal(item, value):
    text = f'<GDALMetadata>\n  <Item name="{item}">{value}</Item>\n</GDALMetadata>'
    return (42112, "s", 0, text, True)


@pytest.fixture
def scene(tmp_path):
    def write(*tags, **kwargs):
        path = str(tmp_path / "scene.tif")
        arr = np.ascontiguousarray(np.moveaxis(tifffile.imread(OIL).astype("float32"), -1, 0))
        tifffile.imwrite(path, arr, photometric="minisblack", planarconfig="separate", extratags=[*POSITION, *tags], **kwargs)
        return path
    return write


@pytest.fixture
def weather_times(monkeypatch):
    asked = []

    def fake(lat, lon, when, **_):
        asked.append(when)
        return SyntheticEnvironmentAdapter().fetch(lat, lon, when)
    monkeypatch.setattr(orch, "resolve_environment_conditions", fake)
    monkeypatch.setattr(drift_model, "resolve_environment_conditions", fake)
    return asked


def _upload(path, name="scene.tif", status=200, headers=None, **params):
    client = TestClient(app)
    with open(path, "rb") as f:
        r = client.post("/api/satellite/upload", files={"file": (name, f, "image/tiff")}, params={"channel_order": "VH,VV", **params}, headers=headers)
    assert r.status_code == status, r.text[:300]
    return client, r.json()


@pytest.mark.parametrize("name,expected", [
    (S1_NAME, NAME_TIME),
    ("s1a-iw-grd-vv-20190101t051233-20190101t051258-025276-02cb9f-001.tiff", NAME_TIME),
    ("Subset_S1C_IW_GRDH_1SDV_20250601T010203_20250601T010228_Orb_TC.tif", datetime(2025, 6, 1, 1, 2, 3)),
    ("S1A_IW_GRDH_1SDV_20191301T051233_x.tif", None),
    ("S1A_IW_GRDH_1SDV_29990101T051233_x.tif", None),
    ("export_20190101T051233.tif", None),  # could be when the file was made
    ("scene.tif", None),
    (None, None),
])
def test_sentinel_1_names_carry_the_time(name, expected):
    assert time_from_name(name) == expected


@pytest.mark.parametrize("text,expected", [
    ("2019-01-01T05:12Z", datetime(2019, 1, 1, 5, 12)),
    ("2019-01-01 05:12:33.5", datetime(2019, 1, 1, 5, 12, 33, 500000)),
    ("2019-01-01T05:12:00+05:30", datetime(2018, 12, 31, 23, 42)),
    *((bad, None) for bad in ("2019-01-01", "1546300800", "yesterday", "", "2999-01-01T00:00Z", "1950-01-01T00:00Z",
                              "0001-01-01T00:00+14:00", "2019-02-30T00:00Z", "2019-01-01T05:12 05:30")),
])
def test_only_a_full_plausible_time_counts(text, expected):
    assert parse_image_time(text) == expected


def test_file_metadata_gives_the_time_but_not_the_date_the_file_was_written(scene):
    assert load_real_scene(scene(_gdal("ACQUISITION_START_TIME", "2019-01-01T05:12:33")), channel_order="VH,VV").acquired_at == NAME_TIME
    assert load_real_scene(scene(_gdal("ACQUISITIONDATETIME", "2019-01-01 05:12:33")), channel_order="VH,VV").acquired_at == NAME_TIME
    assert load_real_scene(scene(_gdal("ACQUISITIONDATETIME", "2019-01-01")), channel_order="VH,VV").acquired_at is None
    assert load_real_scene(scene(datetime="2019:01:01 05:12:33"), channel_order="VH,VV").acquired_at is None


def test_unknown_time_withholds_weather_and_drift_but_keeps_position(scene, weather_times):
    client, body = _upload(scene())
    sat, drift = body["satellite"], body["drift"]
    assert (sat["canonical_verdict"], sat["observed_time"], sat["observed_time_source"]) == ("Oil", None, None)
    assert weather_times == []
    assert (body["environment"], sat["age_estimate"], body["candidates"]) == (None, None, [])
    assert sat["geometry"]["area_km2"] > 1 and len(sat["geometry"]["polygon_latlon"]) > 10 and sat["scene_bounds"]
    assert (drift["drift_status"], drift["probable_origin"], drift["backward_track"], drift["forward_track"]) == ("TIME_UNKNOWN", None, [], [])
    assert (drift["observed"]["lat"], drift["observed"]["timestamp"]) == (round(sat["geometry"]["centroid_lat"], 5), None)
    assert any("when the image was taken" in n for n in sat["detection_notes"])
    assert "time unknown" in body["data_sources"]["drift_method"]
    assert classify_navigation_hazard(body)[0] == "CONFIRMED_OIL"  # its place is known, so ships still avoid it

    r = client.post("/api/ais/analyze", params={"investigation_id": body["id"]})
    assert r.status_code == 409 and "when the image was taken" in r.json()["detail"]
    inv = orch.get_investigation(body["id"])
    report = generate_markdown_report(inv)
    assert "Image taken: **unknown**" in report and report.count("image time is unknown") >= 4
    assert "environmental data unavailable" not in report and "no slick" not in report.lower()
    assert "image_taken_utc,unknown" in generate_csv_report(inv)
    assert os.path.getsize(generate_pdf_report(inv, scene() + ".pdf")) > 1000


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("name,params,expected,source", [
    ("scene.tif", {"observed_time": "2019-03-04T10:20Z"}, datetime(2019, 3, 4, 10, 20), "entered_by_user"),
    (S1_NAME, {}, NAME_TIME, "file"),
    (S1_NAME, {"observed_time": "2019-03-04T10:20Z"}, datetime(2019, 3, 4, 10, 20), "entered_by_user"),
])
def test_weather_and_drift_use_the_image_time(scene, weather_times, asynchronous, name, params, expected, source):
    client, body = _upload(scene(), name, 202 if asynchronous else 200, async_job=asynchronous, **params)
    if asynchronous:
        for _ in range(300):
            job = client.get(f"/api/jobs/{body['id']}").json()
            if job["status"] in ("completed", "failed"):
                break
            time.sleep(0.1)
        body = client.get(f"/api/spill/{job['result_investigation_id']}").json()
    sat, drift = body["satellite"], body["drift"]
    assert (sat["observed_time"], sat["observed_time_source"]) == (expected.isoformat(), source)
    assert weather_times[0] == expected and max(abs(t - expected) for t in weather_times) <= timedelta(days=2)
    assert drift["observed"]["timestamp"] == expected.isoformat()
    assert datetime.fromisoformat(drift["probable_origin"]["timestamp"]) == expected - timedelta(hours=24)
    assert any("differs" in n for n in sat["detection_notes"]) is (name == S1_NAME and source == "entered_by_user")


@pytest.mark.parametrize("value", ["2999-01-01T00:00Z", "2019-01-01", "soon"])
def test_an_unusable_entered_time_is_refused(scene, value):
    _, body = _upload(scene(), status=422, observed_time=value)
    assert "UTC" in body["detail"]


def test_repeating_an_upload_with_another_time_is_not_the_same_request(scene, weather_times):
    key = {"Idempotency-Key": "image-time-conflict-1"}
    _upload(scene(), headers=key, observed_time="2019-03-04T10:20Z")
    _upload(scene(), headers=key, observed_time="2019-03-04T10:20Z")
    _upload(scene(), status=422, headers=key, observed_time="2020-03-04T10:20Z")


def test_forecast_weather_is_not_used_for_an_image_taken_a_day_earlier(monkeypatch):
    now = datetime.now(timezone.utc)
    details = {"wind_speed": 5.0, "wind_from_direction": 90.0}
    series = [{"time": (now + timedelta(hours=h)).isoformat(), "data": {"instant": {"details": details}}} for h in range(6)]
    adapter = MetNorwayWeatherAdapter()
    monkeypatch.setattr(adapter, "_fetch_timeseries", lambda *a: series)
    monkeypatch.setattr("app.environment.open_meteo.OpenMeteoOceanAdapter._fetch_with_retries",
                        lambda *a, **k: (_ for _ in ()).throw(EnvironmentDataUnavailable("off")))
    assert adapter.fetch(10.31, 60.17, now).wind_speed_ms == 5.0
    with pytest.raises(EnvironmentDataUnavailable):
        adapter.fetch(10.31, 60.17, now - timedelta(hours=30))
