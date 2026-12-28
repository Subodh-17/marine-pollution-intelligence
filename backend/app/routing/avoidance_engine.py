"""
Maritime route calculation and dynamic spill-avoidance engine.
Computes baseline shortest sea path, evaluates slick collision hazard, and generates
optimal avoidance trajectories maintaining mandatory environmental safety buffers.
"""
from __future__ import annotations

import math
from typing import List, Sequence

from app.routing.geometry import (
    haversine_distance_nm,
    initial_bearing_deg,
    segment_intersects_polygon,
    point_in_polygon,
    expand_polygon_buffer,
    min_route_distance_to_polygon_nm,
)
from app.routing.vessel_specs import VesselProfile, get_vessel_profile
from app.routing.land import land_crossed
from app.routing.fuel_engine import calculate_fuel_consumption
from app.routing.bypass import add_ways_around
from app.routing.maritime_graph import (
    build_base_maritime_graph,
    connect_custom_point,
)
from app.routing.models import (
    GeoPoint,
    SpillAvoidanceZone,
    RouteLegResponse,
    FuelAnalysisResponse,
    RouteSummaryResponse,
    RouteDeltaComparison,
    RoutePlanResponse,
    VesselProfileResponse,
)

SOLAS_ADVISORY_DISCLAIMER = (
    "NOTICE: ADVISORY DECISION SUPPORT ONLY. This automated route recommendation and "
    "fuel estimation system is intended solely for tactical decision-support and contingency planning. "
    "Under SOLAS Chapter V, Regulation 34 (Safe Navigation and Avoidance of Dangerous "
    "Situations) and IMO Resolution A.893(21), the Master and Officer of the Watch (OOW) maintain "
    "sole authority and statutory responsibility for passage planning, navigation safety, and route "
    "execution using certified Electronic Chart Display and Information Systems (ECDIS) and official "
    "updated hydrographic nautical charts."
)


class NoSeaRoute(ValueError):
    """The planner found no route that stays off land (and outside the slicks, when asked to)."""


def _build_route_summary(
    route_coords: List[List[float]],
    route_type: str,
    vessel: VesselProfile,
    speed_knots: float,
    current_fuel_mt: float | None,
    buffered_spills: Sequence[Sequence[Sequence[float]]],
    raw_spills: Sequence[Sequence[Sequence[float]]],
    bunker_price: float,
) -> RouteSummaryResponse:
    """Builds full RouteSummaryResponse with legs, fuel physics, and spill proximity metrics."""
    legs: List[RouteLegResponse] = []
    total_dist_nm = 0.0

    for i in range(len(route_coords) - 1):
        c1 = route_coords[i]
        c2 = route_coords[i + 1]
        dist = haversine_distance_nm(c1[0], c1[1], c2[0], c2[1])
        bearing = initial_bearing_deg(c1[0], c1[1], c2[0], c2[1])
        total_dist_nm += dist
        legs.append(
            RouteLegResponse(
                start_coord=[round(c1[0], 5), round(c1[1], 5)],
                end_coord=[round(c2[0], 5), round(c2[1], 5)],
                distance_nm=round(dist, 2),
                bearing_deg=round(bearing, 1),
            )
        )

    # Calculate closest distance to spill boundaries
    closest_dist_nm = float("inf")
    intersects_spill = False

    for poly in raw_spills:
        d = min_route_distance_to_polygon_nm(route_coords, poly)
        closest_dist_nm = min(closest_dist_nm, d)

    for i in range(len(route_coords) - 1):
        p1 = route_coords[i]
        p2 = route_coords[i + 1]
        for poly in raw_spills:
            if segment_intersects_polygon(p1, p2, poly):
                intersects_spill = True
                break
        if intersects_spill:
            break

    fuel_analysis = calculate_fuel_consumption(
        distance_nm=total_dist_nm,
        vessel=vessel,
        speed_knots=speed_knots,
        current_fuel_mt=current_fuel_mt,
        bunker_price_usd_per_mt=bunker_price,
    )

    fuel_resp = FuelAnalysisResponse(
        distance_nm=fuel_analysis.distance_nm,
        speed_knots=fuel_analysis.speed_knots,
        duration_hours=fuel_analysis.duration_hours,
        power_kw=fuel_analysis.power_kw,
        hourly_consumption_mt=fuel_analysis.hourly_consumption_mt,
        total_fuel_consumed_mt=fuel_analysis.total_fuel_consumed_mt,
        total_fuel_consumed_litres=fuel_analysis.total_fuel_consumed_litres,
        initial_fuel_mt=fuel_analysis.initial_fuel_mt,
        remaining_fuel_mt=fuel_analysis.remaining_fuel_mt,
        remaining_fuel_litres=fuel_analysis.remaining_fuel_litres,
        remaining_range_nm=fuel_analysis.remaining_range_nm,
        fuel_status=fuel_analysis.fuel_status,
        reserve_limit_mt=fuel_analysis.reserve_limit_mt,
        fuel_reserve_margin_pct=fuel_analysis.fuel_reserve_margin_pct,
        fuel_tank_capacity_mt=fuel_analysis.fuel_tank_capacity_mt,
        co2_emissions_mt=fuel_analysis.co2_emissions_mt,
        fuel_cost_usd=fuel_analysis.fuel_cost_usd,
    )

    return RouteSummaryResponse(
        route_type=route_type,
        coordinates=[[round(c[0], 5), round(c[1], 5)] for c in route_coords],
        distance_nm=round(total_dist_nm, 2),
        distance_km=round(total_dist_nm * 1.852, 2),
        duration_hours=fuel_analysis.duration_hours,
        speed_knots=fuel_analysis.speed_knots,
        intersects_spill=intersects_spill,
        closest_spill_distance_nm=round(closest_dist_nm, 2) if closest_dist_nm != float("inf") else None,
        legs=legs,
        fuel=fuel_resp,
    )


def _is_valid_polygon(poly: Sequence[Sequence[float]] | None) -> bool:
    """Verifies that a polygon has at least 3 valid finite numeric WGS 84 vertices."""
    if not poly or len(poly) < 3:
        return False
    for pt in poly:
        if not pt or len(pt) < 2:
            return False
        lat, lon = pt[0], pt[1]
        if lat is None or lon is None:
            return False
        try:
            f_lat = float(lat)
            f_lon = float(lon)
            if math.isnan(f_lat) or math.isnan(f_lon) or math.isinf(f_lat) or math.isinf(f_lon):
                return False
            if abs(f_lat) > 90.0 or abs(f_lon) > 180.0:
                return False
        except (ValueError, TypeError):
            return False
    return True


def plan_maritime_route(
    origin: GeoPoint,
    destination: GeoPoint,
    vessel_type: str = "Tanker",
    custom_speed_knots: float | None = None,
    current_fuel_mt: float | None = None,
    spill_buffer_nm: float = 2.0,
    avoid_spills: bool = True,
    spill_zones: Sequence[SpillAvoidanceZone] | None = None,
    bunker_price_usd_per_mt: float = 650.0,
) -> RoutePlanResponse:
    """
    Core planning function:
    1. Connects origin and destination to the navigable sea network.
    2. Computes the baseline shortest maritime path.
    3. Evaluates intersection against active oil slick polygons + safety buffer.
    4. If intersection is detected, plans an optimal detour around the hazard.
    5. Computes transparent fuel consumption and SOLAS advisory comparison metrics.
    """
    vessel = get_vessel_profile(vessel_type)
    speed = custom_speed_knots if custom_speed_knots and custom_speed_knots > 0 else vessel.service_speed_knots

    # Extract active spill polygons with strict geometry validation
    active_spills = [sz for sz in (spill_zones or []) if sz.active and _is_valid_polygon(sz.polygon_latlon)]
    raw_polygons = [sz.polygon_latlon for sz in active_spills]
    buffered_polygons = [
        expand_polygon_buffer(sz.polygon_latlon, buffer_nm=max(0.1, spill_buffer_nm))
        for sz in active_spills
    ]
    planned_zones = [sz.model_copy(update={"buffer_latlon": poly}) for sz, poly in zip(active_spills, buffered_polygons)]

    # --- 1. Compute Baseline Route ---
    for end, point in (("start", origin), ("destination", destination)):
        if land := land_crossed((point.lat, point.lon), (point.lat, point.lon)):
            raise NoSeaRoute(f"The {end} is on land or in shallows ({land}). Choose a point at sea or a port.")
    base_graph = build_base_maritime_graph()
    origin_id = "__origin__"
    dest_id = "__dest__"

    # Connect origin & destination to base graph
    g_base = connect_custom_point(
        base_graph, origin_id, origin.lat, origin.lon, label=origin.name or "Origin", k_nearest=5
    )
    g_base = connect_custom_point(
        g_base, dest_id, destination.lat, destination.lon, label=destination.name or "Destination", k_nearest=5
    )

    try:
        path_nodes = g_base.shortest_path(source=origin_id, target=dest_id)
    except (KeyError, ValueError):
        raise NoSeaRoute("No sea route between these points is known to this planner.") from None
    baseline_coords = [[g_base.nodes[n]["lat"], g_base.nodes[n]["lon"]] for n in path_nodes]

    baseline_summary = _build_route_summary(
        route_coords=baseline_coords,
        route_type="baseline",
        vessel=vessel,
        speed_knots=speed,
        current_fuel_mt=current_fuel_mt,
        buffered_spills=buffered_polygons,
        raw_spills=raw_polygons,
        bunker_price=bunker_price_usd_per_mt,
    )

    # --- 2. Check if baseline penetrates buffered spills ---
    baseline_penetrates_buffer = False
    for poly in buffered_polygons:
        for i in range(len(baseline_coords) - 1):
            if segment_intersects_polygon(baseline_coords[i], baseline_coords[i + 1], poly):
                baseline_penetrates_buffer = True
                break
        if baseline_penetrates_buffer:
            break

    # If no active spills or user chose not to avoid spills, return baseline as sole route
    if not avoid_spills or not active_spills:
        vessel_resp = VesselProfileResponse(**vessel.to_dict())
        return RoutePlanResponse(
            origin=origin,
            destination=destination,
            recommended_route_type="baseline",
            baseline_route=baseline_summary,
            spill_avoiding_route=None,
            comparison=None,
            spill_zones=planned_zones,
            vessel=vessel_resp,
            disclaimer=SOLAS_ADVISORY_DISCLAIMER,
        )

    # If baseline is already completely clear of buffered spills
    if not baseline_penetrates_buffer and (
        baseline_summary.closest_spill_distance_nm is None
        or baseline_summary.closest_spill_distance_nm >= spill_buffer_nm
    ):
        vessel_resp = VesselProfileResponse(**vessel.to_dict())
        # Baseline is already safe — return it directly as recommended; no detour needed
        return RoutePlanResponse(
            origin=origin,
            destination=destination,
            recommended_route_type="baseline_safe",
            baseline_route=baseline_summary,
            spill_avoiding_route=None,
            comparison=RouteDeltaComparison(
                extra_distance_nm=0.0,
                extra_distance_pct=0.0,
                extra_duration_hours=0.0,
                extra_fuel_consumed_mt=0.0,
                extra_fuel_consumed_litres=0.0,
                extra_fuel_consumed_pct=0.0,
                extra_cost_usd=0.0,
                extra_co2_mt=0.0,
                safety_buffer_maintained_nm=round(baseline_summary.closest_spill_distance_nm or spill_buffer_nm, 2),
            ),
            spill_zones=planned_zones,
            vessel=vessel_resp,
            disclaimer=SOLAS_ADVISORY_DISCLAIMER,
        )

    # --- 3. Compute Spill-Avoiding Route ---
    # Construct an avoidance graph where edges intersecting the buffered spill are removed or heavily penalized
    g_avoid = g_base.copy()
    # A slick that already surrounds the start or the destination cannot be avoided, only left or entered.
    avoidable_slicks, avoidable = [], []
    for slick, poly in zip(raw_polygons, buffered_polygons):
        if not any(point_in_polygon(p.lat, p.lon, poly) for p in (origin, destination)):
            avoidable_slicks.append(slick)
            avoidable.append(poly)

    # Remove all edges intersecting any buffered spill polygon, then join their open ends around it
    edges_to_remove = []
    for u, v in g_avoid.edges():
        u_lat, u_lon = g_avoid.nodes[u]["lat"], g_avoid.nodes[u]["lon"]
        v_lat, v_lon = g_avoid.nodes[v]["lat"], g_avoid.nodes[v]["lon"]

        for poly in avoidable:
            if segment_intersects_polygon([u_lat, u_lon], [v_lat, v_lon], poly):
                edges_to_remove.append((u, v))
                break

    for u, v in edges_to_remove:
        g_avoid.remove_edge(u, v)
    add_ways_around(g_avoid, avoidable_slicks, avoidable, edges_to_remove, max(0.1, spill_buffer_nm))

    # Calculate shortest path on avoidance graph
    try:
        avoid_path_nodes = g_avoid.shortest_path(source=origin_id, target=dest_id)
    except (KeyError, ValueError):
        raise NoSeaRoute(
            "No route that stays at sea and outside the slick's safety buffer was found. Try a smaller buffer."
        ) from None
    avoid_coords = [[g_avoid.nodes[n]["lat"], g_avoid.nodes[n]["lon"]] for n in avoid_path_nodes]

    avoid_summary = _build_route_summary(
        route_coords=avoid_coords,
        route_type="spill_avoiding",
        vessel=vessel,
        speed_knots=speed,
        current_fuel_mt=current_fuel_mt,
        buffered_spills=buffered_polygons,
        raw_spills=raw_polygons,
        bunker_price=bunker_price_usd_per_mt,
    )

    # --- 4. Delta Comparison Metrics ---
    extra_dist_nm = max(0.0, avoid_summary.distance_nm - baseline_summary.distance_nm)
    extra_dist_pct = (extra_dist_nm / max(1e-4, baseline_summary.distance_nm)) * 100.0
    extra_time_h = max(0.0, avoid_summary.duration_hours - baseline_summary.duration_hours)
    extra_fuel_mt = max(0.0, avoid_summary.fuel.total_fuel_consumed_mt - baseline_summary.fuel.total_fuel_consumed_mt)
    extra_fuel_litres = max(0.0, avoid_summary.fuel.total_fuel_consumed_litres - baseline_summary.fuel.total_fuel_consumed_litres)
    extra_fuel_pct = (extra_fuel_mt / max(1e-4, baseline_summary.fuel.total_fuel_consumed_mt)) * 100.0
    extra_cost = max(0.0, avoid_summary.fuel.fuel_cost_usd - baseline_summary.fuel.fuel_cost_usd)
    extra_co2 = max(0.0, avoid_summary.fuel.co2_emissions_mt - baseline_summary.fuel.co2_emissions_mt)

    comparison = RouteDeltaComparison(
        extra_distance_nm=round(extra_dist_nm, 2),
        extra_distance_pct=round(extra_dist_pct, 1),
        extra_duration_hours=round(extra_time_h, 2),
        extra_fuel_consumed_mt=round(extra_fuel_mt, 3),
        extra_fuel_consumed_litres=round(extra_fuel_litres, 1),
        extra_fuel_consumed_pct=round(extra_fuel_pct, 1),
        extra_cost_usd=round(extra_cost, 2),
        extra_co2_mt=round(extra_co2, 3),
        safety_buffer_maintained_nm=avoid_summary.closest_spill_distance_nm,
    )

    vessel_resp = VesselProfileResponse(**vessel.to_dict())

    recommended_type = (
        "baseline"
        if (not avoidable or not edges_to_remove or avoid_coords == baseline_coords)
        else "spill_avoiding"
    )

    return RoutePlanResponse(
        origin=origin,
        destination=destination,
        recommended_route_type=recommended_type,
        baseline_route=baseline_summary,
        spill_avoiding_route=avoid_summary,
        comparison=comparison,
        spill_zones=planned_zones,
        slick_around_endpoint=len(avoidable) < len(buffered_polygons),
        vessel=vessel_resp,
        disclaimer=SOLAS_ADVISORY_DISCLAIMER,
    )
