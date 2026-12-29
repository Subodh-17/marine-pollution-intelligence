"""
Internal normalized AIS record schema.

Every AIS source adapter (MarineCadastre CSV, generic CSV/Parquet, synthetic
demo generator) converts its native format into this one representation so
all downstream processing (filtering, trajectory reconstruction, behaviour
analysis, scoring) is source-agnostic.

Field reference (aligned to the MarineCadastre AIS field set named in the
project specification: MMSI, Timestamp, Latitude, Longitude, SOG, COG,
Heading, Vessel Name, Vessel Type, IMO).
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import datetime
from typing import Optional


@dataclass
class AISRecord:
    mmsi: str
    timestamp: datetime
    lat: float
    lon: float
    sog: Optional[float] = None       # speed over ground, knots
    cog: Optional[float] = None       # course over ground, degrees
    heading: Optional[float] = None   # degrees
    vessel_name: Optional[str] = None
    vessel_type: Optional[str] = None
    imo: Optional[str] = None
    call_sign: Optional[str] = None
    status: Optional[str] = None
    source: str = "UNKNOWN"

    def __post_init__(self):
        # AIS sends 102.3 kn, 360 deg and heading 511 for "not available"; kept as numbers they look like real movements.
        if self.sog is not None and not 0 <= self.sog < 102.3:
            self.sog = None
        if self.cog is not None and not 0 <= self.cog < 360:
            self.cog = None
        if self.heading is not None and not 0 <= self.heading < 360:
            self.heading = None

    def to_dict(self):
        d = asdict(self)
        d["timestamp"] = self.timestamp.isoformat()
        return d


REQUIRED_FIELDS = ("mmsi", "timestamp", "lat", "lon")
