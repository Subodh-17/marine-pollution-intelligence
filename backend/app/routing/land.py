"""Coarse land outlines for the planner's region (Red Sea to Singapore), used to refuse legs over land.

Drawn by hand and deliberately 10-30 km inside the real coast, so that ports stay at sea. They catch a leg
across a peninsula or an island. They do NOT show shoals, small islands, depth or harbour approaches.
shortcut: replace with a real coastline dataset if the planner is ever used for more than a demonstration.
"""
from __future__ import annotations

from typing import Sequence

from app.routing.geometry import segment_intersects_polygon

LAND: dict[str, list[tuple[float, float]]] = {
    "South Asia and the Malay Peninsula": [
        # Iran and Pakistan
        (30.6, 49.6), (29.1, 51.2), (28.0, 52.3), (26.8, 54.9), (27.4, 56.3), (27.2, 57.3), (25.85, 57.9),
        (25.5, 60.6), (25.4, 62.3), (25.45, 64.6), (25.7, 66.7), (24.9, 67.3), (24.1, 67.9),
        # Gujarat
        (23.6, 68.7), (23.3, 69.0), (23.05, 69.5), (23.15, 70.0), (23.2, 70.3), (22.95, 70.6), (22.35, 70.1),
        (22.2, 69.4), (22.0, 69.35), (21.7, 69.85), (21.1, 70.5), (20.95, 71.0), (21.25, 71.75), (21.8, 72.0),
        (22.35, 72.4), (21.7, 72.9), (21.1, 72.95), (20.4, 73.05),
        # West coast of India
        (19.35, 73.05), (19.0, 73.15), (18.6, 73.1), (17.0, 73.5), (16.05, 73.7), (15.42, 73.98), (14.8, 74.3),
        (12.9, 75.0), (11.87, 75.55), (11.25, 75.95), (9.97, 76.45), (8.9, 76.8), (8.5, 77.1), (8.25, 77.55),
        # East coast of India and Bangladesh
        (8.8, 78.0), (9.4, 78.9), (10.4, 79.7), (13.1, 80.1), (15.95, 80.7), (17.0, 82.05), (17.85, 83.2),
        (19.4, 84.7), (20.0, 85.7), (20.4, 86.4), (21.8, 87.4), (22.0, 90.0), (22.6, 92.0),
        # Myanmar, Thailand and Malaysia
        (21.4, 92.25), (20.3, 93.2), (16.2, 94.5), (16.1, 95.3), (16.9, 96.4), (16.5, 97.8), (14.0, 98.3),
        (12.4, 98.85), (9.9, 98.75), (8.3, 98.5), (7.4, 99.6), (5.4, 100.6), (4.2, 100.85), (3.0, 101.55),
        (2.6, 101.95), (2.3, 102.35), (1.95, 103.0), (1.5, 103.5), (1.5, 104.0), (2.5, 103.7), (4.0, 103.25),
        (6.1, 102.1), (7.2, 100.3), (9.2, 99.2), (11.8, 99.6), (13.7, 100.5), (30.0, 105.0), (40.0, 90.0), (40.0, 50.0),
    ],
    "Arabian Peninsula": [
        (30.0, 47.5), (29.2, 47.7), (26.4, 49.9), (25.6, 50.2), (24.7, 51.0), (24.0, 52.5), (24.2, 54.5), (24.85, 55.25),
        (25.7, 56.1), (26.15, 56.3), (25.1, 56.2), (24.3, 56.6), (23.45, 58.4), (22.4, 59.55), (20.8, 58.3), (19.7, 57.5),
        (19.1, 57.55), (18.15, 56.4), (17.15, 54.7), (17.15, 54.0), (15.9, 52.1), (14.75, 49.1), (13.05, 45.0),
        (12.95, 43.7), (17.0, 43.0), (21.5, 39.6), (25.0, 37.6), (28.0, 35.7), (29.4, 35.2),
    ],
    "Sri Lanka": [
        (9.6, 80.3), (8.6, 81.05), (7.7, 81.5), (6.9, 81.65), (6.3, 81.1), (6.1, 80.6), (6.2, 80.3), (6.9, 80.05),
        (8.0, 79.98), (9.0, 80.2),
    ],
    "Adam's Bridge and Palk Strait shallows": [(9.4, 78.9), (9.05, 79.6), (8.9, 80.2), (9.6, 80.3), (10.1, 80.0), (10.4, 79.7)],
    "Sumatra": [
        (5.3, 95.5), (5.0, 97.3), (4.0, 98.2), (3.4, 98.9), (2.4, 100.1), (1.7, 101.3), (1.0, 102.4), (0.3, 103.3),
        (-1.0, 104.0), (-3.0, 105.7), (-5.7, 105.5), (-5.5, 104.5), (-3.5, 102.2), (-1.0, 100.5), (0.5, 99.2),
        (2.0, 98.6), (3.2, 97.2), (4.3, 96.0),
    ],
}


def land_crossed(a: Sequence[float], b: Sequence[float]) -> str | None:
    """Name of the first landmass the straight leg from a to b touches, or None. Points are (lat, lon)."""
    return next((name for name, outline in LAND.items() if segment_intersects_polygon(a, b, outline)), None)
