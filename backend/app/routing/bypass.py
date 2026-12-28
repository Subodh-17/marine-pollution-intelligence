"""Ways around slicks: a ship leaves the usual lane, passes the corners of the safety buffers and joins the lane again."""
from __future__ import annotations

from itertools import combinations
from typing import Sequence

import numpy as np
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra

from app.routing.geometry import expand_polygon_buffer, haversine_distance_nm, point_in_polygon
from app.routing.land import LAND, land_crossed
from app.routing.maritime_graph import MaritimeGraph

# The land outlines lie 10-30 km inside the real coast, so this keeps a ship at least 7 km from it.
# shortcut: shoals, depths and small islands are not known here; use a real chart before relying on a bypass.
OFF_LAND_NM = 20.0
PORT_COAST_NM = 60.0  # a port's own coast: ships leaving Salalah or Kandla still have it beside them 40 NM out
# Where a buffer covers a turning point, a ship stays on its lane until this far from the buffer. Joining the far
# ends of the lanes instead would cut across open sea.
LEAVE_LANE_NM = 10.0


def _edges(rings: Sequence[Sequence[Sequence[float]]]) -> tuple[np.ndarray, np.ndarray]:
    return (np.array([p[:2] for r in rings for p in r], float),
            np.array([p[:2] for r in rings for p in [*r[1:], r[0]]], float))


_LAND = _edges(list(LAND.values()))


def _side(o, p, q):
    return (p[..., 0] - o[..., 0]) * (q[..., 1] - o[..., 1]) - (p[..., 1] - o[..., 1]) * (q[..., 0] - o[..., 0])


def _covered(points: np.ndarray, zone: Sequence[Sequence[float]]) -> np.ndarray:
    """Which points lie in a zone. Zones bulge outwards everywhere, so a point inside is on one side of all edges."""
    a, b = _edges([zone])
    side = _side(a, b, points[:, None])
    return (side >= 0).all(axis=1) | (side <= 0).all(axis=1)


def _hits(a: np.ndarray, ends: np.ndarray, edges: tuple[np.ndarray, np.ndarray]) -> np.ndarray:
    """For every leg from a to one of the ends: does it touch any of the edges?"""
    b, (c, d) = ends[:, None], edges
    return ((_side(a, b, c) * _side(a, b, d) <= 0) & (_side(c, d, a) * _side(c, d, b) <= 0)).any(axis=1)


def _leave_lane(a: tuple[float, float], b: tuple[float, float], edges: tuple[np.ndarray, np.ndarray]) -> tuple[float, float]:
    """The point on the lane from a to b where a ship from a turns off, before it touches any of the edges."""
    dist = haversine_distance_nm(*a, *b)
    if dist <= 1e-6:
        return a
    a_, b_, (c, d) = np.array(a), np.array(b), edges
    from_a, from_b = _side(c, d, a_), _side(c, d, b_)
    hit = (_side(a_, b_, c) * _side(a_, b_, d) <= 0) & (from_a * from_b <= 0) & (from_a != from_b)
    touch = (from_a[hit] / (from_a[hit] - from_b[hit])).min(initial=1.0)
    share = max(0.0, touch - LEAVE_LANE_NM / dist)
    return a[0] + share * (b[0] - a[0]), a[1] + share * (b[1] - a[1])


def _wrap_dlon(dlon: np.ndarray) -> np.ndarray:
    """Wrap longitude deltas into [-180, 180) so ?180? dateline crossings stay short."""
    return ((dlon + 180.0) % 360.0) - 180.0


def _distance_nm(points: np.ndarray, a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Distances from points to the lines a-b, on a map that is flat around each line's start."""
    mid_lat = 0.5 * (a[..., 0] + b[..., 0])
    scale = np.stack([np.full_like(mid_lat, 60.0), 60.0 * np.cos(np.radians(mid_lat))], axis=-1)
    line = np.stack([b[..., 0] - a[..., 0], _wrap_dlon(b[..., 1] - a[..., 1])], axis=-1) * scale
    to_point = np.stack([points[..., 0] - a[..., 0], _wrap_dlon(points[..., 1] - a[..., 1])], axis=-1) * scale
    along = np.clip((line * to_point).sum(-1) / np.maximum((line ** 2).sum(-1), 1e-12), 0, 1)
    return np.hypot(*np.moveaxis(to_point - along[..., None] * line, -1, 0))


def add_ways_around(graph: MaritimeGraph, slicks: Sequence[Sequence[Sequence[float]]],
                    zones: Sequence[Sequence[Sequence[float]]], blocked: Sequence[tuple[str, str]], buffer_nm: float) -> None:
    """Joins the open ends of the blocked lanes again, around the buffered zones. The zones belong to the slicks one by one."""
    at = {n: (d["lat"], d["lon"]) for n, d in graph.nodes.items()}
    covered = {n for edge in blocked for n in edge if any(point_in_polygon(*at[n], z) for z in zones)}
    zone_edges = _edges(zones)

    # Ends to join: both ends of a blocked lane, or every lane that leads to the turning points a buffer covers.
    joins = {tuple(sorted(e)) for e in blocked if not covered & set(e)}
    todo = set(covered)
    while todo:
        group, ends = [todo.pop()], set()
        for node in group:
            near = {v if u == node else u for u, v in blocked if node in (u, v)}
            for open_end in near - covered:
                turn_off = f"__off_{open_end}_{node}__"
                at[turn_off] = _leave_lane(at[open_end], at[node], zone_edges)
                graph.add_node(turn_off, *at[turn_off], label="Leaves the lane")
                graph.add_edge(open_end, turn_off, weight=haversine_distance_nm(*at[open_end], *at[turn_off]))
                ends.add(turn_off)
            group += near & todo
            todo -= near
        joins |= set(combinations(sorted(ends), 2))
    if not joins:
        return

    corners, beside = [], []  # the corners to pass, and the two next to each in its own ring
    for slick in slicks:
        ring = expand_polygon_buffer(slick, buffer_nm * 1.03 + 0.01, sides=8)[:-1]
        corners += ring
        beside += [(ring[i - 1], ring[(i + 1) % len(ring)]) for i in range(len(ring))]
    names = sorted({n for pair in joins for n in pair})
    points = np.array([at[n] for n in names] + corners, float)
    lane_points = len(names)
    off_land = _distance_nm(points[:, None], *_LAND).min(axis=1)
    usable = off_land >= OFF_LAND_NM
    for zone in zones:
        usable &= ~_covered(points, zone)
    usable[usable] = [not land_crossed(p, p) for p in points[usable].tolist()]
    usable[:lane_points] = True  # a port may lie closer to the coast
    beside = np.array([(at[n], at[n]) for n in names] + beside, float)[usable]
    points, off_land = points[usable], off_land[usable]

    # Precompute segment bounding boxes so each candidate batch only tests overlapping edges and nearby land vertices.
    z_min = np.minimum(zone_edges[0], zone_edges[1])
    z_max = np.maximum(zone_edges[0], zone_edges[1])
    l_min = np.minimum(_LAND[0], _LAND[1])
    l_max = np.maximum(_LAND[0], _LAND[1])
    land_pts = _LAND[0]
    row, col, length = [], [], []
    for i, a in enumerate(points[:-1]):
        later = np.arange(i + 1, len(points))
        if i >= lane_points:  # a shortest way only grazes the corners it passes, so skip legs that cut into one
            b, near_a, near_b = points[later], beside[i], beside[later]
            grazes = _side(a, b, near_a[0]) * _side(a, b, near_a[1]) >= 0
            later = later[grazes & (_side(a, b, near_b[:, 0]) * _side(a, b, near_b[:, 1]) >= 0)]
        for start in range(0, len(later), 64):
            batch = later[start:start + 64]
            pts = points[batch]
            b_min = np.minimum(a, pts.min(axis=0))
            b_max = np.maximum(a, pts.max(axis=0))
            zm = (z_max[:, 0] >= b_min[0]) & (z_min[:, 0] <= b_max[0]) & (z_max[:, 1] >= b_min[1]) & (z_min[:, 1] <= b_max[1])
            if zm.any():
                batch = batch[~_hits(a, pts, (zone_edges[0][zm], zone_edges[1][zm]))]
                if len(batch) == 0:
                    continue
                pts = points[batch]
                b_min = np.minimum(a, pts.min(axis=0))
                b_max = np.maximum(a, pts.max(axis=0))
            lm = (l_max[:, 0] >= b_min[0]) & (l_min[:, 0] <= b_max[0]) & (l_max[:, 1] >= b_min[1]) & (l_min[:, 1] <= b_max[1])
            if lm.any():
                batch = batch[~_hits(a, pts, (_LAND[0][lm], _LAND[1][lm]))]
                if len(batch) == 0:
                    continue
                pts = points[batch]
                b_min = np.minimum(a, pts.min(axis=0))
                b_max = np.maximum(a, pts.max(axis=0))
            # Never closer to the coast than allowed, or than the lane point where the leg starts or ends.
            lat_pad = (OFF_LAND_NM + 1.0) / 60.0
            cos_lat = max(0.05, float(np.cos(np.radians(max(abs(b_min[0]), abs(b_max[0]))))))
            lon_pad = lat_pad / cos_lat
            if b_max[1] - b_min[1] > 180.0:
                lon_ok = np.ones(len(land_pts), dtype=bool)
            else:
                lon_ok = (
                    ((land_pts[:, 1] - b_min[1]) % 360.0 <= b_max[1] - b_min[1] + lon_pad)
                    | ((b_min[1] - land_pts[:, 1]) % 360.0 <= lon_pad)
                )
            pm = (land_pts[:, 0] >= b_min[0] - lat_pad) & (land_pts[:, 0] <= b_max[0] + lat_pad) & lon_ok
            if pm.any():
                lp = land_pts[pm]
                dists = _distance_nm(lp, a[None, None], pts[:, None])
                # Only relax coastal clearance for a low-clearance endpoint's own coast,
                # never letting a coastal port lower clearance against distant unrelated coasts.
                da = np.hypot((lp[:, 0] - a[0]) * 60.0,
                              _wrap_dlon(lp[:, 1] - a[1]) * 60.0 * np.cos(np.radians(0.5 * (lp[:, 0] + a[0]))))
                db = np.hypot((lp[None, :, 0] - pts[:, None, 0]) * 60.0,
                              _wrap_dlon(lp[None, :, 1] - pts[:, None, 1]) * 60.0 * np.cos(np.radians(0.5 * (lp[None, :, 0] + pts[:, None, 0]))))
                req_a = np.where(da <= PORT_COAST_NM, min(OFF_LAND_NM, float(off_land[i])), OFF_LAND_NM)
                req_b = np.where(db <= PORT_COAST_NM, np.minimum(OFF_LAND_NM, off_land[batch])[:, None], OFF_LAND_NM)
                room = np.minimum(req_a[None, :], req_b)
                batch = batch[(dists >= room - 0.1).all(axis=1)]
            for j in batch:
                row.append(i), col.append(j), length.append(haversine_distance_nm(*a, *points[j]))

    first = {n: i for i, n in enumerate(names)}
    size = len(points)
    starts = sorted({first[u] for u, _ in joins})
    _, before = dijkstra(csr_matrix((length, (row, col)), (size, size)), directed=False, indices=starts, return_predecessors=True)
    for u, v in joins:
        here, name, back = first[v], v, before[starts.index(first[u])]
        while back[here] >= 0:
            i = int(back[here])
            # Every way around gets points of its own. Shared ones would let a ship change lanes in mid-ocean.
            previous = u if i == first[u] else f"__around_{u}_{v}_{i}__"
            if previous != u:
                graph.add_node(previous, *map(float, points[i]), label="Around a slick")
            graph.add_edge(previous, name, weight=haversine_distance_nm(*points[i], *points[here]))
            here, name = i, previous
