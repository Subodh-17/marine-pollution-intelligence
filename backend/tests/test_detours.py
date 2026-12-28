"""A detour leaves the usual lane, passes the slick outside the buffer and well off the coast, and joins the lane again."""
import math
import time

import pytest

from app.routing.avoidance_engine import plan_maritime_route
from app.routing.geometry import distance_point_to_segment_nm
from app.routing.land import LAND, land_crossed
from app.routing.models import GeoPoint, SpillAvoidanceZone

MUMBAI, GOA = GeoPoint(lat=18.94, lon=72.84), GeoPoint(lat=15.415, lon=73.79)


def _band(lat, lon, angle, half_length, half_width=0.001):
    """A thin slick, sizes in degrees."""
    a = math.radians(angle)
    along, across = (half_length * math.sin(a), half_length * math.cos(a)), (half_width * math.cos(a), -half_width * math.sin(a))
    return [[lat + i * along[0] + j * across[0], lon + i * along[1] + j * across[1]] for i, j in ((-1, 1), (1, 1), (1, -1), (-1, -1))]


def _plan(*slicks, buffer=2.5, start=MUMBAI, end=GOA):
    zones = [SpillAvoidanceZone(id=str(i), name=str(i), polygon_latlon=s) for i, s in enumerate(slicks)]
    return plan_maritime_route(start, end, spill_buffer_nm=buffer, spill_zones=zones)


def _legs(route):
    return list(zip(route.coordinates, route.coordinates[1:]))


def _off_land_nm(leg):
    corners = [p for outline in LAND.values() for p in outline]
    return 0.0 if land_crossed(*leg) else min(distance_point_to_segment_nm(*p, *leg[0], *leg[1]) for p in corners)


@pytest.mark.parametrize("lat, lon", [(17.0, 72.73), (17.5, 72.4), (16.2, 73.26)])  # on the lane, on its turning point and near the coast
@pytest.mark.parametrize("angle", [0, 45, 90, 135])
@pytest.mark.parametrize("buffer", [2.5, 5.0])
def test_a_long_thin_slick_is_passed_around_its_end(lat, lon, angle, buffer):
    plan = _plan(_band(lat, lon, angle, 0.3), buffer=buffer)
    detour = plan.spill_avoiding_route
    assert detour.closest_spill_distance_nm >= buffer
    assert detour.distance_nm < plan.baseline_route.distance_nm + 45  # the slick is 36 NM long


@pytest.mark.parametrize("lat", [17.0, 12.0])  # in the way, and far from the route
def test_the_plan_returns_the_safety_ring_it_used(lat):
    slick = _band(lat, 72.73, 45, 0.3)
    zone = _plan(slick, buffer=5.0).spill_zones[0]
    ring = zone.buffer_latlon
    assert zone.polygon_latlon == slick
    nearest = [min(distance_point_to_segment_nm(*p, *a, *b) for a, b in zip(slick, slick[1:] + slick[:1])) for p in ring]
    assert 5.0 <= min(nearest) and max(nearest) < 5.3


def test_the_coast_side_is_not_used_when_there_is_no_room():
    slick = _band(17.0, 72.95, 0, 0.55)  # its east end lies on the coast
    detour = _plan(slick).spill_avoiding_route
    assert min(lon for lat, lon in detour.coordinates if 16.5 < lat < 17.5) < 72.4
    assert min(_off_land_nm(leg) for leg in _legs(detour) if max(leg[0][0], leg[1][0]) < 18.5 and min(leg[0][0], leg[1][0]) > 15.9) >= 20


def test_a_ship_between_two_slicks_passes_both():
    slicks = [_band(17.2, 72.3, 0, 0.3), _band(16.8, 72.75, 0, 0.3)]
    plan = _plan(*slicks)
    assert plan.spill_avoiding_route.closest_spill_distance_nm >= 2.5
    assert plan.spill_avoiding_route.distance_nm < plan.baseline_route.distance_nm + 60


def test_a_detour_is_no_shortcut_across_the_ocean():
    salalah, mangalore = GeoPoint(lat=16.94, lon=54.0), GeoPoint(lat=12.925, lon=74.81)
    plan = _plan(_band(19.5, 66.16, 60, 0.2), buffer=10, start=salalah, end=mangalore)
    assert 0 <= plan.spill_avoiding_route.distance_nm - plan.baseline_route.distance_nm < 30


def test_the_usual_lanes_are_kept_when_nothing_is_in_the_way():
    far = _plan(_band(12.0, 66.0, 0, 0.2))
    assert far.recommended_route_type == "baseline_safe" and far.spill_avoiding_route is None


def test_a_blocked_strait_gives_no_route_instead_of_one_over_land():
    from app.routing.avoidance_engine import NoSeaRoute

    with pytest.raises(NoSeaRoute, match="outside the slick's safety buffer"):
        _plan(_band(3.4, 100.2, 45, 1.6), start=GeoPoint(lat=5.8, lon=97.5), end=GeoPoint(lat=1.26, lon=103.82))


def test_many_patches_do_not_take_long():
    slicks = [_band(16.4 + 0.011 * i, 72.2 + 0.09 * (i % 7), 30 * i, 0.02) for i in range(120)]
    began = time.perf_counter()
    plan = _plan(*slicks)
    assert time.perf_counter() - began < 10
    assert plan.spill_avoiding_route.closest_spill_distance_nm >= 2.5
    assert plan.spill_avoiding_route.distance_nm < plan.baseline_route.distance_nm + 60


def test_leave_lane_handles_zero_length_segment():
    from app.routing.bypass import _edges, _leave_lane

    poly = [(18.4, 72.4), (18.6, 72.4), (18.6, 72.6), (18.4, 72.6)]
    assert _leave_lane((18.5, 72.5), (18.5, 72.5), _edges([poly])) == (18.5, 72.5)
