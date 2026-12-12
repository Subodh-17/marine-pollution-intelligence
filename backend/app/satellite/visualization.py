"""Render SAR arrays / detection overlays to base64 PNGs for API responses.

Uses Pillow (PIL) instead of matplotlib so that no matplotlib native extension
(in particular _image.pyd) is imported at backend startup.  Pillow is already
a hard dependency (requirements.txt) and its wheel ships with no blocked native
extensions on Windows.  The output format - "data:image/png;base64,..." - is
identical to the previous implementation; no API schema changes.
"""
from __future__ import annotations

import base64
import io

import numpy as np
from PIL import Image


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _float_to_uint8(arr: np.ndarray) -> np.ndarray:
    """Clip a float array assumed to be in [0, 1] and convert to uint8."""
    return (np.clip(arr, 0.0, 1.0) * 255).astype(np.uint8)


def _image_to_png_bytes(img: Image.Image) -> bytes:
    """Encode a PIL Image as raw PNG bytes."""
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _png_to_base64(img: Image.Image) -> str:
    """Encode a PIL Image as a data-URI PNG string."""
    return "data:image/png;base64," + base64.b64encode(_image_to_png_bytes(img)).decode("ascii")


def _build_detection_overlay_image(image: np.ndarray, mask: np.ndarray) -> Image.Image:
    base_rgba = Image.fromarray(_float_to_uint8(image), mode="L").convert("RGBA")
    overlay_arr = np.zeros((*mask.shape, 4), dtype=np.uint8)
    overlay_arr[mask] = [255, 0, 0, 115]  # R, G, B, A
    overlay = Image.fromarray(overlay_arr, mode="RGBA")
    return Image.alpha_composite(base_rgba, overlay)


# ---------------------------------------------------------------------------
# Public API (existing base64 signatures preserved + raw PNG byte helpers)
# ---------------------------------------------------------------------------

def render_grayscale_bytes(image: np.ndarray) -> bytes:
    """Render a float [0,1] 2-D SAR array as raw PNG bytes."""
    img = Image.fromarray(_float_to_uint8(image), mode="L")
    return _image_to_png_bytes(img)


def render_detection_overlay_bytes(image: np.ndarray, mask: np.ndarray) -> bytes:
    """Render a grayscale base image with a semi-transparent red overlay as raw PNG bytes."""
    return _image_to_png_bytes(_build_detection_overlay_image(image, mask))


def render_grayscale(image: np.ndarray) -> str:
    """Render a float [0,1] 2-D SAR array as a grayscale PNG data-URI."""
    img = Image.fromarray(_float_to_uint8(image), mode="L")
    return _png_to_base64(img)


def render_detection_overlay(image: np.ndarray, mask: np.ndarray) -> str:
    """Render a grayscale base image with a semi-transparent red overlay
    where *mask* is True.  Equivalent to matplotlib's 0.45-alpha red imshow
    overlay used in the previous implementation.
    """
    return _png_to_base64(_build_detection_overlay_image(image, mask))


def render_mask(mask: np.ndarray) -> str:
    """Render a boolean or float mask as a grayscale PNG data-URI."""
    arr = mask.astype(np.float32) if mask.dtype == bool else mask.astype(np.float32)
    img = Image.fromarray(_float_to_uint8(arr), mode="L")
    return _png_to_base64(img)
