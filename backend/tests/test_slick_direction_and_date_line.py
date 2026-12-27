"""A slick measures the same whichever way it points, and weather is found on both sides of 180 degrees."""
import math
from datetime import datetime
from unittest.mock import patch

import numpy as np
import pytest

from app.environment import adapters
from app.satellite.characterization import characterize_slick
from app.satellite.synthetic import SceneGeoTransform


def _measure(lat, bearing_deg, length_km=6.0, width_km=1.5):
    """An ellipse of known size pointing to a known compass bearing, on pixels equal in degrees."""
    n, deg = 400, 0.0004
    gt = SceneGeoTransform(lat, 71.0, -deg, deg)
    h, w = gt.pixel_size_m()
    rows, cols = np.mgrid[:n, :n]
    north, east, t = -(rows - n / 2) * h / 1000, (cols - n / 2) * w / 1000, math.radians(bearing_deg)
    along, across = east * math.sin(t) + north * math.cos(t), east * math.cos(t) - north * math.sin(t)
    return characterize_slick((along / (length_km / 2)) ** 2 + (across / (width_km / 2)) ** 2 <= 1, 0.9, gt)


def test_a_slick_low_in_a_tall_scene_is_measured_at_its_own_latitude():
    gt = SceneGeoTransform(72.5, 0.0, -0.005, 0.005)          # 72.5 N down to 70 N
    mask = np.zeros((500, 500), bool)
    mask[440:460, 100:200] = True
    lat = 72.5 - 450 * 0.005
    assert characterize_slick(mask, 0.9, gt).area_km2 == pytest.approx(2000 * (0.005 * 111.32) ** 2 * math.cos(math.radians(lat)), rel=0.005)


@pytest.mark.parametrize("lat", [0.0, 19.0, -60.0, 60.0])
@pytest.mark.parametrize("bearing", [0, 30, 90, 150])
def test_length_width_and_direction_do_not_depend_on_where_the_slick_points(lat, bearing):
    slick = _measure(lat, bearing)
    assert slick.length_km == pytest.approx(6.0, rel=0.02)
    assert slick.width_km == pytest.approx(1.5, rel=0.02)
    outline_km = math.pi * (3 * 3.75 - math.sqrt((3 * 3 + 0.75) * (3 + 3 * 0.75)))  # Ramanujan, half-axes 3 and 0.75 km
    assert slick.perimeter_km == pytest.approx(outline_km, rel=0.05)
    assert slick.aspect_ratio == pytest.approx(4.0, rel=0.03)
    assert abs((slick.orientation_deg - bearing + 90) % 180 - 90) < 1.0


@pytest.mark.parametrize("lon, looked_up", [(180.24, -179.76), (-180.5, 179.5), (179.5, 179.5), (71.2, 71.2), (-180.0, -180.0)])
def test_weather_is_looked_up_at_the_same_place_past_180(lon, looked_up):
    asked = []

    def fetch(self, lat, lon, timestamp):
        asked.append(lon)
        return "conditions"

    with patch.object(adapters.RealWeatherOceanAdapter, "fetch", fetch), patch.object(adapters.SyntheticEnvironmentAdapter, "fetch", fetch), \
            patch.object(adapters, "get_settings") as settings:
        settings.return_value.env_provider = "custom_live"
        assert adapters.resolve_environment_conditions(10.0, lon, datetime(2026, 1, 1)) == "conditions"
    assert asked == [pytest.approx(looked_up)]
