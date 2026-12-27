"""WGS 84 UTM to latitude/longitude (Krueger series, well below 1 mm), so no projection library is needed."""
from __future__ import annotations

import math
from dataclasses import dataclass

_A, _F = 6378137.0, 1 / 298.257223563
_N = _F / (2 - _F)
_SCALED_RADIUS = 0.9996 * _A / (1 + _N) * (1 + _N**2 / 4 + _N**4 / 64)
_BETA = (_N / 2 - 2 * _N**2 / 3 + 37 * _N**3 / 96, _N**2 / 48 + _N**3 / 15, 17 * _N**3 / 480)
_DELTA = (2 * _N - 2 * _N**2 / 3 - 2 * _N**3, 7 * _N**2 / 3 - 8 * _N**3 / 5, 56 * _N**3 / 15)


def is_utm(epsg: int | None) -> bool:
    return epsg is not None and (32601 <= epsg <= 32660 or 32701 <= epsg <= 32760)


def utm_to_latlon(epsg: int, easting: float, northing: float) -> tuple[float, float]:
    zone = epsg % 100
    if epsg > 32700:
        northing -= 10_000_000
    xi, eta = northing / _SCALED_RADIUS, (easting - 500_000) / _SCALED_RADIUS
    xi1 = xi - sum(b * math.sin(2 * j * xi) * math.cosh(2 * j * eta) for j, b in enumerate(_BETA, 1))
    eta1 = eta - sum(b * math.cos(2 * j * xi) * math.sinh(2 * j * eta) for j, b in enumerate(_BETA, 1))
    chi = math.asin(math.sin(xi1) / math.cosh(eta1))
    lat = chi + sum(d * math.sin(2 * j * chi) for j, d in enumerate(_DELTA, 1))
    lon = math.atan2(math.sinh(eta1), math.cos(xi1))
    return math.degrees(lat), zone * 6 - 183 + math.degrees(lon)


@dataclass
class UtmGeoTransform:
    """Maps pixel (row, col) -> (lat, lon) for a grid in UTM metres. Counterpart of SceneGeoTransform."""
    epsg: int
    easting: float
    northing: float
    pixel_m_x: float
    pixel_m_y: float  # negative (north -> south as row increases)

    def pixel_to_latlon(self, row: float, col: float) -> tuple[float, float]:
        return utm_to_latlon(self.epsg, self.easting + col * self.pixel_m_x, self.northing + row * self.pixel_m_y)

    def pixel_size_m(self, lat: float | None = None) -> tuple[float, float]:
        return abs(self.pixel_m_y), abs(self.pixel_m_x)
