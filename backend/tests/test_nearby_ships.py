"""Real ships may be listed only next to confirmed oil in an uploaded image whose place and time are known. The list never
ranks or stores a ship, and a failure is never shown as "no ships"."""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app.ais.nearby_ships as nearby
from app.config import get_settings
from app.main import app
from tests.test_ships_from_file import _upload, image, weather  # fixtures: located oil scene of 2019-01-01 05:12

TOKEN = "test-token-not-real"
client = TestClient(app)


def row(ship, hour, name="ALFA", **extra):
    return {"vesselId": ship, "date": hour, "shipName": name, "mmsi": "419000111", "flag": "IND", "geartype": "TANKER",
            "vesselType": "OTHER_NON_FISHING", "imo": "", **extra}


@pytest.fixture
def provider(monkeypatch):
    """Answers as Global Fishing Watch does. Set .rows, .status or .body; .calls holds the requests."""
    monkeypatch.setenv("GFW_API_TOKEN", TOKEN)
    get_settings.cache_clear()
    nearby._fetch.cache_clear()
    fake = SimpleNamespace(rows=[], status=200, body=None, calls=[])

    def post(url, **kwargs):
        fake.calls.append(kwargs)
        body = fake.body if fake.body is not None else {"entries": [{"public-global-presence:v5.0": fake.rows}]}
        if isinstance(body, Exception):
            raise body
        return SimpleNamespace(status_code=fake.status, json=lambda: body)
    monkeypatch.setattr(nearby, "_http_post", post)
    yield fake
    nearby._fetch.cache_clear()


def ships_of(case, status=200):
    r = client.get(f"/api/spill/{case['id']}/nearby-ships")
    assert r.status_code == status, r.text[:300]
    assert TOKEN not in r.text
    return r.json()


def test_ships_are_listed_by_name_with_their_hours_and_nothing_is_saved(image, provider):
    case = _upload(image).json()
    provider.rows = [
        row("b", "2019-01-01 05:00", "BRAVO"), row("b", "2018-12-31 07:00", "BRAVO"), row("b", "2018-12-31 07:00", "BRAVO"),
        row("a", "2018-12-31 05:00"), row("n", "2019-01-01 01:00", None, geartype=""),
        row("late", "2019-01-01 06:00", "AFTER THE IMAGE"), row("early", "2018-12-31 04:00", "TOO EARLY"),
    ]
    body = ships_of(case)
    assert [(s["name"], s["hours"]) for s in body["ships"]] == [("ALFA", 1), ("BRAVO", 2), (None, 1)]
    assert body["ships"][1] == {"name": "BRAVO", "mmsi": "419000111", "flag": "IND", "type": "TANKER", "hours": 2,
                                "first_hour": "2018-12-31T07:00:00", "last_hour": "2019-01-01T05:00:00"}
    assert body["ships"][2]["type"] == "OTHER_NON_FISHING"
    assert (body["window_start"], body["window_end"]) == ("2018-12-31T05:12:00", "2019-01-01T05:12:00")
    assert not any("score" in key or "rank" in key for key in body["ships"][0])
    after = client.get(f"/api/spill/{case['id']}").json()
    assert after["candidates"] == [] and "BRAVO" not in str(after)


def test_the_request_covers_the_place_and_both_days_and_is_not_repeated(image, provider):
    case = _upload(image).json()
    assert ships_of(case)["ships"] == ships_of(case)["ships"] == []
    [call] = provider.calls
    assert call["params"]["date-range"] == "2018-12-31,2019-01-02"
    assert call["headers"]["Authorization"] == f"Bearer {TOKEN}" and TOKEN not in str(call["params"])
    ring = call["json"]["geojson"]["coordinates"][0]
    centre = case["satellite"]["geometry"]
    assert ring[0] == ring[-1] and len(ring) == 5
    west, south, east, north = *ring[0], *ring[2]
    assert (west + east) / 2 == pytest.approx(centre["centroid_lon"]) and (south + north) / 2 == pytest.approx(centre["centroid_lat"])
    assert (north - south) * 111.2 == pytest.approx(50)


@pytest.mark.parametrize("change", ["demo", "no place", "no oil", "unsure", "classical", "no time"])
def test_no_real_ship_is_requested_unless_oil_place_and_time_are_known(image, provider, change):
    case = client.post("/api/spill/detect").json() if change == "demo" else _upload(
        image, **({"observed_time": None} if change == "no time" else {"detector": "classical"} if change == "classical" else {})).json()
    if change in ("no place", "no oil", "unsure"):
        from app.investigation.orchestrator import get_investigation
        sat = get_investigation(case["id"]).satellite
        if change == "no place":
            sat["geolocation_is_assumed"] = True
        elif change == "no oil":
            sat["scene_classification"]["oil_status"] = "NO_OIL"
        else:
            sat["attribution_gating"]["status"] = "REVIEW_REQUIRED_UNCERTAIN"
    assert ("time" if change == "no time" else "only for an uploaded image") in ships_of(case, 409)["detail"]
    assert provider.calls == []


def test_a_new_image_waits_until_the_data_is_published(image):
    case = _upload(image).json()
    assert "Try again after 2019-01-06 05:12 UTC" in nearby.reason_not_listed(case, datetime(2019, 1, 6, 5, 11))
    assert nearby.reason_not_listed(case, datetime(2019, 1, 6, 5, 12)) is None


@pytest.mark.parametrize("status,body,said", [
    (429, {}, "busy"), (401, {"error": "invalid token"}, "no ships are listed"), (524, {}, "no ships are listed"),
    (200, {"unexpected": True}, "no ships are listed"), (200, {"entries": [{"x": [{"date": "2019"}]}]}, "no ships are listed"),
    (200, TimeoutError(f"with {TOKEN}"), "no ships are listed"),
])
def test_a_failure_is_said_and_can_be_retried(image, provider, caplog, status, body, said):
    case = _upload(image).json()
    provider.status, provider.body = status, body
    assert said in ships_of(case, 503)["detail"]
    assert TOKEN not in caplog.text
    provider.status, provider.body, provider.rows = 200, None, [row("a", "2019-01-01 05:00")]
    assert len(ships_of(case)["ships"]) == 1


def test_without_a_token_the_list_is_not_offered(image, monkeypatch):
    monkeypatch.delenv("GFW_API_TOKEN", raising=False)
    get_settings.cache_clear()
    case = _upload(image).json()
    assert "not set up" in ships_of(case, 503)["detail"]
    assert client.get("/api/config").json()["nearby_ships_enabled"] is False


def test_the_setting_is_offered_without_showing_the_token(provider):
    r = client.get("/api/config")
    assert r.json()["nearby_ships_enabled"] is True and TOKEN not in r.text


def test_the_area_stays_on_the_map():
    for lat, lon in ((0, 179.99), (0, -179.99), (89.99, 0), (-89.99, 0)):
        for x, y in nearby._area(lat, lon)["coordinates"][0]:
            assert -180 <= x <= 180 and -90 <= y <= 90
