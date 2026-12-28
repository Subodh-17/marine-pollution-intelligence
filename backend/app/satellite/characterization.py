"""
Slick geometric characterisation.

Converts a binary detection mask into real, measured geometric properties.
When a geotransform is supplied, pixel measurements are converted to
geographic units (km / km^2) using a local equirectangular approximation
around the scene centre - adequate at the scale of a single Sentinel-1
scene (~100-250 km swath) and clearly documented as an approximation.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, asdict, field, replace

import numpy as np
from app.satellite import geometry_utils as gu

from app.satellite.synthetic import SceneGeoTransform
from app.satellite.utm import UtmGeoTransform


@dataclass
class SlickGeometry:
    confidence: float
    area_km2: float | None  # this and the other map measurements are None when the scene's location is unknown
    perimeter_km: float | None
    length_km: float | None
    width_km: float | None
    aspect_ratio: float
    orientation_deg: float | None
    centroid_lat: float | None
    centroid_lon: float | None
    bbox_latlon: list  # [[lat,lon], ...] 4 corners
    polygon_latlon: list  # simplified boundary of the largest patch [[lat,lon], ...]
    area_px: int
    component_count: int = 1
    largest_component_area_px: int = 0
    fragmentation_index: float = 0.0
    slick_quartile: str = "Q1"
    polygons_latlon: list = field(default_factory=list)  # the boundary of every patch, largest first
    reach_km: float | None = None  # from the centroid to the farthest oil pixel of any patch

    def to_dict(self):
        return asdict(self)

    def without_location(self) -> SlickGeometry:
        """Keeps only what the pixels alone can tell."""
        return replace(
            self, area_km2=None, perimeter_km=None, length_km=None, width_km=None, orientation_deg=None,
            centroid_lat=None, centroid_lon=None, bbox_latlon=[], polygon_latlon=[], polygons_latlon=[], reach_km=None,
        )


def _ellipse_outline(length: float, width: float) -> float:
    """Ramanujan's approximation of the perimeter."""
    return math.pi / 2 * (3 * (length + width) - math.sqrt((3 * length + width) * (length + 3 * width)))


def characterize_slick(
    mask: np.ndarray,
    confidence: float,
    gt: SceneGeoTransform | UtmGeoTransform,
    min_area_px: int = 10,
    min_component_px: int = 3,
) -> SlickGeometry | None:
    """
    Converts a binary detection mask into physical geometric properties.

    SIH-26143 AUDIT REVISION (§2 & §3):
    1. Rejection of tiny sub-threshold noise masks (min_area_px=10 by default)
       to prevent Lookalike false-alarm leakage from triggering AIS attribution.
    2. Multi-component aggregation: rather than discarding everything except
       the single largest connected component (which heavily under-reports
       spill area and mislocates centroids in large, fragmented slicks), all
       valid connected components (>= min_component_px) are aggregated.
    3. Global area-weighted centroid and overall bounding box across all parts.
    4. Slick-size quartile classification (Q1-Q4) and fragmentation index.
    """
    total_mask_px = int(mask.sum())
    if total_mask_px < min_area_px:
        return None

    labeled = gu.label(mask)
    props = gu.regionprops(labeled)
    if not props:
        return None

    # Filter out sub-pixel noise/speckle components
    valid_props = [p for p in props if p.area >= min_component_px]
    if not valid_props:
        return None

    valid_area_px = sum(p.area for p in valid_props)
    if valid_area_px < min_area_px:
        return None

    valid_props.sort(key=lambda p: p.area, reverse=True)
    r = valid_props[0]  # primary (largest) component

    # True area-weighted centroid across ALL valid components
    weighted_row = sum(p.area * p.centroid[0] for p in valid_props) / valid_area_px
    weighted_col = sum(p.area * p.centroid[1] for p in valid_props) / valid_area_px
    centroid_lat, centroid_lon = gt.pixel_to_latlon(weighted_row, weighted_col)

    lat_m_per_px, lon_m_per_px = gt.pixel_size_m(centroid_lat)
    total_area_km2 = valid_area_px * ((lat_m_per_px * lon_m_per_px) / 1e6)

    # Length, width and direction of the primary component, measured in metres north and east:
    # away from the equator a pixel is taller than it is wide
    rows, cols = np.nonzero(labeled == r.label)
    length_m, width_m, tilt = gu.inertia_axes_and_orientation(rows * -lat_m_per_px, cols * lon_m_per_px)
    length_km, width_km = length_m / 1000.0, width_m / 1000.0
    aspect_ratio = float(length_km / width_km) if (width_km > 0 and math.isfinite(width_km) and math.isfinite(length_km)) else 1.0

    # Sum perimeters across all valid components
    total_perimeter_px = sum(p.perimeter for p in valid_props)
    # shortcut: metres per pixel around an ellipse the size of the largest patch, used for every patch; measure each outline if perimeter is ever used in a calculation
    outline_px = _ellipse_outline(r.axis_major_length, r.axis_minor_length)
    m_per_px = (_ellipse_outline(length_m, width_m) / outline_px) if outline_px > 0 else math.sqrt(lat_m_per_px * lon_m_per_px)
    perimeter_km = (total_perimeter_px * m_per_px) / 1000.0

    # compass direction, 0 = north, 90 = east
    orientation_deg = float((90 - np.degrees(tilt)) % 180)

    # Global bounding box spanning all valid components
    min_row = min(p.bbox[0] for p in valid_props)
    min_col = min(p.bbox[1] for p in valid_props)
    max_row = max(p.bbox[2] for p in valid_props)
    max_col = max(p.bbox[3] for p in valid_props)

    bbox_corners_px = [
        (min_row, min_col), (min_row, max_col),
        (max_row, max_col), (max_row, min_col),
    ]
    bbox_latlon = [list(gt.pixel_to_latlon(rr, cc)) for rr, cc in bbox_corners_px]

    # simplified polygon boundary (contour) of each patch -> lat/lon, subsampled for payload size
    polygons_latlon = []
    reach_m = 0.0
    for p in valid_props:
        row0, col0, row1, col1 = p.bbox
        patch = labeled[row0:row1, col0:col1] == p.label
        contour = gu.find_boundary_contour(patch)
        step = max(1, len(contour) // 60)
        corners = (gt.pixel_to_latlon(row0 + row, col0 + col) for row, col in contour[::step])
        polygons_latlon.append([[round(lat, 6), round(lon, 6)] for lat, lon in corners])
        rows, cols = np.nonzero(patch)
        reach_m = max(reach_m, float(np.hypot((rows + row0 - weighted_row) * lat_m_per_px, (cols + col0 - weighted_col) * lon_m_per_px).max()))

    # Fragmentation and slick quartile categorization
    frag_index = round(float(1.0 - (r.area / valid_area_px)), 3)
    frame_coverage = valid_area_px / float(mask.size) if mask.size > 0 else 0.0
    if frame_coverage < 0.019:
        quartile = "Q1 (<1.9%)"
    elif frame_coverage < 0.043:
        quartile = "Q2 (1.9-4.3%)"
    elif frame_coverage < 0.11:
        quartile = "Q3 (4.3-11%)"
    else:
        quartile = "Q4 (>11%)"

    def _clean_float(val: float, default: float = 0.0, digits: int | None = None) -> float:
        if val is None or not math.isfinite(val):
            return default
        return round(float(val), digits) if digits is not None else float(val)

    return SlickGeometry(
        confidence=_clean_float(confidence, 0.0, 4),
        area_km2=_clean_float(total_area_km2, 0.0, 3),
        perimeter_km=_clean_float(perimeter_km, 0.0, 3),
        length_km=_clean_float(length_km, 0.0, 3),
        width_km=_clean_float(width_km, 0.0, 3),
        aspect_ratio=_clean_float(aspect_ratio, 1.0, 2),
        orientation_deg=_clean_float(orientation_deg, 0.0, 1),
        centroid_lat=_clean_float(centroid_lat, 0.0, 5),
        centroid_lon=_clean_float(centroid_lon, 0.0, 5),
        bbox_latlon=[[_clean_float(a, 0.0, 5), _clean_float(b, 0.0, 5)] for a, b in bbox_latlon],
        polygon_latlon=polygons_latlon[0],
        area_px=int(valid_area_px),
        component_count=len(valid_props),
        largest_component_area_px=int(r.area),
        fragmentation_index=_clean_float(frag_index, 0.0, 3),
        slick_quartile=quartile,
        polygons_latlon=polygons_latlon,
        reach_km=_clean_float(reach_m / 1000.0, 0.0, 3),
    )
