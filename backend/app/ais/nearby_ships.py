"""Real ships that were in the area of a slick, from Global Fishing Watch.

The provider gives each ship's identity and the hours it was inside the area, not its positions. So this list can never
rank ships or say which one caused a slick, and it is kept out of the candidate ships, the case and the report.
"""
from __future__ import annotations

import math
import threading
from datetime import datetime, timedelta
from functools import lru_cache

from app.config import get_settings
from app.logging_config import get_logger
from app.routing.spill_provider import HAZARD_CONFIRMED_OIL, classify_navigation_hazard

_log = get_logger("ais.nearby_ships")

REPORT_URL = "https://gateway.api.globalfishingwatch.org/v3/4wings/report"
HALF_SIDE_KM = 25.0
HOURS_BEFORE = 24
PUBLISHED_AFTER = timedelta(days=5)  # the provider says about 4 days; a day more so that the last hours are complete
_one_report_at_a_time = threading.Lock()  # the provider refuses a second one for the same token


class NearbyShipsUnavailable(Exception):
    """The list could not be fetched. The message is safe to show."""


def reason_not_listed(case: dict, now: datetime) -> str | None:
    """Why real ships must not be shown next to this case, or None. Times are UTC without an offset."""
    if classify_navigation_hazard(case)[0] != HAZARD_CONFIRMED_OIL:
        return "Real ships are listed only for an uploaded image with a known place in which the trained model found oil."
    taken = case["satellite"].get("observed_time")
    if not taken:
        return "Ships cannot be listed, because the time of the image is unknown."
    ready = datetime.fromisoformat(taken) + PUBLISHED_AFTER
    if now < ready:
        return f"Ship data is published about four days late. Try again after {ready:%Y-%m-%d %H:%M} UTC."
    return None


def list_nearby_ships(case: dict) -> dict:
    sat = case["satellite"]
    taken = datetime.fromisoformat(sat["observed_time"])
    ships = _fetch(sat["geometry"]["centroid_lat"], sat["geometry"]["centroid_lon"], taken, get_settings().gfw_api_token)
    return {
        "ships": list(ships),
        "area_side_km": 2 * HALF_SIDE_KM,
        "window_start": (taken - timedelta(hours=HOURS_BEFORE)).isoformat(),
        "window_end": taken.isoformat(),
        "source": "Global Fishing Watch",
    }


def _http_post(url: str, **kwargs):
    """Isolated so tests can replace just this call."""
    import httpx
    return httpx.post(url, **kwargs)


@lru_cache(maxsize=32)  # past data does not change, and the provider asks not to repeat requests; failures are not kept
def _fetch(lat: float, lon: float, taken: datetime, token: str) -> tuple[dict, ...]:
    start = taken - timedelta(hours=HOURS_BEFORE)
    params = {
        "datasets[0]": "public-global-presence:latest",
        "date-range": f"{start:%Y-%m-%d},{taken + timedelta(days=1):%Y-%m-%d}",
        "temporal-resolution": "HOURLY",
        "spatial-resolution": "HIGH",
        "spatial-aggregation": "true",
        "group-by": "VESSEL_ID",
        "format": "JSON",
    }
    if not _one_report_at_a_time.acquire(timeout=5):
        raise NearbyShipsUnavailable("Another ship list is being prepared. Please try again in a minute.")
    try:
        answer = _http_post(
            REPORT_URL, params=params, json={"geojson": _area(lat, lon)}, timeout=80,
            headers={"Authorization": f"Bearer {token}", "User-Agent": "MarinePollutionIntelligence/0.1.0"},
        )
        status = answer.status_code
        if status == 200:
            return _ships(answer.json(), start, taken)
        problem = f"HTTP {status}"
    except Exception as exc:  # the message can hold the request, so only its type is logged
        problem = type(exc).__name__
        status = None
    finally:
        _one_report_at_a_time.release()
    _log.warning("nearby_ships_failed", extra={"problem": problem})
    if status == 429:
        raise NearbyShipsUnavailable("The ship data provider is busy. Please try again in a few minutes.")
    raise NearbyShipsUnavailable("The ship data provider did not give a usable answer, so no ships are listed.")


def _area(lat: float, lon: float) -> dict:
    # shortcut: cut off at the date line and the poles, so the area is smaller there; send two boxes if a case needs it.
    dlat = HALF_SIDE_KM / 111.2
    dlon = dlat / max(math.cos(math.radians(lat)), 0.05)
    south, north = max(lat - dlat, -90.0), min(lat + dlat, 90.0)
    west, east = max(lon - dlon, -180.0), min(lon + dlon, 180.0)
    return {"type": "Polygon", "coordinates": [[[west, south], [east, south], [east, north], [west, north], [west, south]]]}


def _ships(data: dict, start: datetime, end: datetime) -> tuple[dict, ...]:
    """One line per ship, by name: any other order would look like a ranking."""
    rows = [row for entry in data["entries"] or [] for found in entry.values() for row in found or []]
    first_hour = start.replace(minute=0, second=0, microsecond=0)
    ships: dict[str, dict] = {}
    for row in rows:
        hour = datetime.strptime(row["date"], "%Y-%m-%d %H:%M")
        if not first_hour <= hour <= end:
            continue
        ship = ships.setdefault(row["vesselId"], {
            "name": row.get("shipName") or None, "mmsi": row.get("mmsi") or None,
            "flag": row.get("flag") or None, "type": row.get("geartype") or row.get("vesselType") or None, "hours": set(),
        })
        ship["hours"].add(hour)
    listed = [{**s, "first_hour": min(s["hours"]).isoformat(), "last_hour": max(s["hours"]).isoformat(), "hours": len(s["hours"])}
              for s in ships.values()]
    return tuple(sorted(listed, key=lambda s: (s["name"] is None, s["name"] or "", s["mmsi"] or "")))
