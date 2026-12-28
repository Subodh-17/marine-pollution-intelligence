"""
AIS source adapters - the AIS normalization layer required by the spec:
"different CSV/real/synthetic formats can be converted into one internal
representation" (AISRecord).

Adapters implemented:
  - MarineCadastreAISAdapter: reads the canonical MarineCadastre AIS CSV
    column layout (MMSI, BaseDateTime, LAT, LON, SOG, COG, Heading,
    VesselName, VesselType, IMO, CallSign, Status, ...) - this is the
    reference format named in the SIH problem statement
    (https://marinecadastre.gov/accessais/).
  - GenericCSVAISAdapter: best-effort column-alias matching for arbitrary
    CSV exports that use different header names for the same fields.
  - SyntheticAISAdapter: deterministic offline demo fleet (see
    app/demo/scenario.py for the actual scenario definition) used when no
    real MarineCadastre extract is supplied - this satisfies the mandatory
    "Synthetic Demonstration Mode" (spec Section 20).

Real MarineCadastre bulk downloads were not fetched at runtime because this
sandboxed environment's network egress does not include marinecadastre.gov;
this adapter is written against the documented/published MarineCadastre AIS
CSV schema so a real extract can be dropped into
`backend/data/sample_ais/` and read with zero code changes.
"""
from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from app.ais.pipeline import SlickPath
from app.ais.schema import AISRecord

# shortcut: a larger set would fill a small server's memory, thin out each ship's track if real files reach this.
MAX_SHIP_POSITIONS = 30_000
# Hard cap on total CSV rows scanned so an out-of-area or malformed file cannot exhaust CPU/timeout.
MAX_CSV_ROWS_SCANNED = 250_000


class _CSVRowLimitExceeded(ValueError):
    pass

# common alias table for generic / unknown CSV sources
_ALIASES = {
    "mmsi": ["mmsi", "MMSI"],
    "timestamp": ["basedatetime", "BaseDateTime", "timestamp", "Timestamp", "datetime", "DateTime", "time", "Time"],
    "lat": ["lat", "LAT", "latitude", "Latitude"],
    "lon": ["lon", "LON", "long", "longitude", "Longitude"],
    "sog": ["sog", "SOG", "speed", "Speed"],
    "cog": ["cog", "COG", "course", "Course"],
    "heading": ["heading", "Heading"],
    "vessel_name": ["vesselname", "VesselName", "name", "Name"],
    "vessel_type": ["vesseltype", "VesselType", "type", "Type"],
    "imo": ["imo", "IMO"],
    "call_sign": ["callsign", "CallSign"],
    "status": ["status", "Status"],
}


def _build_column_map(fieldnames: list[str]) -> dict:
    # NOAA renamed its columns in 2025: BaseDateTime became base_date_time, VesselName became vessel_name.
    lower_map = {fn.lower().replace("_", ""): fn for fn in fieldnames}
    resolved = {}
    for target, aliases in _ALIASES.items():
        for alias in aliases:
            if alias.lower() in lower_map:
                resolved[target] = lower_map[alias.lower()]
                break
    return resolved


def _parse_timestamp(raw: str) -> datetime | None:
    if not raw:
        return None
    raw = raw.strip()
    if ":" not in raw:
        return None  # a date alone does not say when the ship was there
    fmts = (
        "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f", "%m/%d/%Y %H:%M:%S",
    )
    for fmt in fmts:
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    try:
        when = datetime.fromisoformat(raw.replace("Z", ""))
    except ValueError:
        return None
    return when.astimezone(timezone.utc).replace(tzinfo=None) if when.tzinfo else when


def _safe_float(raw) -> float | None:
    try:
        if raw in (None, "", "N/A"):
            return None
        value = float(raw)
        return value if math.isfinite(value) else None
    except (ValueError, TypeError):
        return None


class MarineCadastreAISAdapter:
    """Reads the canonical MarineCadastre AIS CSV export format."""

    source_tag = "MARINECADASTRE_AIS"

    def read(self, path: str | Path) -> list[AISRecord]:
        return list(_read_csv_generic(path, self.source_tag, max_rows_scanned=MAX_CSV_ROWS_SCANNED))


class GenericCSVAISAdapter:
    """Best-effort reader for CSV exports with non-standard headers."""

    source_tag = "GENERIC_CSV_AIS"

    def read(self, path: str | Path) -> list[AISRecord]:
        return list(_read_csv_generic(path, self.source_tag, max_rows_scanned=MAX_CSV_ROWS_SCANNED))


def _read_csv_generic(path: str | Path, source_tag: str, *, max_rows_scanned: int | None = None) -> Iterable[AISRecord]:
    # utf-8-sig: Excel starts its CSV files with a marker that would otherwise hide the first column.
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
        reader = csv.DictReader(f)
        colmap = _build_column_map(reader.fieldnames or [])
        missing = [k for k in ("mmsi", "timestamp", "lat", "lon") if k not in colmap]
        if missing:
            # Deliberately does not include the filesystem path in this
            # message: it propagates as-is up through run_investigation()
            # into a client-facing HTTP 400 (see app/main.py) and also into
            # a background job's `job.error` (see app/persistence/jobs.py),
            # and `path` here is always the server's internal
            # randomly-named temp file (see save_upload_with_size_limit_async),
            # never the user's original filename - showing it would leak
            # internal server layout for no benefit to the caller. The
            # headers actually found ARE useful to the caller (helps them
            # spot their own typo), so those are kept.
            raise ValueError(
                f"The AIS CSV is missing required columns for: {missing}. "
                f"Columns found in the file: {reader.fieldnames or []}"
            )
        for rows_scanned, row in enumerate(reader, start=1):
            if max_rows_scanned is not None and rows_scanned > max_rows_scanned:
                raise _CSVRowLimitExceeded(
                    f"has more than {max_rows_scanned:,} rows to scan. Upload a smaller file covering only the relevant place and time."
                )
            ts = _parse_timestamp(row.get(colmap["timestamp"], ""))
            lat = _safe_float(row.get(colmap["lat"]))
            lon = _safe_float(row.get(colmap["lon"]))
            mmsi = (row.get(colmap["mmsi"]) or "").strip()
            if not (ts and lat is not None and lon is not None and mmsi):
                continue
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                continue
            yield AISRecord(
                mmsi=mmsi,
                timestamp=ts,
                lat=lat,
                lon=lon,
                sog=_safe_float(row.get(colmap.get("sog", ""), None)),
                cog=_safe_float(row.get(colmap.get("cog", ""), None)),
                heading=_safe_float(row.get(colmap.get("heading", ""), None)),
                vessel_name=row.get(colmap.get("vessel_name", ""), None),
                vessel_type=row.get(colmap.get("vessel_type", ""), None),
                imo=row.get(colmap.get("imo", ""), None),
                call_sign=row.get(colmap.get("call_sign", ""), None),
                status=row.get(colmap.get("status", ""), None),
                source=source_tag,
            )


def check_ship_file(path: str | Path) -> None:
    """Raises ValueError when the file cannot be read as a table of ship positions."""
    try:
        next(iter(_read_csv_generic(path, GenericCSVAISAdapter.source_tag, max_rows_scanned=MAX_CSV_ROWS_SCANNED)), None)
    except _CSVRowLimitExceeded as e:
        raise ValueError(f"The AIS CSV {e}") from None
    except csv.Error as e:
        raise ValueError(f"The AIS CSV could not be read: {e}") from None


@dataclass
class ShipFile:
    """What the ships that came near a slick's path sent in the investigated period, or why there are none."""
    records: list[AISRecord]  # their positions far from the slick too, so that these are not taken for silence
    not_covered: str | None
    total: int
    near_at_other_times: int  # positions near the slick but outside the period


def read_ship_file(path: str | Path, slick: SlickPath, radius_km: float, window_hours: float) -> ShipFile:
    """Reads the file line by line and keeps only what can be compared. Never puts a ship's name in the reason."""
    start, end = slick.start - timedelta(hours=window_hours), slick.end
    records: list[AISRecord] = []
    ships: set[str] = set()
    total = near_at_other_times = 0
    nearest_km = nearest_hours = float("inf")
    not_covered = None

    def rows():
        return _read_csv_generic(path, GenericCSVAISAdapter.source_tag, max_rows_scanned=MAX_CSV_ROWS_SCANNED)

    try:
        for r in rows():
            total += 1
            km = slick.distance_km(r)
            nearest_km = min(nearest_km, km)
            if not slick.is_near(r, radius_km):
                continue
            outside = max((start - r.timestamp).total_seconds(), (r.timestamp - end).total_seconds()) / 3600
            nearest_hours = min(nearest_hours, outside)
            if outside > 0:
                near_at_other_times += 1
            else:
                ships.add(r.mmsi)
        # Which ships came near is only known at the end of the file, so their whole tracks need a second reading.
        for r in rows() if ships else ():
            if r.mmsi not in ships or not start <= r.timestamp <= end:
                continue
            records.append(r)
            if len(records) > MAX_SHIP_POSITIONS:
                not_covered = "has too many positions near this place and time. Upload a file for a shorter period, or with fewer positions per ship."
                break
    except _CSVRowLimitExceeded as exc:
        not_covered = str(exc)
    except (ValueError, csv.Error):
        not_covered = "could not be read to the end."
    if not_covered is None and not records:
        if not total:
            not_covered = "has no usable positions. Each needs an MMSI, a date with a time (UTC), a latitude and a longitude."
        elif not near_at_other_times:
            not_covered = (f"does not cover this place: its nearest position is {nearest_km:,.0f} km from the slick's "
                           f"estimated position, and the search radius is {radius_km:.0f} km (or the slick's position range where wider).")
        else:
            not_covered = (f"does not cover this time: its nearest position is {nearest_hours:,.1f} hours outside "
                           f"{start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} UTC, when the oil was probably released.")
    if not_covered:
        return ShipFile([], f"Your ship file {not_covered} No ships were compared, which does not mean that no ship was there.", total, near_at_other_times)
    return ShipFile(records, None, total, near_at_other_times)
