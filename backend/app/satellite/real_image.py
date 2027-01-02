"""
Real satellite image adapter.

Accepts a user-provided GeoTIFF or PNG SAR-like image and produces the same
(2D float array, SceneGeoTransform) contract `app/investigation/orchestrator.py`
already uses for the synthetic demo scene, so `preprocessing.py`,
`detection.py`, and `characterization.py` run completely unchanged on real
input - no parallel pipeline.

FORMAT SUPPORT
--------------
- Single-band GeoTIFF/PNG -> used directly as the classical-detector input.
- Dual-band GeoTIFF (VV and VH, in either order) -> VV is used for the
  classical detector; both bands are exposed for the ML detector, which needs
  two real polarization channels (see app/ml/detector.py). Which band is which
  comes from the band names in the file, or else from the caller. It is never
  guessed: with the two mixed up, the model misses real slicks.

GEOREFERENCING
--------------
For GeoTIFF input, `app/satellite/geotiff_metadata.py` is tried FIRST: it
reads the embedded ModelPixelScaleTag/ModelTiepointTag (or
ModelTransformationTag) + GeoKeyDirectoryTag without a GDAL/rasterio
dependency (consistent with this project's Windows-compatibility stance -
see ARCHITECTURE.md). When those tags are present, describe a geographic
(lat/lon) or WGS 84 UTM CRS, and parse cleanly, the REAL embedded transform is used and
`geolocation_is_assumed=False` / `geolocation_source="embedded_geotiff_metadata"`.

If the file has no embedded geolocation, an unsupported projected CRS, or
corrupt geo tags (see geotiff_metadata.py for the exact cases), this falls
back to the pre-existing behavior: a caller-supplied approximate scene-center
lat/lon and pixel size are used to build a `SceneGeoTransform`, and the
response clearly labels this as an assumed/approximate scene location
(`geolocation_is_assumed=True` / `geolocation_source="assumed_center_coordinates"`),
never presented as if it were read from the file. Bring a file with
correctly-set --center-lat/--center-lon (via the API's query parameters) for
meaningful geometry in that case; the default center is only a placeholder.
PNG/JPEG input has no geo tags at all and always uses the assumed path.
"""
from __future__ import annotations

import math
import os
import re
import struct
import zlib
from dataclasses import dataclass, replace
from datetime import datetime

import numpy as np
from scipy import ndimage as ndi

from app.logging_config import get_logger
from app.config import get_settings
from app.satellite.synthetic import SceneGeoTransform
from app.satellite.utm import UtmGeoTransform
from app.satellite.geotiff_metadata import read_geotiff_metadata
from app.satellite.image_time import time_from_tiff

try:
    import tifffile
    TIFFFILE_AVAILABLE = True
except ImportError:  # pragma: no cover
    TIFFFILE_AVAILABLE = False

from PIL import Image

log = get_logger("satellite.real_image")


class UnsupportedImageFormat(Exception):
    pass


MAX_DECODED_BYTES = 150 * 1024 * 1024
_CHECK_CHUNK_BYTES = 8 * 1024 * 1024
_UNCOMPRESSED = 1
_DEFLATE = (8, 32946)
_INCOMPLETE = "The file is incomplete or damaged: part of the image is missing. Please upload it again."


def check_decoded_size(height: int, width: int, nbytes: int) -> None:
    max_dim = get_settings().max_image_dimension_px
    if height > max_dim or width > max_dim:
        raise UnsupportedImageFormat(
            f"Image dimensions {width}x{height}px exceed the maximum allowed {max_dim}x{max_dim}px."
        )
    if nbytes > MAX_DECODED_BYTES:
        raise UnsupportedImageFormat(
            f"Uncompressed image memory ({nbytes // (1024 * 1024)}MB) exceeds maximum safe limit of 150MB."
        )


def check_tiff(tf: "tifffile.TiffFile") -> None:
    """Refuses a TIFF that is incomplete or would decode to too much memory, before any pixel is decoded."""
    # Before anything that walks the whole page list, which a malformed file can make endless.
    max_pages = get_settings().max_image_dimension_px  # some writers store one page per row
    try:
        tf.pages[max_pages]
    except IndexError:
        pass
    else:
        raise UnsupportedImageFormat(f"The TIFF has too many pages (more than {max_pages}).")

    # tifffile only logs a broken page list and carries on with the pages it found.
    fh = tf.filehandle
    fh.seek(tf.pages.next_page_offset)
    link = fh.read(tf.tiff.offsetsize)
    if len(link) < tf.tiff.offsetsize or struct.unpack(tf.tiff.offsetformat, link)[0] != 0:
        raise UnsupportedImageFormat(_INCOMPLETE)

    series = tf.series[0]  # what tf.asarray() decodes
    shape = [n for n in series.shape if n != 1]
    if len(shape) == 3:
        channels_first = shape[0] <= 4 and shape[1] > 4 and shape[2] > 4
        height, width, channels = (shape[1], shape[2], shape[0]) if channels_first else shape
        if channels > 4:
            raise UnsupportedImageFormat(
                f"Unsupported raster band count ({channels}). Expected single-band, "
                "2-band dual-polarization, or 3/4-band RGB(A)."
            )
    elif len(shape) == 2:
        height, width = shape
    else:
        raise UnsupportedImageFormat(f"Unsupported image array shape {tuple(series.shape)}; expected 2D or 3D array.")
    check_decoded_size(height, width, series.nbytes)

    # Total work allowed: a file can point many blocks at the same data, so its own size says little.
    budget = 2 * MAX_DECODED_BYTES
    for page in series.pages:
        if page is None:
            raise UnsupportedImageFormat(_INCOMPLETE)
        keyframe = page.keyframe
        if keyframe.compression != _UNCOMPRESSED and keyframe.compression not in _DEFLATE:
            raise UnsupportedImageFormat("Unsupported TIFF compression. Save the file uncompressed or with Deflate.")
        # One strip or tile is decoded whole, even when the image covers only a corner of it.
        segment_bytes = math.prod(keyframe.chunks) * keyframe.dtype.itemsize
        check_decoded_size(0, 0, segment_bytes)
        segments = zip(page.dataoffsets, page.databytecounts)
        for _, (offset, count) in zip(range(math.prod(keyframe.chunked)), segments):
            if offset + count > fh.size:
                raise UnsupportedImageFormat(_INCOMPLETE)
            budget -= count
            if count and budget >= 0 and keyframe.compression in _DEFLATE:
                fh.seek(offset)
                limit = max(segment_bytes, 1024 * 1024)
                inflater, data, size = zlib.decompressobj(), fh.read(count), 0
                while data and size <= limit and not inflater.eof:  # in chunks, so that checking needs little memory
                    size += len(inflater.decompress(data, _CHECK_CHUNK_BYTES))
                    data = inflater.unconsumed_tail
                budget -= size
                if size > limit:
                    budget = -1
            if budget < 0:
                raise UnsupportedImageFormat(
                    "Uncompressed image memory exceeds maximum safe limit: "
                    "the file holds more data than its declared size."
                )


def _refuse_colour(rgb: np.ndarray) -> None:
    """Radar backscatter saved as RGB is grey, so clearly different channels mean a photo or a colour map."""
    lo, hi = np.percentile(rgb, [1, 99])
    threshold = 0.05 * float(hi - lo)
    if rgb.dtype == np.uint8:
        threshold = max(threshold, 8.0)  # JPEG/WebP rounding tints grey pixels by a few levels
    # More than 5% of the pixels, so a small coloured label on a grey scene is still accepted.
    if (rgb.max(axis=-1).astype(np.float64) - rgb.min(axis=-1) > threshold).mean() > 0.05:
        raise UnsupportedImageFormat(
            "This is a colour picture, not a radar image. Upload a greyscale SAR image, "
            "or a GeoTIFF with one band (VV) or two bands (VV and VH)."
        )


def _blank_missing(arr: np.ndarray, nodata: float | None) -> np.ndarray:
    """Replaces missing values in place with each band's median, so resizing cannot smear them into
    the sea around them. Returns where there was data (255) or not (0)."""
    has_data = np.zeros(arr.shape[:2], np.uint8)
    for row, ok_row in zip(arr, has_data):  # row by row: isclose() on a whole large scene needs about 1 GB
        ok = np.isfinite(row)
        if nodata is not None and math.isfinite(nodata):
            ok &= ~np.isclose(row, nodata)
        ok_row[ok if ok.ndim == 1 else ok.all(axis=-1)] = 255
    if has_data.all():
        return has_data
    step = max(1, max(has_data.shape) // 1024)
    sample = arr[::step, ::step][has_data[::step, ::step] > 0]
    if sample.size:
        typical = np.median(sample, axis=0).astype(arr.dtype)
        for row, ok_row in zip(arr, has_data):
            row[ok_row == 0] = typical
    return has_data


def _empty_border(arr: np.ndarray) -> np.ndarray:
    """Solid areas of exact zeros at the image edge: how Sentinel-1 products leave their unused border."""
    zero = arr == 0 if arr.ndim == 2 else (arr == 0).all(axis=-1)
    labels, _ = ndi.label(zero)
    sizes = np.bincount(labels.ravel())
    edge = np.unique(np.concatenate([labels[0], labels[-1], labels[:, 0], labels[:, -1]]))
    return np.isin(labels, [i for i in edge if i and sizes[i] >= 0.001 * labels.size])


def _fill_with_typical_sea(arr: np.ndarray, missing: np.ndarray) -> None:
    """Fills missing areas in place with values drawn from the middle half of the scene's own brightness.

    The detectors need a complete rectangle; anything flat or dark there would itself look like a slick."""
    values = arr[~missing]
    first_band = values if values.ndim == 1 else values[:, 0]
    lo, hi = np.percentile(first_band, [25, 75])
    typical = values[(first_band >= lo) & (first_band <= hi)]
    arr[missing] = typical[np.random.default_rng(0).integers(0, len(typical), int(missing.sum()))]


# Version tag for the exact normalization `_normalize_band` below implements.
# Bump this any time the normalization formula changes. Both the dataset
# preparation pipeline (app/ml/dataset.py) and the training pipeline
# (app/ml/train.py) import `_normalize_band` directly from this module
# (rather than re-implementing it) specifically so training-time and
# inference-time preprocessing can never silently drift apart - this exact
# string is what `app/ml/detector.py` reports as `preprocessing_version` in
# every ML inference response, so a mismatch between how a checkpoint was
# trained and how inference normalizes its input is always visible rather
# than silently wrong.
PREPROCESSING_VERSION = "sar_percentile_1_99_minmax_v1"


@dataclass
class RealSceneLoadResult:
    image: np.ndarray            # single-band float32 [0,1]-ish, for the classical detector
    geotransform: SceneGeoTransform | UtmGeoTransform
    is_dual_pol: bool
    vv: np.ndarray | None        # present only if is_dual_pol
    vh: np.ndarray | None        # present only if is_dual_pol
    geolocation_is_assumed: bool  # True if no embedded geolocation was found and a default/caller value was used
    original_shape: tuple
    geolocation_source: str = "assumed_center_coordinates"  # "embedded_geotiff_metadata" | "assumed_center_coordinates"
    geotiff_metadata: dict | None = None  # raw GeoTiffMetadata.to_dict(), when a GeoTIFF was inspected at all
    is_flat_scene: bool = False  # True if input is 8-bit image with negligible dynamic range (<20 DN), characteristic of clean open ocean
    analysed_mask: np.ndarray | None = None  # False where the scene has no data, or borders such an area; None if complete
    acquired_at: datetime | None = None  # when the image was taken (UTC), if the file's metadata says so
    raw_dynamic_range: float | None = None  # raw P99 - P01 dynamic range (DN) before normalization
    file_channel_order: str | None = None  # "VV,VH" or "VH,VV" when the file names its two channels

    @property
    def width_km(self) -> float:
        """Longest side of the scene. Without a position in the file, pixels are taken as 10 m, the Sentinel-1 standard."""
        if self.geolocation_is_assumed:
            return max(self.original_shape[:2]) * 10 / 1000
        return max(side * size for side, size in zip(self.image.shape, self.geotransform.pixel_size_m())) / 1000


def _normalize_band(band: np.ndarray, missing: np.ndarray | None = None) -> np.ndarray:
    """Per-image, percentile-robust min-max normalization to [0, 1].

    This is also what feeds the optional ML detector's VV/VH inputs
    (`app/ml/detector.py::MLDetectorEngine.detect`) - kept as per-image
    adaptive normalization (not a fixed global/dB range) deliberately, so it
    stays the same general kind of normalization the ML prototype's training
    data used. See MODEL_CARD.md §6 / app/ml/README_ML_STATUS.md for the
    full history of this consistency check.
    """
    band = np.asarray(band)
    if band.size == 0:
        return np.zeros_like(band, dtype=np.float32)
    lo, hi = np.percentile(band if missing is None else band[~missing], [1, 99])
    if hi <= lo:
        return np.zeros_like(band, dtype=np.float32)
    denom = np.float32(hi - lo)
    if denom <= 0.0:
        return np.zeros_like(band, dtype=np.float32)
    out = np.empty(band.shape, dtype=np.float32)
    lo_f = np.float32(lo)
    np.subtract(band, lo_f, out=out, casting="unsafe")
    np.divide(out, denom, out=out)
    np.clip(out, 0.0, 1.0, out=out)
    return out


# Public alias - app/ml/dataset.py and app/ml/train.py import this name
# (rather than the underscored one) to make the "same normalization as
# inference, on purpose" dependency explicit and importable without a lint
# complaint about reaching into a "private" function.
normalize_sar_band = _normalize_band


_CHANNEL_ORDERS = ("VV,VH", "VH,VV")
# How GDAL (and rasterio, Earth Engine) writes a band's position and name into a TIFF.
_GDAL_BAND = re.compile(r'<Item name="DESCRIPTION" sample="(\d+)"[^<>]*>([^<]*)<')


def _channel_polarisations(tf) -> list[set[str]]:
    """What the file's own names call its first two channels, e.g. [{"VH"}, {"VV"}]; an empty set if they do not say."""
    gdal, snap = (str(tag.value) if (tag := tf.pages[0].tags.get(code)) is not None else "" for code in (42112, 65000))
    names = dict(_GDAL_BAND.findall(gdal[:200_000]))
    # SNAP's tag runs to megabytes; the bands come near the start. It also lists and numbers virtual and
    # filter bands, which it leaves out of the file, so BAND_INDEX is not the channel.
    bands = [b.partition("</Spectral_Band_Info>")[0] for b in snap[:200_000].split("<Spectral_Band_Info>")[1:]]
    bands = [b for b in bands if "<VIRTUAL_BAND>true" not in b and "<Filter_Band_Info" not in b]
    if len(bands) != 2:
        bands = ["", ""]
    texts = [" ".join([names.get(str(i), ""), *re.findall(r"<BAND_NAME>([^<]*)<", b)]) for i, b in enumerate(bands)]
    return [set(re.findall(r"(?<![A-Z])[VH][VH](?![A-Z])", text.upper())) for text in texts]


def load_real_scene(
    path: str,
    center_lat: float = 19.05,
    center_lon: float = 71.20,
    pixel_size_m: float = 40.0,
    channel_order: str | None = None,
) -> RealSceneLoadResult:
    """
    Loads a user-uploaded SAR-like image for the real (non-synthetic)
    investigation pipeline.

    Supports GeoTIFF (.tif, .tiff, .geotiff) and standard images (.png, .jpg, .jpeg, .webp).
    Includes automatic shape normalization (handling both channels-first and channels-last arrays),
    multi-reader fallback between tifffile and PIL, and adaptive downsampling for images exceeding
    1024px to ensure fast, sub-second execution without memory exhaustion.

    `channel_order` ("VV,VH" or "VH,VV") is used for a two-channel file that does not name its channels.
    """
    ext = os.path.splitext(path)[1].lower()
    geolocation_is_assumed = True
    geotiff_meta_dict: dict | None = None
    real_geo = None
    arr = None
    max_target_dim = 1024
    scale = 1.0
    is_flat_scene = False
    raw_dynamic_range: float | None = None
    acquired_at: datetime | None = None
    missing: np.ndarray | None = None
    analysed_mask: np.ndarray | None = None
    file_channel_order: str | None = None
    named: list[set[str]] = [set(), set()]

    if ext in (".tif", ".tiff", ".geotiff"):
        if not TIFFFILE_AVAILABLE:
            raise UnsupportedImageFormat("tifffile is required to read GeoTIFF input but is not installed.")
        with tifffile.TiffFile(path) as tf:
            check_tiff(tf)
            real_geo = read_geotiff_metadata(tf)
            geotiff_meta_dict = real_geo.to_dict()
            acquired_at = time_from_tiff(tf)
            named = _channel_polarisations(tf)
            if real_geo.available:
                geolocation_is_assumed = False

            nodata_val = None
            tag = tf.pages[0].tags.get(42113) or tf.pages[0].tags.get("GDAL_NODATA")
            if tag is not None:
                try:
                    nodata_val = float(tag.value)
                except (ValueError, TypeError) as exc:
                    log.warning("the image's no-data value is not a number and is ignored (%s)", type(exc).__name__)

            try:
                arr = tf.asarray()
            except Exception as e:
                raise UnsupportedImageFormat(f"Failed to decode TIFF raster data: {e}")

        if arr is None or arr.size == 0:
            raise UnsupportedImageFormat("Uploaded image file is empty or unreadable.")

        arr = np.squeeze(arr)
        if arr.ndim == 3:
            if arr.shape[0] <= 4 and arr.shape[1] > 4 and arr.shape[2] > 4:
                arr = np.transpose(arr, (1, 2, 0))
        elif arr.ndim > 3:
            while arr.ndim > 3 and arr.shape[0] == 1:
                arr = arr[0]
            if arr.ndim == 3 and arr.shape[0] <= 4 and arr.shape[1] > 4 and arr.shape[2] > 4:
                arr = np.transpose(arr, (1, 2, 0))

        if arr.ndim not in (2, 3):
            raise UnsupportedImageFormat(f"Unsupported image array shape {arr.shape}; expected 2D or 3D array.")

        if arr.ndim == 3 and arr.shape[-1] > 4:
            raise UnsupportedImageFormat(
                f"Unsupported raster band count ({arr.shape[-1]}). Expected single-band (SAR amplitude), "
                f"2-band dual-polarization (VV+VH), or standard 3/4-band RGB(A)."
            )

        original_shape = arr.shape
        h, w = arr.shape[:2]

        has_data = _blank_missing(arr, nodata_val)

        if np.iscomplexobj(arr):
            arr = np.abs(arr).astype(np.float32)

        if max(h, w) > max_target_dim:
            scale = max_target_dim / float(max(h, w))
            new_w = max(16, int(round(w * scale)))
            new_h = max(16, int(round(h * scale)))

            if arr.ndim == 2:
                if arr.dtype == np.float64:
                    arr = arr.astype(np.float32)
                try:
                    im = Image.fromarray(arr)
                except Exception:
                    im = Image.fromarray(arr.astype(np.float32))
                arr = np.array(im.resize((new_w, new_h), resample=Image.Resampling.BILINEAR))
            elif arr.ndim == 3:
                channels = []
                for c in range(arr.shape[-1]):
                    band = arr[..., c]
                    if band.dtype == np.float64:
                        band = band.astype(np.float32)
                    try:
                        im = Image.fromarray(band)
                    except Exception:
                        im = Image.fromarray(band.astype(np.float32))
                    channels.append(np.array(im.resize((new_w, new_h), resample=Image.Resampling.BILINEAR)))
                arr = np.stack(channels, axis=-1)
            has_data = np.array(Image.fromarray(has_data).resize((new_w, new_h), resample=Image.Resampling.BILINEAR))

        missing = has_data < 128
        # 8-bit pictures are stretched, so there 0 can be an ordinary dark value, even the slick itself.
        if nodata_val is None and arr.dtype != np.uint8:
            missing |= _empty_border(arr)
        # Beyond this the model changed its verdict on a real oil scene.
        if missing.mean() > 0.5:
            raise UnsupportedImageFormat("More than half of the image has no data. Crop it to the area with data and upload it again.")
        if missing.any():
            _fill_with_typical_sea(arr, missing)
            # Single missing pixels are simply filled in. Around larger gaps, 4 px covers the speckle filter's reach.
            gaps = ndi.binary_dilation(ndi.binary_opening(missing, np.ones((3, 3))), iterations=4)
            analysed_mask = ~gaps if gaps.any() else None
        else:
            missing = None

        if arr.ndim == 3 and arr.shape[-1] >= 3:
            _refuse_colour(arr[..., :3])
        arr = np.nan_to_num(arr.astype(np.float32), nan=0.0, posinf=0.0, neginf=0.0)

    elif ext in (".png", ".jpg", ".jpeg", ".webp"):
        is_8bit_mode = False
        try:
            with Image.open(path) as img:
                orig_w, orig_h = img.size
                is_8bit_mode = img.mode not in ("I", "I;16", "F")
                if img.mode in ("L", "I", "I;16", "F"):
                    original_shape = (orig_h, orig_w)
                else:
                    original_shape = (orig_h, orig_w, len(img.getbands()))

                if max(orig_h, orig_w) > max_target_dim:
                    scale = max_target_dim / float(max(orig_h, orig_w))
                    new_w = max(16, int(round(orig_w * scale)))
                    new_h = max(16, int(round(orig_h * scale)))
                    img = img.resize((new_w, new_h), resample=Image.Resampling.BILINEAR)

                if img.mode in ("L", "I", "I;16", "F"):
                    arr = np.array(img, dtype=np.float32)
                elif img.mode in ("RGB", "RGBA", "RGBX", "P", "PA", "CMYK", "YCbCr"):
                    rgb = np.asarray(img.convert("RGB"))
                    _refuse_colour(rgb)
                    arr = rgb.astype(np.float32)
                else:
                    arr = np.array(img.convert("F"), dtype=np.float32)
        except UnsupportedImageFormat:
            raise
        except Exception as e:
            raise UnsupportedImageFormat(f"Failed to read image file: {e}")

        if arr is None or arr.size == 0:
            raise UnsupportedImageFormat("Uploaded image file is empty or unreadable.")
        arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)

        # Check raw 8-bit dynamic range before percentile stretching
        if is_8bit_mode and arr.size > 0 and float(arr.min()) >= 0.0 and float(arr.max()) <= 255.0:
            p01, p99 = np.percentile(arr, [1, 99])
            raw_dynamic_range = float(p99 - p01)
            if raw_dynamic_range < 20.0:
                is_flat_scene = True

    else:
        raise UnsupportedImageFormat(f"Unsupported file extension '{ext}'. Supported: .tif, .tiff, .geotiff, .png, .jpg, .jpeg, .webp")

    is_dual_pol = False
    vv = vh = None

    if arr.ndim == 3:
        channels = arr.shape[-1]
        if channels == 2:
            fits = [o for o in _CHANNEL_ORDERS if all(n <= {pol} for n, pol in zip(named, o.split(",")))]
            if not fits:
                raise UnsupportedImageFormat(
                    "The channel names in this file do not describe one VV and one VH channel. "
                    "Only VV and VH images can be analysed."
                )
            if all(named):
                file_channel_order = fits[0]
            order = file_channel_order or channel_order
            if order is None:
                raise UnsupportedImageFormat(
                    "This file has two channels but does not say which is VV and which is VH. "
                    "Choose the channel order (VV,VH or VH,VV) and upload it again."
                )
            if order not in fits:
                raise UnsupportedImageFormat(
                    f"The entered channel order ({order}) does not match the channel names in the file. "
                    "Check the order and upload it again."
                )
            is_dual_pol = True
            vv_raw, vh_raw = (arr[..., i] for i in ((0, 1) if order == "VV,VH" else (1, 0)))
            vv = _normalize_band(vv_raw, missing)
            vh = _normalize_band(vh_raw, missing)
            single_band = vv
        elif channels in (3, 4):
            single_band = _normalize_band(arr[..., :3].mean(axis=-1), missing)
        else:
            raise UnsupportedImageFormat(f"Unsupported raster band count ({channels}). Expected single-band, 2-band dual-pol, or 3/4-band RGB(A).")
    elif arr.ndim == 2:
        single_band = _normalize_band(arr, missing)
    else:
        raise UnsupportedImageFormat(f"Unsupported image array shape {arr.shape}; expected 2D or 3D array.")

    height, width = single_band.shape[:2]
    orig_h, orig_w = original_shape[:2]
    scale_y = height / float(orig_h)
    scale_x = width / float(orig_w)

    if real_geo is not None and real_geo.utm is not None:
        gt = replace(real_geo.utm, pixel_m_x=real_geo.utm.pixel_m_x / scale_x, pixel_m_y=real_geo.utm.pixel_m_y / scale_y)
        geolocation_source = "embedded_geotiff_metadata"
    elif real_geo is not None and real_geo.available:
        real_geo.pixel_size_deg_lat = real_geo.pixel_size_deg_lat / scale_y
        real_geo.pixel_size_deg_lon = real_geo.pixel_size_deg_lon / scale_x
        gt = SceneGeoTransform(
            origin_lat=real_geo.origin_lat,
            origin_lon=real_geo.origin_lon,
            pixel_size_deg_lat=real_geo.pixel_size_deg_lat,
            pixel_size_deg_lon=real_geo.pixel_size_deg_lon,
        )
        geolocation_source = "embedded_geotiff_metadata"
    else:
        deg_lat_per_px = (-pixel_size_m / 111_320.0) / scale_y
        deg_lon_per_px = (pixel_size_m / (111_320.0 * np.cos(np.deg2rad(center_lat)))) / scale_x
        gt = SceneGeoTransform(
            origin_lat=center_lat - (height / 2.0) * deg_lat_per_px,
            origin_lon=center_lon - (width / 2.0) * deg_lon_per_px,
            pixel_size_deg_lat=deg_lat_per_px,
            pixel_size_deg_lon=deg_lon_per_px,
        )
        geolocation_source = "assumed_center_coordinates"

    return RealSceneLoadResult(
        image=single_band,
        geotransform=gt,
        is_dual_pol=is_dual_pol,
        vv=vv,
        vh=vh,
        geolocation_is_assumed=geolocation_is_assumed,
        original_shape=original_shape,
        geolocation_source=geolocation_source,
        geotiff_metadata=geotiff_meta_dict,
        acquired_at=acquired_at,
        is_flat_scene=is_flat_scene,
        analysed_mask=analysed_mask,
        raw_dynamic_range=raw_dynamic_range,
        file_channel_order=file_channel_order,
    )
