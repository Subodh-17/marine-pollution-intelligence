"""
AIS processing pipeline: cleaning -> spatial filtering -> temporal filtering
-> trajectory reconstruction, as specified in Sections 13-16 of the project
brief.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from math import radians, sin, cos, sqrt, atan2

from app.ais.schema import AISRecord

EARTH_RADIUS_KM = 6371.0


def haversine_km(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = radians(lat1), radians(lat2)
    dphi = radians(lat2 - lat1)
    dlmb = radians(lon2 - lon1)
    a = sin(dphi / 2) ** 2 + cos(p1) * cos(p2) * sin(dlmb / 2) ** 2
    return 2 * EARTH_RADIUS_KM * atan2(sqrt(a), sqrt(1 - a))


def clean_records(records: list[AISRecord]) -> list[AISRecord]:
    """Drop invalid coordinates/timestamps and duplicate (mmsi, timestamp) pings."""
    seen = set()
    out = []
    for r in records:
        if r is None:
            continue
        if not (-90 <= r.lat <= 90 and -180 <= r.lon <= 180):
            continue
        key = (r.mmsi, r.timestamp.isoformat())
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def _to_utc_naive(dt: datetime) -> datetime:
    """Normalize aware datetimes to naive UTC to match AISRecord timestamps."""
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


@dataclass(frozen=True)
class SlickPath:
    """Where the slick was estimated to be, from the oldest point traced back up to the image.

    The oil may have been released at any time along this path, so a ship is compared with the
    slick's position at the ship's own time and not only with the oldest point."""
    points: tuple  # ((time, lat, lon, uncertainty_km), ...), oldest first
    known_ranges: tuple = ()  # for each point: the uncertainty it would have if no current were missing; empty when none was

    @classmethod
    def from_drift(cls, drift: dict) -> "SlickPath":
        # Some old saved cases hold only the oldest point.
        rows = [p for p in (*(drift.get("backward_track") or [drift.get("probable_origin")]), drift.get("observed")) if p]
        if not rows:
            raise ValueError("Drift data contains no positions to build a slick path.")
        parsed = []
        for p in rows:
            unc = p.get("uncertainty_km")
            parsed.append((
                _to_utc_naive(datetime.fromisoformat(p["timestamp"])),
                float(p["lat"]),
                float(p["lon"]),
                float(unc) if unc is not None else 5.0,
            ))
        parsed, rows = zip(*sorted(zip(parsed, rows), key=lambda item: item[0][0]))
        known = tuple(
            float(p["uncertainty_if_known_km"]) if p.get("uncertainty_if_known_km") is not None else q[3]
            for p, q in zip(rows, parsed)
        )
        return cls(parsed, known if any(k != q[3] for k, q in zip(known, parsed)) else ())

    @classmethod
    def point(cls, lat: float, lon: float, when: datetime, uncertainty_km: float = 5.0) -> "SlickPath":
        return cls(((_to_utc_naive(when), lat, lon, uncertainty_km),))

    @property
    def start(self) -> datetime:
        return self.points[0][0]

    @property
    def end(self) -> datetime:
        return self.points[-1][0]

    def hours_outside(self, when: datetime) -> float:
        w = _to_utc_naive(when)
        return max(0.0, (self.start - w).total_seconds(), (w - self.end).total_seconds()) / 3600.0

    def at(self, when: datetime) -> tuple[float, float, float]:
        """(lat, lon, uncertainty_km) at that time; held at the first or last point outside the path."""
        w = _to_utc_naive(when)
        if w <= self.start:
            return self.points[0][1:]
        for (t0, lat0, lon0, u0), (t1, lat1, lon1, u1) in zip(self.points, self.points[1:]):
            if w <= t1:
                if t1 == t0:
                    return (lat1, lon1, u1)
                f = (w - t0) / (t1 - t0)
                dlon = ((lon1 - lon0 + 540.0) % 360.0) - 180.0
                lon = ((lon0 + f * dlon + 540.0) % 360.0) - 180.0
                return (lat0 + f * (lat1 - lat0), lon, u0 + f * (u1 - u0))
        return self.points[-1][1:]

    def known_range_km(self, when: datetime) -> float:
        w = _to_utc_naive(when)
        ranges = self.known_ranges
        if not ranges:
            return self.at(w)[2]
        if w <= self.start:
            return ranges[0]
        for (t0, _, _, _), r0, (t1, _, _, _), r1 in zip(self.points, ranges, self.points[1:], ranges[1:]):
            if w <= t1:
                return r1 if t1 == t0 else r0 + ((w - t0) / (t1 - t0)) * (r1 - r0)
        return ranges[-1]

    def distance_km(self, r: AISRecord) -> float:
        lat, lon, _ = self.at(r.timestamp)
        return haversine_km(lat, lon, r.lat, r.lon)

    def is_near(self, r: AISRecord, radius_km: float) -> bool:
        """Within the search radius, or within the slick's own position range where that is wider."""
        lat, lon, unc = self.at(r.timestamp)
        return haversine_km(lat, lon, r.lat, r.lon) <= max(radius_km, unc or 0.0)


def _summarize_exclusions(
    cleaned: list[AISRecord], candidate_mmsis: set, path: SlickPath, radius_km: float,
    window_start: datetime, window_end: datetime, limit: int = 5,
) -> list[dict]:
    """Says in plain words why the closest ships in the AIS data did not become candidates."""
    by_mmsi: dict[str, list[AISRecord]] = {}
    for r in cleaned:
        if r.mmsi not in candidate_mmsis:
            by_mmsi.setdefault(r.mmsi, []).append(r)

    out = []
    for mmsi, pts in by_mmsi.items():
        min_distance_km = min(path.distance_km(p) for p in pts)
        in_radius = any(path.is_near(p, radius_km) for p in pts)
        if any(window_start <= p.timestamp <= window_end for p in pts):
            reason = (
                f"sent AIS positions in the investigated period, but never came within {radius_km:.0f} km "
                "of where the slick is estimated to have been at that time, or within the range of that estimate."
            )
        elif in_radius and all(p.timestamp > window_end for p in pts):
            reason = "was only recorded after the image was taken, so it cannot have released oil that the image shows."
        elif in_radius:
            reason = (
                f"came within the {radius_km:.0f} km search radius, but none of its AIS positions fall inside the "
                f"investigated period ({window_start:%Y-%m-%d %H:%M} to {window_end:%Y-%m-%d %H:%M} UTC)."
            )
        else:
            reason = f"never came closer than {min_distance_km:.1f} km and was outside the investigated period."
        out.append({
            "mmsi": mmsi,
            "vessel_name": next((p.vessel_name for p in pts if p.vessel_name), None),
            "min_distance_km": round(min_distance_km, 1),
            "reason": reason,
        })
    out.sort(key=lambda e: e["min_distance_km"])
    return out[:limit]


@dataclass
class VesselTrajectory:
    mmsi: str
    vessel_name: str | None
    vessel_type: str | None
    imo: str | None
    points: list  # list[AISRecord], time-sorted
    min_distance_km: float  # to where the slick was at that time (see SlickPath)
    uncertainty_km: float  # of the slick's position at that time
    slick_lat: float
    slick_lon: float
    time_delta_hours: float  # hours outside the slick's path, 0 inside it
    closest_approach_time: datetime
    closest_approach_point: AISRecord
    gaps_minutes: list  # minutes between consecutive pings, those sent outside the search circle included
    max_gap_minutes: float
    avg_speed_knots: float
    speed_changes: list  # list of (time, delta_knots)
    course_changes: list  # list of (time, delta_deg)
    # Consecutive-ping (time, distance_km, implied_speed_knots) triples where
    # the implied speed exceeds MAX_REALISTIC_SPEED_KNOTS - i.e. physically
    # impossible for this to be the same vessel actually moving. This is a
    # DATA-QUALITY signal (corrupt/duplicate/spoofed record), not evidence
    # of vessel behaviour - see app/ais/behavior.py's POSITION_JUMP flag for
    # how it's surfaced with that distinction made explicit.
    position_jumps: list = field(default_factory=list)
    known_range_km: float | None = None  # uncertainty_km as it would be if no current were missing
    # Distance to the slick as seen in the image, where min_distance_km uses the slick's position at the ship's time.
    min_distance_to_detection_km: float | None = None
    closest_approach_to_detection_time: datetime | None = None

    def to_dict(self):
        return {
            "mmsi": self.mmsi,
            "vessel_name": self.vessel_name,
            "vessel_type": self.vessel_type,
            "imo": self.imo,
            "points": [p.to_dict() for p in self.points],
            "min_distance_km": round(self.min_distance_km, 3),
            "closest_approach_time": self.closest_approach_time.isoformat(),
            "closest_approach_point": self.closest_approach_point.to_dict(),
            "gaps_minutes": [round(g, 1) for g in self.gaps_minutes],
            "max_gap_minutes": round(self.max_gap_minutes, 1),
            "avg_speed_knots": round(self.avg_speed_knots, 2),
            "speed_changes": [{"time": t.isoformat(), "delta_knots": round(d, 2)} for t, d in self.speed_changes],
            "course_changes": [{"time": t.isoformat(), "delta_deg": round(d, 1)} for t, d in self.course_changes],
            "position_jumps": [
                {"time": t.isoformat(), "distance_km": round(dist, 2), "implied_speed_knots": round(kn, 1)}
                for t, dist, kn in self.position_jumps
            ],
            "min_distance_to_detection_km": (
                round(self.min_distance_to_detection_km, 3) if self.min_distance_to_detection_km is not None else None
            ),
            "closest_approach_to_detection_time": (
                self.closest_approach_to_detection_time.isoformat()
                if self.closest_approach_to_detection_time is not None else None
            ),
        }


def _course_delta(a: float, b: float) -> float:
    d = abs(a - b) % 360
    return min(d, 360 - d)


# A generous physical upper bound on surface-vessel speed - fast naval
# craft/hydrofoils/racing boats can approach this, ordinary commercial
# shipping (this project's actual subject matter) is typically 10-25 kn.
# Anything ABOVE this implied by consecutive-ping distance/time for the
# SAME MMSI cannot be a real vessel movement - it indicates a data problem
# (duplicate/reused MMSI, corrupted lat/lon field, spoofed transponder),
# not evasive behaviour, so it is surfaced as a data-quality caveat (see
# `POSITION_JUMP` in app/ais/behavior.py) rather than treated as suspicious
# vessel conduct.
MAX_REALISTIC_SPEED_KNOTS = 60.0
_KM_PER_NM = 1.852


def _implied_speed_knots(dist_km: float, dt_minutes: float) -> float | None:
    """Speed implied by straight-line distance over elapsed time. `None`
    when the elapsed time is too small to give a meaningful (numerically
    stable) estimate rather than a division-by-near-zero artifact - e.g.
    two records sharing (or nearly sharing) a timestamp."""
    if dt_minutes <= 1e-6:
        return None
    dt_hours = dt_minutes / 60.0
    return (dist_km / _KM_PER_NM) / dt_hours


# When a ship was near both inside and outside the slick's path, an hour outside counts like this many km.
_KM_PER_HOUR_OUTSIDE = 4.0


def reconstruct_trajectories(
    records: list[AISRecord],
    path: SlickPath,
    detection_lat: float | None = None,
    detection_lon: float | None = None,
    all_positions: list[AISRecord] | None = None,
) -> list[VesselTrajectory]:
    """Group by MMSI, sort by time, and derive the features used by behaviour analysis and scoring.

    `all_positions` also holds what these ships sent away from the slick. Without it, the time a ship spent
    outside the search circle would look like a gap in its transmissions.

    shortcut: only recorded positions are compared, so a file with one position per hour can miss a
    close pass; interpolate between nearby positions if such files matter."""
    by_mmsi: dict[str, list[AISRecord]] = {}
    for r in records:
        by_mmsi.setdefault(r.mmsi, []).append(r)
    tracks: dict[str, list[AISRecord]] = {}
    for r in all_positions or records:
        if r.mmsi in by_mmsi:
            tracks.setdefault(r.mmsi, []).append(r)

    trajectories = []
    for mmsi, pts in by_mmsi.items():
        pts = sorted(pts, key=lambda r: r.timestamp)
        if len(pts) < 1:
            continue

        distances = [path.distance_km(p) for p in pts]
        min_idx = min(range(len(pts)), key=lambda i: distances[i] + _KM_PER_HOUR_OUTSIDE * path.hours_outside(pts[i].timestamp))
        slick_lat, slick_lon, uncertainty_km = path.at(pts[min_idx].timestamp)

        det_min_distance = None
        det_closest_time = None
        if detection_lat is not None and detection_lon is not None:
            det_distances = [haversine_km(detection_lat, detection_lon, p.lat, p.lon) for p in pts]
            det_min_idx = min(range(len(pts)), key=lambda i: det_distances[i])
            det_min_distance = det_distances[det_min_idx]
            det_closest_time = pts[det_min_idx].timestamp

        gaps = []
        speed_changes = []
        course_changes = []
        position_jumps = []
        speeds = [p.sog for p in pts if p.sog is not None]
        near_times = {p.timestamp for p in pts}
        track = sorted(tracks[mmsi], key=lambda r: r.timestamp)
        for prev, cur in zip(track, track[1:]):
            dt_min = (cur.timestamp - prev.timestamp).total_seconds() / 60.0
            gaps.append(dt_min)
            if cur.timestamp not in near_times:
                continue  # what a ship did far from the slick says nothing about the slick
            if cur.sog is not None and prev.sog is not None:
                d_speed = cur.sog - prev.sog
                if abs(d_speed) >= 4.0:
                    speed_changes.append((cur.timestamp, d_speed))
            if cur.cog is not None and prev.cog is not None:
                d_course = _course_delta(cur.cog, prev.cog)
                if d_course >= 30.0:
                    course_changes.append((cur.timestamp, d_course))
            jump_km = haversine_km(prev.lat, prev.lon, cur.lat, cur.lon)
            implied_knots = _implied_speed_knots(jump_km, dt_min)
            if implied_knots is not None and implied_knots > MAX_REALISTIC_SPEED_KNOTS:
                position_jumps.append((cur.timestamp, jump_km, implied_knots))

        vessel_name = next((p.vessel_name for p in pts if p.vessel_name), None)
        vessel_type = next((p.vessel_type for p in pts if p.vessel_type), None)
        imo = next((p.imo for p in pts if p.imo), None)

        trajectories.append(VesselTrajectory(
            mmsi=mmsi,
            vessel_name=vessel_name,
            vessel_type=vessel_type,
            imo=imo,
            points=pts,
            min_distance_km=distances[min_idx],
            uncertainty_km=uncertainty_km,
            known_range_km=path.known_range_km(pts[min_idx].timestamp),
            slick_lat=slick_lat,
            slick_lon=slick_lon,
            time_delta_hours=path.hours_outside(pts[min_idx].timestamp),
            closest_approach_time=pts[min_idx].timestamp,
            closest_approach_point=pts[min_idx],
            gaps_minutes=gaps,
            max_gap_minutes=max(gaps) if gaps else 0.0,
            avg_speed_knots=(sum(speeds) / len(speeds)) if speeds else 0.0,
            speed_changes=speed_changes,
            course_changes=course_changes,
            position_jumps=position_jumps,
            min_distance_to_detection_km=det_min_distance,
            closest_approach_to_detection_time=det_closest_time,
        ))
    return trajectories


@dataclass
class ShipMatch:
    cleaned: int  # usable records, without duplicates
    in_place: list  # cleaned records within the radius
    in_window: list  # of those, the ones in the investigated period
    trajectories: list
    excluded: list
    window_start: datetime
    window_end: datetime


def match_ships(records: list[AISRecord], path: SlickPath, radius_km: float, window_hours: float) -> ShipMatch:
    """Clean, filter by place and time against the slick's path, and rebuild each ship's track.

    The investigated period runs from `window_hours` before the oldest traced point up to the image:
    a ship that came later cannot have released oil that the image already shows."""
    start, end = path.start - timedelta(hours=window_hours), path.end
    cleaned = clean_records(records)
    in_place = [r for r in cleaned if path.is_near(r, radius_km)]
    in_window = [r for r in in_place if start <= r.timestamp <= end]
    trajectories = reconstruct_trajectories(
        in_window, path, *path.points[-1][1:3], all_positions=[r for r in cleaned if start <= r.timestamp <= end])
    excluded = _summarize_exclusions(cleaned, {t.mmsi for t in trajectories}, path, radius_km, start, end)
    return ShipMatch(len(cleaned), in_place, in_window, trajectories, excluded, start, end)
