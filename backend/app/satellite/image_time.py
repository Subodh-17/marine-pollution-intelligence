"""When a satellite image was taken, as naive UTC like every other time in the pipeline."""
from __future__ import annotations

import re
from datetime import datetime, timezone

_FULL_TIME = re.compile(r"\d{4}-?\d\d-?\d\d[T ]\d\d:?\d\d.*")
# Official Sentinel-1 names hold the start and stop time; other names may hold the date the file was made.
_SENTINEL_1 = re.compile(r"(?<![A-Z0-9])S1[A-D][_-].*?(?<!\d)(\d{8}T\d{6})(?!\d)", re.IGNORECASE)
# GDAL's standard item, and the one its Sentinel-1 reader writes. The TIFF DateTime tag is when the file was written.
_GDAL_ITEM = re.compile(r'name="(?:ACQUISITIONDATETIME|ACQUISITION_START_TIME)"[^>]*>([^<]{1,40})<')
_FIRST_RADAR_SATELLITE = datetime(1978, 1, 1, tzinfo=timezone.utc)


def parse_image_time(text: str) -> datetime | None:
    """A date and time (UTC unless it has an offset) at which a radar satellite can have taken an image."""
    text = text.strip().upper()
    if not _FULL_TIME.fullmatch(text):  # a date alone would silently mean midnight
        return None
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
    if not _FIRST_RADAR_SATELLITE <= when <= datetime.now(timezone.utc):
        return None
    return when.astimezone(timezone.utc).replace(tzinfo=None)


def time_from_name(name: str | None) -> datetime | None:
    match = _SENTINEL_1.search(name or "")
    return parse_image_time(match[1]) if match else None


def time_from_tiff(tf) -> datetime | None:
    tag = tf.pages[0].tags.get(42112)  # GDAL_METADATA
    match = _GDAL_ITEM.search(str(tag.value)) if tag is not None else None
    return parse_image_time(match[1]) if match else None
