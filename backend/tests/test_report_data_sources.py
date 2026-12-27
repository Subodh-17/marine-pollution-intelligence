"""Currents and waves that no provider gave must never look like measured zeros, and the report must
name the data each run really used."""
from __future__ import annotations

import copy
import os
from datetime import datetime, timezone

import numpy as np
import pytest
import tifffile
from fastapi.testclient import TestClient

import app.drift.model as drift_model
import app.investigation.orchestrator as orch
from app.config import get_settings
from app.drift.model import run_drift
from app.environment.adapters import EnvironmentConditions, RealWeatherOceanAdapter
from app.environment.met_norway import MetNorwayWeatherAdapter, _MetNorwayCache
from app.environment.open_meteo import OpenMeteoOceanAdapter, get_open_meteo_cache
from app.main import app
from app.persistence import db
from app.reports.generator import generate_markdown_report

OIL = os.path.join(os.path.dirname(__file__), "..", "data", "sample_sar", "demo_oil_scene_03.tif")
POSITION = [(33550, "d", 3, (0.0002, 0.0002, 0.0), True), (33922, "d", 6, (0, 0, 0, 71.0, 19.0, 0.0), True),
            (34735, "H", 12, (1, 1, 0, 2, 1024, 0, 1, 2, 2048, 0, 1, 4326), True)]
WHEN = datetime(2026, 8, 28, 6, tzinfo=timezone.utc)


class _Response:
    status_code, headers = 200, {}

    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


@pytest.fixture
def open_meteo(monkeypatch):
    """Answers with 7 m/s wind and only the sea values given to it."""
    sea = {}

    def fake_get(self, url, params, timeout):
        hours = [f"{params['start_date']}T{h:02d}:00" for h in range(24)]
        values = sea if "marine" in url else {"wind_speed_10m": 7.0, "wind_direction_10m": 90.0}
        return _Response({"hourly": {"time": hours, **{k: [v] * 24 for k, v in values.items()}}})

    monkeypatch.setattr(OpenMeteoOceanAdapter, "_http_get", fake_get)
    monkeypatch.setenv("ENV_PROVIDER", "open_meteo")
    get_settings.cache_clear()
    get_open_meteo_cache().clear()
    yield sea
    get_open_meteo_cache().clear()


def _sea(env):
    return env.current_speed_ms, env.current_dir_deg, env.wave_height_m


def test_open_meteo_keeps_missing_apart_from_measured_zero(open_meteo):
    assert _sea(OpenMeteoOceanAdapter().fetch(19.0, 71.0, WHEN)) == (None, None, None)

    get_open_meteo_cache().clear()
    open_meteo.update(wave_height=0.0)
    waves_only = OpenMeteoOceanAdapter().fetch(19.0, 71.0, WHEN)
    assert _sea(waves_only) == (None, None, 0.0)
    assert (waves_only.current_provider, waves_only.wave_provider) == ("UNAVAILABLE", "OPEN_METEO_MARINE")

    get_open_meteo_cache().clear()
    open_meteo.update(ocean_current_velocity=0.0, ocean_current_direction=0.0)
    assert _sea(OpenMeteoOceanAdapter().fetch(19.0, 71.0, WHEN)) == (0.0, 0.0, 0.0)


@pytest.mark.parametrize("given,expected", [
    ({}, (None, None, None)),
    ({"ocean_current_velocity": 3.6, "ocean_current_direction": 45.0}, (1.0, 45.0, None)),
    ({"wave_height": 1.25}, (None, None, 1.25)),
])
def test_met_norway_returns_only_what_the_sea_service_gave(open_meteo, monkeypatch, given, expected):
    open_meteo.update(given)
    now = datetime.now(timezone.utc)
    step = {"time": now.isoformat(), "data": {"instant": {"details": {"wind_speed": 5.0, "wind_from_direction": 10.0}}}}
    adapter = MetNorwayWeatherAdapter(cache=_MetNorwayCache())
    monkeypatch.setattr(adapter, "_http_get", lambda *a, **k: _Response({"properties": {"timeseries": [step]}}))
    assert _sea(adapter.fetch(19.0, 71.0, now)) == expected


def test_configured_provider_without_waves_or_valid_time_says_so():
    env = RealWeatherOceanAdapter()._parse_response(
        {"wind_speed_ms": 5, "wind_dir_deg": 10, "current_speed_ms": 0, "current_dir_deg": 0})
    assert _sea(env) == (0.0, 0.0, None)
    assert env.data_valid_time is None


def _drift(monkeypatch, current_for_step):
    steps = []

    def fake(lat, lon, when, **_):
        steps.append(when)
        speed = current_for_step(len(steps))
        return EnvironmentConditions(7.0, 90.0, speed, speed, None, "REAL_OPEN_METEO")

    monkeypatch.setattr(drift_model, "resolve_environment_conditions", fake)
    return run_drift(19.0, 71.0, WHEN)


def test_missing_currents_leave_the_track_unchanged_but_are_stated(monkeypatch):
    zero, missing = _drift(monkeypatch, lambda _: 0.0), _drift(monkeypatch, lambda _: None)
    path = lambda d: [(p.timestamp, p.lat, p.lon) for p in d.backward_track + d.forward_track]
    assert path(missing) == path(zero)
    # Unknown currents are not the same as measured zero currents, so the region to search grows.
    assert missing.backward_track[0].region_90_km2 > zero.backward_track[0].region_90_km2
    assert (zero.drift_status, missing.drift_status) == ("COMPLETED", "DEGRADED_PARTIAL_WIND")
    assert "Ocean currents were not available and are not included in this drift" in missing.notes[-1]

    partly = _drift(monkeypatch, lambda step: None if step > 20 else 0.4)
    assert "for part of this drift" in partly.notes[-1]


@pytest.fixture
def wind_only_case(open_meteo, tmp_path):
    path = tmp_path / "scene.tif"
    arr = np.ascontiguousarray(np.moveaxis(tifffile.imread(OIL).astype("float32"), -1, 0))
    tifffile.imwrite(path, arr, photometric="minisblack", planarconfig="separate", extratags=POSITION)
    client = TestClient(app)
    with open(path, "rb") as f:
        r = client.post("/api/satellite/upload", files={"file": ("scene.tif", f, "image/tiff")},
                        params={"channel_order": "VH,VV", "observed_time": "2026-08-28T06:00Z"})
    assert r.status_code == 200, r.text[:300]
    return client, r.json()


def _section(report, number):
    return report.split(f"\n## {number}. ")[1].split("\n## ")[0]


def test_wind_only_run_reports_the_real_source_and_what_was_missing(wind_only_case):
    client, body = wind_only_case
    stored = db.load_investigation(body["id"])["environment"]
    for env in (body["environment"], stored):
        assert (env["wind_speed_ms"], env["current_speed_ms"], env["current_dir_deg"], env["wave_height_m"]) == (7.0, None, None, None)

    report = client.get(f"/api/report/{body['id']}").json()["markdown"]
    weather, limits = _section(report, 6), _section(report, 15)
    assert "- Wind: 7.0 m/s from 90.0° — Open-Meteo (NOAA GFS / ECMWF)" in weather
    assert "- Current: Not available\n- Wave height: Not available" in weather
    assert "Wind data valid for: 2026-08-28 06:00 UTC" in weather
    assert "wind from Open-Meteo (NOAA GFS / ECMWF). Wind data valid for: 2026-08-28 06:00 UTC." in limits
    assert "Not available for this run: ocean currents, wave height." in limits
    assert "Satellite scene: Uploaded satellite image." in limits and "Ship data: not used." in limits
    assert "Ocean currents were not available and are not included in this drift" in _section(report, 7)
    assert "network access" not in report


def test_measured_zeros_are_printed(open_meteo):
    open_meteo.update(ocean_current_velocity=0.0, ocean_current_direction=0.0, wave_height=0.0)
    inv = orch.run_investigation(mode="demo", observed_time_override=WHEN.replace(tzinfo=None))
    for report in (generate_markdown_report(inv), generate_markdown_report(_reopen(inv))):
        weather = _section(report, 6)
        assert "- Current: 0.0 m/s toward 0.0° — Copernicus Marine, via Open-Meteo" in weather
        assert "- Wave height: 0.0 m — Open-Meteo Marine" in weather
        assert "\n- Data valid for: 2026-08-28 06:00 UTC" in weather
        assert "Not available for this run" not in report


def test_demo_report_uses_plain_labels_and_calls_its_data_simulated():
    report = generate_markdown_report(orch.run_investigation(mode="demo"))
    limits = _section(report, 15)
    assert limits.startswith("Limitations")
    for line in ("Satellite scene: Simulated demonstration data.", "Ship data: Simulated demonstration data.",
                 "wind from Simulated demonstration data"):
        assert line in limits
    for code in ("SYNTHETIC_DEMO", "SYNTHETIC_TRIGONOMETRIC_DEMO", "CLASSICAL_DARK_SPOT", "hybrid_dark_spot_morphology"):
        assert code not in report


def test_demo_report_does_not_claim_its_position_came_from_a_file():
    section = _section(generate_markdown_report(orch.run_investigation(mode="demo")), 2)
    assert "GeoTIFF" not in section and "(set by the simulated scenario, not read from a file)" in section


def _reopen(inv, environment=None):
    old = copy.deepcopy(inv)
    old.id, old._version = "savedbefore1", 0
    if environment is not None:
        old.environment = environment
    assert db.save_investigation(old)
    orch._STORE.clear()
    return orch.get_investigation(old.id)


OLD = {"wind_speed_ms": 7.0, "wind_dir_deg": 90.0, "current_speed_ms": 0.0, "current_dir_deg": 0.0, "wave_height_m": 0.0,
       "retrieved_at": "2026-08-28T06:00:00+00:00", "fallback_reason": None}


@pytest.mark.parametrize("saved,current,wave", [
    ({"source": "PARTIAL_REAL", "current_provider": "UNAVAILABLE", "coverage_status": "PARTIAL_WIND_ONLY"}, "Not available", "Not available"),
    ({"source": "REAL_OPEN_METEO", "current_provider": "OPEN_METEO_COPERNICUS_CMEMS"},
     "0.0 m/s toward 0.0° — Copernicus Marine, via Open-Meteo", "Not recorded"),
    ({"source": "REAL"}, "Not recorded", "Not recorded"),
    ({"source": "REAL", "current_speed_ms": 0.3, "wave_height_m": 1.2}, "0.3 m/s toward 0.0° — source not recorded", "1.2 m — source not recorded"),
])
def test_cases_saved_with_placeholder_zeros_still_open(saved, current, wave):
    inv = _reopen(orch.run_investigation(mode="demo"), {**OLD, **saved})
    weather = _section(generate_markdown_report(inv), 6)
    assert f"- Current: {current}\n- Wave height: {wave}\n" in weather
    assert generate_markdown_report(_reopen(inv)).count("Not recorded") == generate_markdown_report(inv).count("Not recorded")
