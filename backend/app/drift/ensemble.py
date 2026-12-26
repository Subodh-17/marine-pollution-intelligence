"""Where the slick could have been, given what is not known about wind, currents and how oil moves.

The main track uses one value for everything. Here 2,000 copies of the slick are moved with inputs that differ as
described below, and the regions that hold 50% and 90% of the copies are reported.

The two errors are standard deviations: about a third of the copies differ by more than that. Each copy keeps its values for the
whole run. Only the wind factor and the diffusion have a published source: NOAA's GNOME model uses a wind factor of 1-4% that stays the same for
one particle during a run, and suggests a diffusion of 1e5 cm2/s (10 m2/s) for coastal water
(https://gnome.orr.noaa.gov/doc/pygnome/tech_notes.html). The others are assumptions of this project. The regions are therefore
the spread of the model under these assumptions. They have not been checked against real drifters or spills, so "90%" means 90% of
the copies and not a 90% chance that the oil was there.
"""
from __future__ import annotations

import math

import numpy as np

MEMBERS = 2000
SEED = 26143                        # fixed: the same case always gives the same regions
WIND_FACTOR_RANGE = (0.01, 0.04)
DEFLECTION_RANGE_DEG = (0.0, 30.0)
CURRENT_ERROR_MS = 0.10             # standard deviation of each component, constant during a run
CURRENT_UNKNOWN_MS = 0.30           # used instead for the hours without a current of their own
WIND_ERROR_MS = 1.5
DIFFUSION_M2S = 10.0
KM_PER_DEG = 111.195
_VERTICES = 36


class Ensemble:
    def __init__(self, start_radius_km: float, central_factor: float, central_deflection_deg: float):
        rng = np.random.default_rng(SEED)
        self.start_radius_km = start_radius_km
        side = -1.0 if central_deflection_deg < 0 else 1.0
        self._central = _wind_matrix(np.array([central_factor]), np.array([central_deflection_deg]))
        self._matrix = _wind_matrix(rng.uniform(*WIND_FACTOR_RANGE, MEMBERS), side * rng.uniform(*DEFLECTION_RANGE_DEG, MEMBERS))
        self._current = rng.normal(0, 1, (MEMBERS, 2))
        self._wind = rng.normal(0, WIND_ERROR_MS, (MEMBERS, 2))
        self._walk = rng.normal(0, 1, (MEMBERS, 2))
        angle, r = rng.uniform(0, 2 * math.pi, MEMBERS), start_radius_km * np.sqrt(rng.uniform(0, 1, MEMBERS))
        self._start = np.stack([r * np.cos(angle), r * np.sin(angle)], axis=1)

    def offsets_km(self, direction: int, seconds: float, wind_run_m: tuple[float, float], hours_without_current: float = 0.0) -> np.ndarray:
        """East/north offset of every copy from the main track after `seconds`; `wind_run_m` is the wind vector summed over that time."""
        wind, blind = np.array(wind_run_m), hours_without_current * 3600
        current_error_m = CURRENT_ERROR_MS * (seconds - blind) + CURRENT_UNKNOWN_MS * blind
        moved = np.einsum("nij,nj->ni", self._matrix, wind + self._wind * seconds) - self._central[0] @ wind + self._current * current_error_m
        return self._start + (direction * moved + self._walk * math.sqrt(2 * DIFFUSION_M2S * seconds)) / 1000.0

    def describe(self, hours_without_current: float) -> dict:
        return {
            "members": MEMBERS, "wind_factor_range": list(WIND_FACTOR_RANGE), "deflection_range_deg": list(DEFLECTION_RANGE_DEG),
            "current_error_ms": CURRENT_ERROR_MS, "current_unknown_ms": CURRENT_UNKNOWN_MS, "hours_without_current": round(hours_without_current, 1), "wind_error_ms": WIND_ERROR_MS, "diffusion_m2s": DIFFUSION_M2S,
            "start_radius_km": round(self.start_radius_km, 2), "validated_against_drifters": False,
        }


def _wind_matrix(factor: np.ndarray, deflection_deg: np.ndarray) -> np.ndarray:
    """Turns a wind vector clockwise by the deflection and scales it by the wind factor."""
    a = np.radians(deflection_deg)
    return np.stack([np.stack([factor * np.cos(a), factor * np.sin(a)], -1), np.stack([-factor * np.sin(a), factor * np.cos(a)], -1)], -2)


def summarize(offsets: np.ndarray, lat: float, lon: float) -> dict:
    """The 90% distance from the main track, and the ellipses that hold 50% and 90% of the copies, as map outlines."""
    if not np.isfinite(offsets).all():
        raise ValueError("Non-finite drift ensemble offsets")
    mean, cov = offsets.mean(0), np.cov(offsets.T) + np.eye(2) * 1e-9
    axes = np.linalg.cholesky(cov)
    reach = np.linalg.norm(np.linalg.solve(axes, (offsets - mean).T), axis=0)
    angle = np.linspace(0, 2 * math.pi, _VERTICES, endpoint=False)
    circle = np.stack([np.cos(angle), np.sin(angle)])
    out = {"uncertainty_km": round(float(np.quantile(np.linalg.norm(offsets, axis=1), 0.9)), 2)}
    for name, share in (("50", 0.5), ("90", 0.9)):
        k = float(np.quantile(reach, share))
        edge = mean[:, None] + k * axes @ circle
        out[f"region_{name}"] = [
            [round(lat + float(n) / KM_PER_DEG, 4), round(lon + float(e) / (KM_PER_DEG * max(0.01, math.cos(math.radians(lat)))), 4)]  # not wrapped at 180 degrees, so the outline stays in one piece
            for e, n in edge.T
        ]
        out[f"region_{name}_km2"] = round(math.pi * k * k * float(np.linalg.det(axes)), 1)
    return out
