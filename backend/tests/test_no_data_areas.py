"""Parts of a scene without data (missing values, empty borders) are not sea: they must not change
the verdict, produce a slick, or be shown as if they had been analysed."""
from __future__ import annotations

import io
import os

import numpy as np
import pytest
import tifffile
from fastapi.testclient import TestClient
from PIL import Image

from app.main import app
from app.investigation.orchestrator import run_investigation
from app.satellite.real_image import UnsupportedImageFormat, load_real_scene

SAMPLES = os.path.join(os.path.dirname(__file__), "..", "data", "sample_sar")
YY, XX = np.mgrid[:512, :512]
WEDGE = XX < 0.22 * 512 - 0.12 * YY


def _scene(name):
    """The bundled scene as VV, VH. The real one stores VH first."""
    arr = tifffile.imread(os.path.join(SAMPLES, f"demo_{name}.tif")).astype("float32")
    return arr[..., ::-1].copy() if name == "oil_scene_03" else arr


def _write(path, arr, nodata=None, **kwargs):
    tags = [] if nodata is None else [(42113, "s", 0, str(nodata), False)]
    if arr.ndim == 3:
        names = "".join(f'<Item name="DESCRIPTION" sample="{i}" role="description">{b}</Item>' for i, b in enumerate(("VV", "VH")))
        tags.append((42112, "s", 0, f"<GDALMetadata>{names}</GDALMetadata>", True))
        arr = np.ascontiguousarray(np.moveaxis(arr, -1, 0))
        kwargs.setdefault("planarconfig", "separate")
    tifffile.imwrite(path, arr, photometric="minisblack", extratags=tags, **kwargs)
    return str(path)


def _run(path, detector="auto"):
    return run_investigation(mode="real_satellite", image_path=path, detector=detector).satellite


def _pixels(url):
    r = TestClient(app).get(url)
    assert r.status_code == 200
    return np.asarray(Image.open(io.BytesIO(r.content)).convert("L"))


@pytest.mark.parametrize("missing,tag", [(-9999.0, -9999), (np.nan, "nan"), (np.nan, None), (np.inf, None), (0.0, 0), (0.0, None)])
@pytest.mark.parametrize("units", ["linear", "dB"])
def test_clean_scene_with_empty_border_has_no_slick(tmp_path, missing, tag, units):
    arr = _scene("no_oil_scene_01")
    if units == "dB":
        arr = 10 * np.log10(np.maximum(arr, 1e-4))
        arr[arr == 0] = -1e-3
    arr[WEDGE] = missing
    s = _run(_write(tmp_path / "s.tif", arr, tag), "classical")
    assert s["canonical_verdict"] == "No-Oil"
    assert s["geometry"] is None


@pytest.mark.parametrize("gap", [WEDGE, np.abs(XX - YY) < 25, YY < 256], ids=["wedge", "stripe", "half"])
def test_real_oil_scene_keeps_its_verdict_and_slick(tmp_path, gap):
    arr = _scene("oil_scene_03")
    whole = _run(_write(tmp_path / "whole.tif", arr))
    arr[gap] = -9999
    s = _run(_write(tmp_path / "gap.tif", arr, -9999))
    assert whole["canonical_verdict"] == s["canonical_verdict"] == "Oil"
    assert s["detector_used"] == whole["detector_used"]
    assert s["geometry"]["area_px"] <= 1.1 * whole["geometry"]["area_px"]


def test_nothing_is_detected_in_or_beside_missing_data(tmp_path):
    arr = _scene("oil_scene_03")
    gap = np.abs(XX - YY) < 25
    arr[gap] = np.nan
    path = _write(tmp_path / "s.tif", arr)
    analysed = load_real_scene(path).analysed_mask
    assert not analysed[np.abs(XX - YY) < 27].any()
    assert analysed[np.abs(XX - YY) > 40].all()

    s = _run(path)
    for picture in ("original_image", "processed_image"):
        shown = _pixels(s[picture])
        assert shown.shape == analysed.shape
        assert (shown[~analysed] == 0).all()  # shown as empty, not as the filler used for the detectors
    assert "not analysed" in s["detection_notes"][0]


def test_detector_mask_is_cleared_inside_missing_data(tmp_path, monkeypatch):
    from app.ml.detector import get_ml_engine
    engine = get_ml_engine()
    real = engine.detect

    def everything_is_oil(vv, vh, width_km=None):
        det = real(vv, vh)
        det.mask[:] = True
        return det

    monkeypatch.setattr(engine, "detect", everything_is_oil)
    arr = _scene("oil_scene_03")
    arr[YY < 200] = np.nan
    s = _run(_write(tmp_path / "s.tif", arr))
    assert s["detector_used"].startswith("ml")
    assert s["geometry"]["area_px"] <= 312 * 512


def test_scattered_missing_pixels_do_not_hide_the_scene(tmp_path):
    arr = np.tile(_scene("oil_scene_03"), (3, 3, 1))  # large enough to be downsampled
    arr[np.random.default_rng(0).random(arr.shape[:2]) < 0.02] = np.nan
    scene = load_real_scene(_write(tmp_path / "s.tif", arr))
    assert scene.analysed_mask is None
    assert np.isfinite(scene.vv).all() and np.isfinite(scene.vh).all()


def test_missing_values_do_not_change_the_brightness_of_the_rest(tmp_path):
    arr = _scene("oil_scene_03")
    whole = load_real_scene(_write(tmp_path / "whole.tif", arr))
    arr[YY < 100] = -9999
    part = load_real_scene(_write(tmp_path / "part.tif", arr, -9999))
    assert np.abs(part.vv[120:] - whole.vv[120:]).max() < 0.05
    assert np.abs(part.vh[120:] - whole.vh[120:]).max() < 0.05


@pytest.mark.parametrize("missing", [np.nan, 0.0])
def test_mostly_empty_scene_is_refused(tmp_path, missing):
    arr = _scene("no_oil_scene_01")
    arr[:, 200:] = missing
    with pytest.raises(UnsupportedImageFormat, match="half"):
        load_real_scene(_write(tmp_path / "s.tif", arr))


def test_dark_eight_bit_pixels_are_not_mistaken_for_missing_data(tmp_path):
    """In a stretched 8-bit picture 0 is an ordinary dark value, possibly the slick itself."""
    arr = np.random.default_rng(0).integers(90, 160, (256, 256)).astype("uint8")
    arr[100:120, :200] = 0
    assert load_real_scene(_write(tmp_path / "s.tif", arr)).analysed_mask is None


def test_complete_scene_is_unchanged(tmp_path):
    scene = load_real_scene(os.path.join(SAMPLES, "demo_oil_scene_03.tif"))
    assert scene.analysed_mask is None
    assert not any("not analysed" in n for n in _run(os.path.join(SAMPLES, "demo_oil_scene_03.tif"))["detection_notes"])
