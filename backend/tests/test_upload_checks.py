"""Uploads that are not a complete, reasonably sized radar image must be refused, never analysed:
colour pictures, files cut short, and small files that expand to a huge amount of memory."""
from __future__ import annotations

import io
import os
import struct
import tracemalloc
import zlib

import numpy as np
import pytest
import tifffile
from fastapi.testclient import TestClient
from PIL import Image

from app.main import app
from app.satellite.real_image import UnsupportedImageFormat, load_real_scene

SCENE = os.path.join(os.path.dirname(__file__), "..", "data", "sample_sar", "demo_oil_scene_03.tif")
MB = 2 ** 20


@pytest.fixture
def client():
    return TestClient(app)


def _upload(client, name, data, **params):
    return client.post("/api/satellite/upload", params=params, files={"file": (name, data, "application/octet-stream")})


def _tiff(arr, **kwargs):
    buf = io.BytesIO()
    tifffile.imwrite(buf, arr, **{"photometric": "minisblack", **kwargs})
    return buf.getvalue()


def _picture(mode, fmt, rgb=(90, 120, 170), grey=False):
    """A plain background with a dark ellipse, which the classical detector calls oil."""
    yy, xx = np.mgrid[:300, :300]
    noise = np.random.default_rng(0).normal(0, 6, (300, 300, 1 if grey else 3))
    im = np.broadcast_to((120,) * 3 if grey else rgb, (300, 300, 3)) + noise
    im[((xx - 150) / 110) ** 2 + ((yy - 160) / 16) ** 2 < 1] = 28
    buf = io.BytesIO()
    Image.fromarray(im.clip(0, 255).astype("uint8")).convert(mode).save(buf, format=fmt)
    return buf.getvalue()


# --- colour pictures -------------------------------------------------------------------------

@pytest.mark.parametrize("name,data", [
    ("photo.png", _picture("RGB", "PNG")),
    ("photo.jpg", _picture("RGB", "JPEG")),
    ("photo.webp", _picture("RGB", "WEBP")),
    ("alpha.png", _picture("RGBA", "PNG")),
    ("palette.png", _picture("P", "PNG")),
    ("cmyk.jpg", _picture("CMYK", "JPEG")),
    ("dark.png", _picture("RGB", "PNG", rgb=(30, 45, 60))),
    ("photo.tif", _tiff(np.asarray(Image.open(io.BytesIO(_picture("RGB", "PNG")))), photometric="rgb")),
], ids=lambda v: v if isinstance(v, str) else "")
def test_colour_pictures_are_refused(client, name, data):
    r = _upload(client, name, data)
    assert r.status_code == 422
    assert "colour" in r.json()["detail"]


@pytest.mark.parametrize("name,data", [
    ("grey.png", _picture("L", "PNG", grey=True)),
    ("grey_as_rgb.png", _picture("RGB", "PNG", grey=True)),
    ("grey_as_rgb.jpg", _picture("RGB", "JPEG", grey=True)),
    ("grey_as_rgba.png", _picture("RGBA", "PNG", grey=True)),
    ("grey_as_rgb.webp", _picture("RGB", "WEBP", grey=True)),
    ("grey_palette.png", _picture("P", "PNG", grey=True)),
    ("grey_with_alpha.png", _picture("LA", "PNG", grey=True)),
], ids=lambda v: v if isinstance(v, str) else "")
def test_greyscale_scenes_are_still_accepted(client, name, data):
    assert _upload(client, name, data).status_code == 200


def test_colour_tiff_with_missing_values_is_refused(tmp_path):
    rgb = np.asarray(Image.open(io.BytesIO(_picture("RGB", "PNG")))).astype("float32")
    rgb[:5] = np.nan
    path = tmp_path / "photo.tif"
    path.write_bytes(_tiff(rgb, photometric="rgb"))
    with pytest.raises(UnsupportedImageFormat, match="colour"):
        load_real_scene(str(path))


def test_small_coloured_annotation_on_a_grey_scene_is_accepted(client):
    im = np.array(Image.open(io.BytesIO(_picture("RGB", "PNG", grey=True))))
    im[:20, :60] = (255, 0, 0)
    buf = io.BytesIO()
    Image.fromarray(im).save(buf, format="PNG")
    assert _upload(client, "annotated.png", buf.getvalue()).status_code == 200


# --- files cut short -------------------------------------------------------------------------

def _layouts():
    scene = tifffile.imread(SCENE)
    bands = np.ascontiguousarray(np.moveaxis(scene, -1, 0))
    with open(SCENE, "rb") as f:
        bundled = f.read()
    return {
        "bundled": bundled,
        "one page per row, deflate": _tiff(scene, metadata=None, compression="deflate"),
        "one page per band": _tiff(bands, metadata=None),
        "one page per band, deflate": _tiff(bands, metadata=None, compression="deflate"),
        "one page, strips": _tiff(scene, planarconfig="contig", rowsperstrip=16),
        "one page, bands apart": _tiff(bands, planarconfig="separate", rowsperstrip=16),
        "one page, deflate tiles": _tiff(scene, planarconfig="contig", tile=(128, 128), compression="deflate"),
    }


@pytest.mark.parametrize("layout", list(_layouts()))
def test_cut_off_tiff_is_refused_and_the_complete_file_is_not(client, tmp_path, layout):
    whole = _layouts()[layout]
    r = _upload(client, "scene.tif", whole, channel_order="VH,VV")
    assert r.status_code == 200, r.text
    assert r.json()["satellite"]["canonical_verdict"] == "Oil"
    for fraction in (0.99, 0.9, 0.75, 0.5, 0.25):
        cut = whole[: int(len(whole) * fraction)]
        r = _upload(client, "scene.tif", cut, channel_order="VH,VV")
        assert r.status_code == 422, f"{fraction:.0%} of the file was accepted"
        path = tmp_path / "cut.tif"
        path.write_bytes(cut)
        with pytest.raises(Exception):
            load_real_scene(str(path), channel_order="VH,VV")


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP"])
def test_cut_off_picture_is_refused(client, fmt):
    whole = _picture("L", fmt, grey=True) if fmt != "WEBP" else _picture("RGB", fmt, grey=True)
    ext = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}[fmt]
    assert _upload(client, f"a.{ext}", whole).status_code == 200
    assert _upload(client, f"a.{ext}", whole[: len(whole) // 2]).status_code == 422


# --- small files that expand -----------------------------------------------------------------

def _point_first_strip_at(tiff: bytes, blob: bytes) -> bytes:
    """Replaces the first strip with `blob`, leaving the declared image size alone."""
    with tifffile.TiffFile(io.BytesIO(tiff)) as tf:
        tags = tf.pages[0].tags
        offset_at, count_at = tags["StripOffsets"].valueoffset, tags["StripByteCounts"].valueoffset
    out = bytearray(tiff + blob)
    struct.pack_into("<I", out, offset_at, len(tiff))
    struct.pack_into("<I", out, count_at, len(blob))
    return bytes(out)


def _oversized():
    small = np.zeros((64, 64), "float32")
    return {
        "many large pages": _tiff(np.zeros((4, 8000, 8000), "uint8"), compression="deflate", metadata=None),
        "tiny image, huge strip": _point_first_strip_at(
            _tiff(small, compression="deflate"), zlib.compress(bytes(200 * MB), 9)),
        "tiny image, huge tile": _tiff(small, tile=(8192, 8192), compression="deflate"),
    }


@pytest.mark.parametrize("case", ["many large pages", "tiny image, huge strip", "tiny image, huge tile"])
def test_small_file_cannot_force_huge_memory_use(client, case):
    data = _oversized()[case]
    assert len(data) < 2 * MB
    tracemalloc.start()
    try:
        r = _upload(client, "scene.tif", data)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert r.status_code == 422
    assert "exceeds maximum safe limit" in r.json()["detail"]
    assert peak < 60 * MB


def test_no_data_value_does_not_multiply_memory_use(tmp_path):
    path = tmp_path / "scene.tif"
    arr = np.tile(np.arange(4000) % 100, (4000, 1)).astype("uint8")
    arr[:, :1000] = 255
    tifffile.imwrite(path, arr, compression="deflate", photometric="minisblack",
                     extratags=[(42113, "s", 0, "255", False)])
    del arr
    tracemalloc.start()
    try:
        scene = load_real_scene(str(path))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 60 * MB  # the scene itself is 15 MB
    assert not scene.analysed_mask[:, :256].any() and scene.analysed_mask[:, 262:].all()


def test_too_many_pages_are_refused(client, monkeypatch):
    monkeypatch.setenv("MAX_IMAGE_DIMENSION_PX", "100")
    from app.config import get_settings
    get_settings.cache_clear()
    try:
        r = _upload(client, "scene.tif", _tiff(np.zeros((101, 8, 8), "uint8"), metadata=None))
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
    assert r.status_code == 422
    assert "pages" in r.json()["detail"]


def test_compression_that_cannot_be_size_checked_is_refused(tmp_path, client):
    r = _upload(client, "scene.tif", _tiff(np.zeros((64, 64), "uint8"), compression="lzma"))
    assert r.status_code == 422
    assert "Deflate" in r.json()["detail"]


def test_unreadable_file_is_refused_before_analysis(client):
    r = _upload(client, "scene.tif", b"II*\x00" + bytes(64))
    assert r.status_code == 422
    assert "could not process uploaded image" in r.json()["detail"].lower()


def test_loader_error_type_for_cut_off_file(tmp_path):
    with open(SCENE, "rb") as f:
        whole = f.read()
    path = tmp_path / "cut.tif"
    path.write_bytes(whole[: len(whole) // 2])
    with pytest.raises(UnsupportedImageFormat, match="incomplete"):
        load_real_scene(str(path))
