"""A detour leaves the usual lane, passes the slick outside the buffer and well off the coast, and joins the lane again."""
import math
import time

import numpy as np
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


# --- How close to a shore a leg may pass. One stretch of coast is the ship's own only where the ship already lies beside it. ---

def _coast(*rings):
    from app.routing.land import Coast

    return Coast(rings)


WEST_COAST = [(-3.0, -2.0), (-3.0, 0.0), (0.0, 0.0), (3.0, 0.0), (3.0, -2.0)]  # its shore runs north to south along longitude 0
ISLAND = [(0.4, 0.2), (0.4, 0.25), (0.45, 0.25), (0.45, 0.2)]


def test_leaving_and_reaching_a_port_may_follow_the_ports_own_coast():
    coast, port, along, sea = _coast(WEST_COAST), (0.0, 0.05), (0.6, 0.05), (0.0, 1.0)
    for a, b in ((port, along), (along, port), (port, sea), (sea, port)):  # departure and approach
        assert coast.leg_is_clear(a, b, at_least=20.0)


def test_an_opposite_coast_near_a_port_is_not_its_own():
    cape = [(1.0, 0.7), (1.0, 0.35), (1.1, 0.35), (1.1, 0.7)]  # 18 NM across the water from the port's own coast
    coast, port, beyond = _coast(WEST_COAST, cape), (0.0, 0.05), (2.5, 0.05)
    assert coast.leg_is_clear(port, beyond, at_least=15.0)
    assert not coast.leg_is_clear(port, beyond, at_least=20.0)  # the old rule let this pass for 60 NM around the port


def test_an_island_near_a_port_is_not_the_ports_coast():
    coast, port = _coast(WEST_COAST, ISLAND), (0.0, 0.05)
    assert coast.leg_is_clear(port, (0.8, 0.02), at_least=5.0)
    assert not coast.leg_is_clear(port, (0.8, 0.3), at_least=5.0)  # passes the island within 5 NM


def test_two_ports_on_one_coast_and_a_far_headland_of_it():
    headland = [(-3.0, -2.0), (-3.0, 0.0), (1.9, 0.0), (2.0, 0.3), (2.1, 0.0), (3.0, 0.0), (3.0, -2.0)]
    coast = _coast(headland)
    assert coast.leg_is_clear((0.0, 0.05), (0.3, 0.05), at_least=20.0)  # neighbouring ports
    assert not coast.leg_is_clear((0.0, 0.05), (4.0, 0.6), at_least=20.0)  # same landmass, but 120 NM along the shore


def test_a_narrow_channel_is_open_to_a_ship_in_it_and_not_a_way_past():
    shore = [(lat, 0.0) for lat in (-0.3, 0.0, 0.3)]
    coast = _coast(shore + [(0.0, -1.0)], [(lat, 0.2) for lat, _ in shore] + [(0.0, 1.2)])  # 12 NM wide, 36 NM long
    assert coast.leg_is_clear((-0.2, 0.1), (0.2, 0.1), at_least=20.0)
    assert not coast.leg_is_clear((-1.0, 0.1), (1.0, 0.1), at_least=20.0)


@pytest.mark.parametrize("off, clear", [(0.32, False), (0.34, True)])  # 19 and 20.4 NM from an island beside the lane
def test_the_distance_kept_from_a_shore_that_is_not_ones_own(off, clear):
    coast = _coast([(0.0, 0.0), (0.0, -0.05), (0.05, -0.05), (0.05, 0.0)])
    assert coast.leg_is_clear((-1.0, off), (1.0, off), at_least=20.0) is clear


@pytest.mark.parametrize("port, inner_corner", [((25.01, 55.06), (26.15, 56.3)), ((1.26, 103.82), (1.5, 103.5))])  # Dubai and Singapore
def test_the_usual_lane_does_not_cut_the_tip_of_a_peninsula_beside_a_port(port, inner_corner):
    route = _plan(start=MUMBAI, end=GeoPoint(lat=port[0], lon=port[1])).baseline_route
    assert min(distance_point_to_segment_nm(*inner_corner, *a, *b) for a, b in _legs(route)) > 10


def test_an_area_to_avoid_right_beside_a_port():
    area = _band(18.94, 72.62, 0, 0.05)  # its edge is 10 NM west of Mumbai, across the way out
    plan = _plan(area, buffer=5.0)
    assert plan.spill_avoiding_route is None or plan.spill_avoiding_route.closest_spill_distance_nm >= 5.0
    assert not plan.slick_around_endpoint
    covered = _plan(area, buffer=12.0)
    assert covered.slick_around_endpoint and covered.recommended_route_type == "baseline"


@pytest.mark.parametrize("lat, lon", [(None, 72.8), (91.0, 72.8), (18.9, 181.0), (float("nan"), 72.8), (float("inf"), 72.8)])
def test_missing_or_impossible_coordinates_are_refused(lat, lon):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        GeoPoint(lat=lat, lon=lon)


# --- Outlines and legs the planner's own region never produces: date line, empty and broken outlines, larger distances ---

def _nearest_nm(corner, a, b, steps=20_000):
    """Independent check: great-circle distances from the corner to many points of the leg."""
    t = np.linspace(0, 1, steps)
    lat, lon = a[0] + t * (b[0] - a[0]), a[1] + t * (((b[1] - a[1]) + 180) % 360 - 180)
    p1, p2, dl = np.radians(corner[0]), np.radians(lat), np.radians(lon - corner[1])
    h = np.sin((p2 - p1) / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    return float((2 * 6371.0 / 1.852 * np.arcsin(np.sqrt(h))).min())


DATE_LINE_ISLAND = [(0.0, 179.9), (0.1, 179.9), (0.1, -179.9), (0.0, -179.9)]


def test_an_island_on_the_date_line_puts_no_land_anywhere_else():
    coast = _coast(DATE_LINE_ISLAND)
    assert coast.room_nm(np.array([0.05, 0.0]), 50.0).min() == 50.0  # it used to be 3 NM, on the other side of the globe
    assert coast.leg_is_clear((-1.0, 0.0), (1.0, 0.0), at_least=20.0)
    assert coast.room_nm(np.array([0.2, 180.0])).max() == pytest.approx(6.0, abs=0.1)  # but its own shore is found
    assert not coast.leg_is_clear((-1.0, 179.8), (1.0, 179.8), at_least=20.0)
    assert not coast.leg_is_clear((-1.0, -179.8), (1.0, -179.8), at_least=20.0)


@pytest.mark.parametrize("a, b, land", [
    ((0.5, 179.0), (0.5, -179.0), None),  # 120 NM of open Pacific; it used to cross Sumatra
    ((0.5, -179.0), (0.5, 179.0), None),
    ((0.5, 180.0), (0.5, -179.0), None),
    ((-5.0, -180.0), (5.0, 180.0), None),
    ((0.5, -100.0), (0.5, 101.0), "Sumatra"),  # the short way really does end on Sumatra
    ((0.5, 98.0), (0.5, 104.0), "Sumatra"),
])
def test_a_leg_over_the_date_line_is_the_short_one(a, b, land):
    assert land_crossed(a, b) == land


def test_outlines_without_points_are_no_land():
    a, b = (-1.0, 0.1), (1.0, 0.1)
    for coast in (_coast(), _coast([]), _coast([], [])):
        assert coast.leg_is_clear(a, b, at_least=20.0) and len(coast.room_nm(np.array(a))) == 0
    mixed = _coast([], ISLAND, [])
    assert (mixed.corners == np.array(ISLAND)).all()
    assert not mixed.leg_is_clear((0.0, 0.3), (1.0, 0.3), at_least=20.0)


@pytest.mark.parametrize("point", [(float("nan"), 0.0), (0.0, float("inf")), (91.0, 0.0), (0.0, 180.5), (1.0,)])
def test_a_broken_outline_is_refused_by_name_and_not_left_out(point):
    with pytest.raises(ValueError, match="Land outline 1 has an impossible point"):
        _coast(ISLAND, [(0.0, 0.0), point, (1.0, 1.0)])


@pytest.mark.parametrize("ring", [[(0.0, 0.0)], [(0.0, 0.0), (0.0, 0.1)], [(0.0, 0.0)] * 4, [(0.0, 0.0), (0.0, 0.1), (0.0, 0.2)]])
@pytest.mark.filterwarnings("error")
def test_outlines_without_an_area_still_keep_ships_away(ring):
    coast = _coast(ring)
    assert not coast.leg_is_clear((-1.0, -0.1), (1.0, -0.1), at_least=20.0)
    assert coast.leg_is_clear((-1.0, -0.5), (1.0, -0.5), at_least=20.0)


@pytest.mark.parametrize("lat", [0.0, 20.0, 30.0])
@pytest.mark.parametrize("at_least", [5.0, 20.0, 50.0, 100.0])
def test_more_than_20_nm_can_be_asked_for(lat, at_least):
    """The distance asked for was cut to 20 NM: a leg 25 NM off the coast passed as 50 NM clear."""
    corner = (lat, 60.0)
    coast = _coast([corner, (lat, 59.9), (lat + 0.01, 59.9)])
    degree = 60.04 * np.cos(np.radians(lat))  # NM in one degree of longitude there
    for share, clear in ((0.97, False), (1.03, True)):
        a, b = (lat - 2.5, 60.0 + share * at_least / degree), (lat + 2.5, 60.0 + share * at_least / degree)
        assert (_nearest_nm(corner, a, b) >= at_least) is clear
        assert coast.leg_is_clear(a, b, at_least=at_least) is clear


@pytest.mark.filterwarnings("error")
def test_a_leg_that_is_not_a_number_is_never_clear():
    coast, a, b = _coast(ISLAND), (10.0, 10.0), (11.0, 10.0)
    assert coast.leg_is_clear(a, b, at_least=20.0)
    for bad in (float("nan"), float("inf")):
        assert not coast.leg_is_clear((bad, 10.0), b, at_least=20.0)
        assert not coast.leg_is_clear(a, (11.0, bad), at_least=20.0)
        assert not coast.leg_is_clear(a, b, at_least=bad)
