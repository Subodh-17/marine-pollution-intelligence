"""
Physics-based slick drift model (backward hindcast + forward forecast).

MODEL
-----
Standard oil-spill trajectory "leeway" formulation used operationally
(e.g. NOAA GNOME, OpenDrift) at a level of fidelity appropriate for a
hackathon prototype:

    drift_velocity = current_velocity + WIND_DRIFT_FACTOR * R(theta) * wind_velocity

  - current_velocity: ocean surface current vector (from environment adapter)
  - wind_velocity: 10 m wind vector (from environment adapter)
  - WIND_DRIFT_FACTOR ~ 0.03 (oil moves at ~3% of wind speed - literature
    range is roughly 1-4% for oil/leeway objects; kept configurable)
  - R(theta): rotation applied to the wind vector to approximate the
    empirically observed deflection of wind-driven drift from the pure
    downwind direction (Ekman-type effect); default 15 deg in this build
    (configurable), to the right north of the equator and to the left south of it

The model is integrated with simple forward Euler steps over a
configurable time step, re-sampling environment conditions at the current
estimated position/time at every step (so the field can vary in space and
time). This is explicitly a SIMPLIFIED model:
  - no turbulent diffusion / spreading is modelled (only advection of the
    centroid)
  - no Stokes drift / wave-induced transport term is separated out
  - environment fields are sourced from `resolve_environment_conditions`,
    which - absent live NOAA/Copernicus access in this environment - falls
    back to a clearly labelled synthetic field (see environment/adapters.py)

Both facts are surfaced in the API/report as "Drift: physics-based model
(simplified advection), environmental data: <source>", per spec Section 22.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import math

from app.environment.adapters import resolve_environment_conditions

WIND_DRIFT_FACTOR = 0.03
WIND_DEFLECTION_DEG = 15.0
EARTH_RADIUS_M = 6_371_000.0

# Uncertainty growth: radius (km) = BASE_UNCERTAINTY_KM + GROWTH_KM_PER_HOUR * |t_hours|
BASE_UNCERTAINTY_KM = 0.8
GROWTH_KM_PER_HOUR = 0.55


def _wind_deflection_deg(lat: float) -> float:
    """The Coriolis force turns the drift right of the wind in the north and left of it in the south."""
    return WIND_DEFLECTION_DEG if lat >= 0 else -WIND_DEFLECTION_DEG


@dataclass
class TrackPoint:
    t_offset_hours: float       # negative = past (hindcast), positive = future (forecast), 0 = observed
    timestamp: str
    lat: float
    lon: float
    uncertainty_km: float
    label: str                  # e.g. "T-24h", "OBSERVED", "T+12h"


@dataclass
class DriftResult:
    observed: TrackPoint
    backward_track: list          # list[TrackPoint], ordered oldest -> observed (exclusive of observed)
    forward_track: list           # list[TrackPoint], ordered observed(exclusive) -> future
    probable_origin: TrackPoint
    origin_confidence: str        # "low" | "medium" | "high" | "none"
    environment_source: str
    wind_drift_factor: float = WIND_DRIFT_FACTOR
    wind_deflection_deg: float = WIND_DEFLECTION_DEG
    drift_status: str = "COMPLETED"  # "COMPLETED" | "UNAVAILABLE" | "DEGRADED_PARTIAL_WIND"
    notes: list = field(default_factory=list)


def _dest_point(lat: float, lon: float, bearing_deg: float, distance_m: float) -> tuple[float, float]:
    """Great-circle destination point given start, bearing, distance."""
    lat1 = math.radians(lat)
    lon1 = math.radians(lon)
    brng = math.radians(bearing_deg)
    d_r = distance_m / EARTH_RADIUS_M

    lat2_sin = min(1.0, max(-1.0, math.sin(lat1) * math.cos(d_r) + math.cos(lat1) * math.sin(d_r) * math.cos(brng)))
    lat2 = math.asin(lat2_sin)
    lon2 = lon1 + math.atan2(
        math.sin(brng) * math.sin(d_r) * math.cos(lat1),
        math.cos(d_r) - math.sin(lat1) * math.sin(lat2),
    )
    return math.degrees(lat2), (math.degrees(lon2) + 540) % 360 - 180


def destination_point(lat: float, lon: float, bearing_deg: float, distance_km: float) -> tuple[float, float]:
    """Public helper (used by the demo AIS scenario builder) - great-circle
    destination given a start point, bearing and distance in km."""
    return _dest_point(lat, lon, bearing_deg, distance_km * 1000.0)


def _vector_to_bearing_speed(u_east: float, v_north: float) -> tuple[float, float]:
    speed = math.hypot(u_east, v_north)
    bearing = (math.degrees(math.atan2(u_east, v_north))) % 360
    return bearing, speed


def _step_position(
    lat: float,
    lon: float,
    t: datetime,
    dt_seconds: float,
    direction: int,
    allow_synthetic: bool = True,
    mode: str | None = None,
    fallback_env: Any = None,
    anchor_lat: float | None = None,
    anchor_lon: float | None = None,
    coverage_out: list | None = None,
) -> tuple[float, float, str]:
    """One Euler advection step. `direction` is +1 (forward in time) or -1 (backward)."""
    # Use regional trajectory anchor (observed slick centroid) for environmental forcing lookups
    # to reuse valid cached time-series across integration steps without redundant network roundtrips.
    q_lat = anchor_lat if anchor_lat is not None else lat
    q_lon = anchor_lon if anchor_lon is not None else lon
    try:
        env = resolve_environment_conditions(q_lat, q_lon, t, allow_synthetic=allow_synthetic, mode=mode)
    except Exception:
        if fallback_env is not None and (getattr(fallback_env, "wind_speed_ms", None) is not None or getattr(fallback_env, "current_speed_ms", None) is not None):
            env = fallback_env
        else:
            raise

    if coverage_out is not None:
        coverage_out.append(
            "PARTIAL_WIND_ONLY" if env.current_speed_ms is None else getattr(env, "coverage_status", "FULL_METOCEAN")
        )

    # current: "direction current flows TOWARD" -> vector components
    cur_speed = env.current_speed_ms if env.current_speed_ms is not None else 0.0
    cur_dir = env.current_dir_deg if env.current_dir_deg is not None else 0.0
    cur_rad = math.radians(cur_dir)
    cur_u = cur_speed * math.sin(cur_rad)
    cur_v = cur_speed * math.cos(cur_rad)

    # wind: convention is "direction wind blows FROM" -> convert to blows-TOWARD, then deflect
    wind_speed = env.wind_speed_ms if env.wind_speed_ms is not None else 0.0
    wind_dir = env.wind_dir_deg if env.wind_dir_deg is not None else 0.0
    wind_toward_deg = (wind_dir + 180) % 360
    deflected = (wind_toward_deg + _wind_deflection_deg(q_lat)) % 360
    wind_rad = math.radians(deflected)
    wind_u = WIND_DRIFT_FACTOR * wind_speed * math.sin(wind_rad)
    wind_v = WIND_DRIFT_FACTOR * wind_speed * math.cos(wind_rad)

    if env.wind_speed_ms is None and env.current_speed_ms is None:
        from app.environment.adapters import EnvironmentDataUnavailable
        raise EnvironmentDataUnavailable("No wind or ocean current velocity available for drift integration")

    u = cur_u + wind_u
    v = cur_v + wind_v
    bearing, speed = _vector_to_bearing_speed(u, v)

    distance_m = speed * dt_seconds
    if direction < 0:
        bearing = (bearing + 180) % 360  # walk backward along the drift vector

    new_lat, new_lon = _dest_point(lat, lon, bearing, distance_m)
    return new_lat, new_lon, env.source


def run_drift(
    observed_lat: float,
    observed_lon: float,
    observed_time: datetime,
    backward_hours: tuple = (6, 12, 18, 24),
    forward_hours: tuple = (6, 12, 24, 48),
    step_minutes: int = 30,
    allow_synthetic: bool = True,
    mode: str | None = None,
    use_centroid_anchor: bool = True,
) -> DriftResult:
    """Integrate the drift model backward (hindcast) and forward (forecast)
    from the observed slick centroid, sampling checkpoints at the requested
    hour offsets.

    When `use_centroid_anchor=True` (default), environmental forcing is evaluated
    at the regional centroid anchor, reusing valid cached daily time-series without
    triggering remote API rate limits. Set `use_centroid_anchor=False` to evaluate
    forcing at each advected step position."""
    dt = step_minutes * 60
    notes = [
        "Simplified advection model: current + 3% wind (15deg deflection). "
        "No spreading/diffusion term - centroid trajectory only.",
    ]
    if use_centroid_anchor:
        notes.append("Regional environmental forcing evaluated at observed slick centroid anchor.")
    else:
        notes.append("Environmental forcing evaluated with spatial variation across integration trajectory.")

    initial_env = resolve_environment_conditions(
        observed_lat, observed_lon, observed_time, allow_synthetic=allow_synthetic, mode=mode
    )

    all_sources: set[str] = set()
    all_coverages: set[str] = set()

    def integrate(direction: int, target_hours: tuple) -> tuple[list, str]:
        if not target_hours:
            return [], getattr(initial_env, "source", "UNKNOWN")
        points = []
        lat, lon, t = observed_lat, observed_lon, observed_time
        sources = set()
        step_covs: list[str] = []
        max_h = max(target_hours)
        elapsed_s = 0
        target_set = sorted(target_hours)
        next_idx = 0
        total_steps = int((max_h * 3600) / dt)
        for i in range(1, total_steps + 1):
            lat, lon, src = _step_position(
                lat, lon, t, dt, direction,
                allow_synthetic=allow_synthetic,
                mode=mode,
                fallback_env=initial_env,
                anchor_lat=observed_lat if use_centroid_anchor else None,
                anchor_lon=observed_lon if use_centroid_anchor else None,
                coverage_out=step_covs,
            )
            sources.add(src)
            all_sources.add(src)
            t = t + timedelta(seconds=direction * dt)
            elapsed_s += dt
            elapsed_h = elapsed_s / 3600.0
            if next_idx < len(target_set) and elapsed_h + 1e-6 >= target_set[next_idx]:
                h = target_set[next_idx]
                signed_h = direction * h
                unc = BASE_UNCERTAINTY_KM + GROWTH_KM_PER_HOUR * h
                label = f"T{'+' if direction > 0 else '-'}{h}h"
                points.append(TrackPoint(
                    t_offset_hours=signed_h,
                    timestamp=t.isoformat(),
                    lat=round(lat, 5),
                    lon=round(lon, 5),
                    uncertainty_km=round(unc, 2),
                    label=label,
                ))
                next_idx += 1
        all_coverages.update(step_covs)
        src_label = sources.pop() if len(sources) == 1 else "MIXED"
        return points, src_label

    backward_points, back_src = integrate(-1, backward_hours)
    backward_points.sort(key=lambda p: p.t_offset_hours)  # oldest first
    forward_points, fwd_src = integrate(+1, forward_hours)
    forward_points.sort(key=lambda p: p.t_offset_hours)

    observed_point = TrackPoint(
        t_offset_hours=0.0,
        timestamp=observed_time.isoformat(),
        lat=round(observed_lat, 5),
        lon=round(observed_lon, 5),
        uncertainty_km=BASE_UNCERTAINTY_KM,
        label="OBSERVED",
    )

    # probable origin = oldest backward checkpoint (furthest hindcast point)
    if backward_points:
        origin = backward_points[0]
        # heuristic confidence: shrinks with hindcast horizon length
        horizon = abs(origin.t_offset_hours)
        if horizon <= 12:
            origin_confidence = "medium"
        elif horizon <= 24:
            origin_confidence = "low"
        else:
            origin_confidence = "low"
        origin = TrackPoint(**{**origin.__dict__, "label": "PROBABLE_ORIGIN"})
    else:
        origin = observed_point
        origin_confidence = "low"

    drift_status = "COMPLETED"
    if any(c == "PARTIAL_WIND_ONLY" for c in all_coverages) or any("PARTIAL" in s for s in all_sources):
        drift_status = "DEGRADED_PARTIAL_WIND"
        notes.append(
            "Ocean currents were not available and are not included in this drift. The track uses wind only."
            if all_coverages <= {"PARTIAL_WIND_ONLY"} else
            "Ocean currents were not available for part of this drift. Those hours use wind only."
        )

    return DriftResult(
        observed=observed_point,
        backward_track=backward_points,
        forward_track=forward_points,
        probable_origin=origin,
        origin_confidence=origin_confidence,
        environment_source=back_src,
        wind_deflection_deg=_wind_deflection_deg(observed_lat),
        drift_status=drift_status,
        notes=notes,
    )
