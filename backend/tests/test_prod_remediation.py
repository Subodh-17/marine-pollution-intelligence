"""Regression tests for production remediation fixes (bypass, avoidance, uploads, AIS scoping, rate limiting, drift, open_meteo)."""
from __future__ import annotations

import asyncio
import hashlib
import io
import math
import os
from datetime import datetime, timezone

import numpy as np
import pytest
from fastapi import HTTPException, UploadFile
from fastapi.testclient import TestClient

from app import main as app_main
from app.config import get_settings
from app.drift import model as drift_model
from app.environment.adapters import EnvironmentConditions
from app.environment.open_meteo import OpenMeteoOceanAdapter, cmems_grid_node
from app.routing import avoidance_engine, bypass
from app.routing.land import Coast, distances_nm
from app.routing.maritime_graph import MaritimeGraph
from app.routing.models import GeoPoint, SpillAvoidanceZone


def test_bypass_distance_uses_midpoint_latitude():
    # Segment running N-S from lat 0 to lat 60 along lon 0; point at (30, 1) is ~52 nm east,
    # NOT 60 nm (which start-latitude cos(0)=1 would erroneously compute).
    d = distances_nm(np.array([[30.0, 1.0]]), np.array([[0.0, 0.0]]), np.array([[60.0, 0.0]]))
    expected = 60.0 * math.cos(math.radians(30.0))
    assert float(d[0]) == pytest.approx(expected, abs=0.5)


def test_bypass_coastal_port_does_not_bleed_clearance_to_distant_coast(monkeypatch):
    # Port A is 3 nm from a southern land vertex (0, -0.05). Port B is far north (5, 0) in open sea.
    # A distant unrelated land vertex at (2.5, 0.08) is only ~5 nm off the direct A->B lane.
    # Old code set room = min(20, 3, 50) = 3 nm for the entire A->B segment, letting it graze (2.5, 0.08).
    land_vertices = np.array([[0.0, -0.05], [2.5, 0.08]], dtype=float)
    monkeypatch.setattr(bypass, "_LAND", (land_vertices, land_vertices))
    monkeypatch.setattr(bypass, "COAST", Coast([[tuple(v)] for v in land_vertices.tolist()]))
    monkeypatch.setattr(bypass, "land_crossed", lambda _a, _b: False)

    g = MaritimeGraph()
    g.add_node("A", 0.0, 0.0, label="Coastal Port")
    g.add_node("B", 5.0, 0.0, label="Open Sea")
    g.add_edge("A", "B", weight=300.0)
    # Place a small slick right on the direct segment at (2.5, 0.0), forcing add_ways_around to search a bypass.
    slick = [[2.45, -0.05], [2.55, -0.05], [2.55, 0.05], [2.45, 0.05]]
    zone = [[2.4, -0.1], [2.6, -0.1], [2.6, 0.1], [2.4, 0.1]]
    bypass.add_ways_around(g, [slick], [zone], [("A", "B")], buffer_nm=1.0)

    # Every edge added around the slick must keep >= 19.9 nm away from the distant land vertex (2.5, 0.08).
    # In particular, no shortcut edge passing east of the slick at lon ~0.12 (only ~2.4 nm from 0.08) may exist.
    for u, v in g.edges():
        if u.startswith("__around_") or v.startswith("__around_"):
            ua, ub = g.nodes[u], g.nodes[v]
            dist = float(
                distances_nm(
                    np.array([[2.5, 0.08]]),
                    np.array([[ua["lat"], ua["lon"]]]),
                    np.array([[ub["lat"], ub["lon"]]]),
                )[0]
            )
            assert dist >= bypass.OFF_LAND_NM - 0.2, f"edge {u}->{v} bled clearance to {dist:.2f} nm"


def test_avoidance_engine_returns_baseline_when_origin_inside_slick():
    origin = GeoPoint(lat=18.94, lon=72.84)
    dest = GeoPoint(lat=15.415, lon=73.79)
    surrounding_origin = [
        [18.5, 72.4],
        [19.4, 72.4],
        [19.4, 73.3],
        [18.5, 73.3],
    ]
    zone = SpillAvoidanceZone(id="origin_slick", name="Around Origin", polygon_latlon=surrounding_origin)
    res = avoidance_engine.plan_maritime_route(origin, dest, spill_buffer_nm=2.0, spill_zones=[zone])
    assert res.recommended_route_type == "baseline"
    assert res.spill_avoiding_route is not None
    assert res.spill_avoiding_route.intersects_spill is True
    assert res.comparison is not None
    assert res.comparison.safety_buffer_maintained_nm == 0.0


def test_save_upload_single_handle_and_limit():
    payload = b"mmsi,lat,lon\n" + (b"123456789,18.9,72.8\n" * 60000)  # > 1 MB (multiple chunks)
    upload = UploadFile(filename="ais.csv", file=io.BytesIO(payload))
    path, digest = asyncio.run(app_main._save_upload_with_size_limit_async(upload, ".csv", max_bytes=len(payload) + 100))
    try:
        assert os.path.exists(path)
        assert digest == hashlib.sha256(payload).hexdigest()
        with open(path, "rb") as fh:
            assert fh.read() == payload
    finally:
        os.unlink(path)

    oversized = UploadFile(filename="big.csv", file=io.BytesIO(b"x" * 2048))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(app_main._save_upload_with_size_limit_async(oversized, ".csv", max_bytes=1024))
    assert exc.value.status_code == 413


def test_upload_ais_does_not_overwrite_global_when_auth_enabled(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", "test-secret-key-for-remediation-tests")
    get_settings.cache_clear()
    app_main._LAST_UPLOADED_AIS.clear()
    app_main._USER_UPLOADED_AIS.clear()
    sentinel = {"path": "/tmp/global_sentinel.csv", "filename": "global.csv", "sha256": "abc"}
    app_main._LAST_UPLOADED_AIS.update(sentinel)
    try:
        from app import auth as auth_module

        tok = auth_module.create_access_token("alice", role="user")["access_token"]
        client = TestClient(app_main.app)
        resp = client.post(
            "/api/ais/upload",
            headers={"Authorization": f"Bearer {tok}"},
            files={"file": ("alice.csv", b"mmsi,lat,lon,timestamp\n123456789,18.9,72.8,2026-08-28T00:00:00Z\n", "text/csv")},
        )
        assert resp.status_code == 200
        assert app_main._LAST_UPLOADED_AIS == sentinel
        assert app_main._get_user_ais_path("alice") is not None
        assert app_main._get_user_ais_path("bob") is None
    finally:
        alice_entry = app_main._USER_UPLOADED_AIS.pop("alice", None)
        if alice_entry and os.path.exists(alice_entry["path"]):
            os.unlink(alice_entry["path"])
        app_main._LAST_UPLOADED_AIS.clear()
        get_settings.cache_clear()


def test_auth_register_rejects_non_string_credentials(monkeypatch):
    monkeypatch.setenv("AUTH_ALLOW_REGISTRATION", "true")
    get_settings.cache_clear()
    app_main.reset_public_rate_limiters()
    client = TestClient(app_main.app)
    for bad in ({"username": 123, "password": "validpassword"}, {"username": "alice", "password": ["list"]}):
        resp = client.post("/api/auth/register", json=bad)
        assert resp.status_code == 422, bad
    get_settings.cache_clear()


def test_bounded_sliding_window_limiter_enforces_limit_and_bounds():
    limiter = app_main._BoundedSlidingWindowLimiter(max_requests=2, window_seconds=60.0, max_keys=2)
    limiter.check("1.1.1.1", "test")
    limiter.check("1.1.1.1", "test")
    with pytest.raises(HTTPException) as exc:
        limiter.check("1.1.1.1", "test")
    assert exc.value.status_code == 429
    assert int(exc.value.headers["Retry-After"]) >= 1

    limiter.check("2.2.2.2", "test")
    limiter.check("3.3.3.3", "test")
    assert len(limiter._hits) <= 2


def test_route_plan_endpoint_rate_limited_and_ignores_spoofed_xff(monkeypatch):
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "false")
    get_settings.cache_clear()
    app_main.reset_public_rate_limiters()
    monkeypatch.setattr(app_main, "_ROUTE_PLAN_RATE_LIMITER", app_main._BoundedSlidingWindowLimiter(max_requests=1, window_seconds=60.0))
    client = TestClient(app_main.app)
    body = {"origin": {"lat": 18.94, "lon": 72.84}, "destination": {"lat": 15.415, "lon": 73.79}, "avoid_spills": False}
    assert client.post("/api/routes/plan", json=body, headers={"X-Forwarded-For": "10.0.0.1"}).status_code == 200
    assert client.post("/api/routes/plan", json=body, headers={"X-Forwarded-For": "10.0.0.2"}).status_code == 429
    get_settings.cache_clear()


def test_drift_reports_degraded_forward_environment_source(monkeypatch):
    def fake_step(lat, lon, t, dt, direction, **_kw):
        src = "REAL_OPEN_METEO" if direction < 0 else "PARTIAL_REAL"
        if _kw.get("coverage_out") is not None:
            _kw["coverage_out"].append("FULL_METOCEAN" if direction < 0 else "PARTIAL_WIND_ONLY")
        if _kw.get("wind_out") is not None:
            _kw["wind_out"].append((1.0, 0.0))
        return lat + 0.01 * direction, lon, src

    monkeypatch.setattr(drift_model, "_step_position", fake_step)
    env = EnvironmentConditions(
        wind_speed_ms=5.0,
        wind_dir_deg=270.0,
        current_speed_ms=0.3,
        current_dir_deg=90.0,
        wave_height_m=1.0,
        source="REAL_OPEN_METEO",
        coverage_status="FULL_METOCEAN",
    )
    monkeypatch.setattr(drift_model, "resolve_environment_conditions", lambda *_a, **_kw: env)
    res = drift_model.run_drift(
        observed_lat=18.9,
        observed_lon=72.0,
        observed_time=datetime(2026, 8, 28, 6, 0, tzinfo=timezone.utc),
        backward_hours=(1,),
        forward_hours=(1,),
        allow_synthetic=False,
    )
    assert res.environment_source == "PARTIAL_REAL"
    assert res.drift_status == "DEGRADED_PARTIAL_WIND"


def test_open_meteo_wraps_dateline_and_matches_marine_timestamps():
    assert cmems_grid_node(0.0, 179.99) == (0.0, -180.0)
    assert cmems_grid_node(0.0, 180.0) == (0.0, -180.0)

    adapter = OpenMeteoOceanAdapter()
    weather = {
        "hourly_units": {"wind_speed_10m": "m/s"},
        "hourly": {
            "time": ["2026-08-28T00:00", "2026-08-28T01:00"],
            "wind_speed_10m": [5.0, 6.0],
            "wind_direction_10m": [270.0, 270.0],
        },
    }
    marine = {
        "hourly_units": {"ocean_current_velocity": "m/s"},
        "hourly": {
            # Shifted: 00:00 is missing from marine, only 01:00 exists at index 0.
            "time": ["2026-08-28T01:00"],
            "ocean_current_velocity": [0.75],
            "ocean_current_direction": [120.0],
            "wave_height": [1.5],
        },
    }
    parsed = adapter._parse_day_response(18.0, 72.0, "2026-08-28", weather, marine, None)
    assert parsed[0].current_speed_ms is None
    assert parsed[0].coverage_status == "PARTIAL_WIND_ONLY"
    assert parsed[1].current_speed_ms == pytest.approx(0.75)
    assert parsed[1].current_dir_deg == pytest.approx(120.0)
    assert parsed[1].wave_height_m == pytest.approx(1.5)
    assert parsed[1].coverage_status == "FULL_METOCEAN"


def test_bypass_distance_wraps_dateline():
    # Segment crossing ±180° from (0, 179.9) to (0, -179.9); points 0.05° north on either side are ~3 nm away.
    a = np.array([[0.0, 179.9]])
    b = np.array([[0.0, -179.9]])
    pts = np.array([[0.05, 179.95], [0.05, -179.95]])
    dists = distances_nm(pts, a, b)
    assert float(dists[0]) == pytest.approx(3.0, abs=0.05)
    assert float(dists[1]) == pytest.approx(3.0, abs=0.05)

    # Land vertex across ±180° from a short segment on the east side must also wrap (~6 nm, not ~21,594 nm).
    d_across = distances_nm(np.array([[0.0, -179.95]]), np.array([[0.0, 179.9]]), np.array([[0.0, 179.95]]))
    assert float(d_across[0]) == pytest.approx(6.0, abs=0.05)


def test_save_upload_cleans_up_temp_file_on_cancelled_error(monkeypatch):
    from app import upload_helpers

    created = []
    real_ntf = upload_helpers.tempfile.NamedTemporaryFile

    def spy_ntf(*args, **kwargs):
        fh = real_ntf(*args, **kwargs)
        created.append(fh)
        return fh

    monkeypatch.setattr(upload_helpers.tempfile, "NamedTemporaryFile", spy_ntf)

    class _CancellingUpload:
        def __init__(self):
            self.calls = 0

        async def read(self, _size: int) -> bytes:
            self.calls += 1
            if self.calls == 1:
                return b"mmsi,lat,lon\n"
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(app_main._save_upload_with_size_limit_async(_CancellingUpload(), ".csv", max_bytes=1024))

    assert len(created) == 1
    assert created[0].closed is True
    assert not os.path.exists(created[0].name)


def test_signed_in_users_do_not_share_one_request_limit(monkeypatch):
    # Behind the host's proxy every visitor arrives from the same address.
    request = type("R", (), {"client": type("C", (), {"host": "10.0.0.1"})(), "headers": {}})()
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "false")
    keys = {}
    for auth in ("true", "false"):
        monkeypatch.setenv("AUTH_ENABLED", auth)
        get_settings.cache_clear()
        keys[auth] = [app_main._limit_key(request, user) for user in ("asha", "ravi")]
    get_settings.cache_clear()
    assert keys == {"true": ["user:asha", "user:ravi"], "false": ["10.0.0.1", "10.0.0.1"]}


@pytest.mark.parametrize("start, end, slick", [
    ((16.94, 54.0), (25.01, 55.06), (17.1, 55.0)),  # Salalah: its own coast stays beside the ship after 20 NM
    ((23.01, 70.22), (16.94, 54.0), (17.31, 56.57)),  # Kandla to Salalah
])
def test_a_port_on_a_long_coast_still_gets_a_short_detour(start, end, slick):
    lat, lon = slick
    zone = SpillAvoidanceZone(id="1", name="1", polygon_latlon=[
        [lat - 0.15, lon - 0.02], [lat + 0.15, lon - 0.02], [lat + 0.15, lon + 0.02], [lat - 0.15, lon + 0.02]])
    plan = avoidance_engine.plan_maritime_route(
        GeoPoint(lat=start[0], lon=start[1]), GeoPoint(lat=end[0], lon=end[1]), spill_buffer_nm=5.0, spill_zones=[zone])
    assert plan.recommended_route_type == "spill_avoiding"
    assert plan.spill_avoiding_route.distance_nm < plan.baseline_route.distance_nm + 30
