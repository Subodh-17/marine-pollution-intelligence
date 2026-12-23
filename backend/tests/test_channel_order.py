"""The model was trained on VH, VV, while users' files come in either order. A scene must get the same answer
whichever way round its channels are stored, and a file that does not name them must never be guessed at."""
import os
import uuid

import numpy as np
import pytest
import tifffile
from fastapi.testclient import TestClient

from app.main import app
from app.ml.detector import get_ml_engine
from app.satellite.real_image import UnsupportedImageFormat, load_real_scene

SAMPLES = os.path.join(os.path.dirname(__file__), "..", "data", "sample_sar")
ORDERS = ["VV,VH", "VH,VV"]


def _gdal(names):
    items = "".join(f'<Item name="DESCRIPTION" sample="{i}" role="description">{n}</Item>' for i, n in enumerate(names))
    return (42112, "s", 0, f"<GDALMetadata>{items}</GDALMetadata>", True)


def _snap(names):
    bands = "".join(
        f"<Spectral_Band_Info>\n<BAND_INDEX>{i}</BAND_INDEX>\n<BAND_DESCRIPTION />\n<BAND_NAME>{n}</BAND_NAME>\n</Spectral_Band_Info>"
        for i, n in enumerate(names))
    return (65000, "s", 0, f"<Dimap_Document><Image_Interpretation>{bands}</Image_Interpretation></Dimap_Document>", True)


@pytest.fixture
def write(tmp_path):
    """The bundled real oil scene, stored in the given order."""
    stored = tifffile.imread(os.path.join(SAMPLES, "demo_oil_scene_03.tif"))
    bands = {"VH": stored[..., 0], "VV": stored[..., 1]}

    def _write(order, *tags):
        path = str(tmp_path / "scene.tif")
        tifffile.imwrite(path, np.stack([bands[b] for b in order.split(",")], -1), photometric="minisblack",
                         planarconfig="contig", extratags=list(tags), metadata=None)
        return path
    return _write


def _upload(path, status=200, key=None, **params):
    with open(path, "rb") as f:
        r = TestClient(app).post("/api/satellite/upload", files={"file": ("scene.tif", f, "image/tiff")}, params=params,
                                 headers={"Idempotency-Key": key} if key else None)
    assert r.status_code == status, r.text[:300]
    return r.json()


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize("tag", [_gdal, _snap])
def test_the_names_in_the_file_decide_which_channel_is_which(write, order, tag):
    scene = load_real_scene(write(order, tag([f"Sigma0_{b}_db" for b in order.split(",")])))
    known = load_real_scene(write("VV,VH"), channel_order="VV,VH")
    np.testing.assert_array_equal(scene.vv, known.vv)
    np.testing.assert_array_equal(scene.vh, known.vh)
    np.testing.assert_array_equal(scene.image, known.vv)  # the classical detector works on VV


@pytest.mark.parametrize("order", ORDERS)
def test_real_oil_scene_is_oil_in_either_order(write, order):
    named = _upload(write(order, _gdal(order.split(","))), detector="ml")["satellite"]
    entered = _upload(write(order), detector="ml", channel_order=order)["satellite"]
    for sat in (named, entered):
        assert sat["canonical_verdict"] == "Oil"
        assert sat["confidence"] == pytest.approx(0.9281, abs=0.002)
    assert "read from the file" in named["dataset_reference"]
    assert "entered by the user" in entered["dataset_reference"]


def test_names_in_the_file_win_over_the_entered_order(write):
    sat = _upload(write("VH,VV", _gdal(["VH", "VV"])), detector="ml", channel_order="VV,VH")["satellite"]
    assert sat["canonical_verdict"] == "Oil"
    assert any("differs from the one in the file" in n for n in sat["detection_notes"])


@pytest.mark.parametrize("names", [None, ["VV", "VV"], ["HH", "HV"], ["VV", "VV_VH_ratio"], ["VV"]])
def test_unnamed_channels_are_refused_not_guessed(write, names):
    path = write("VH,VV", *([_gdal(names)] if names else []))
    with pytest.raises(UnsupportedImageFormat, match="which is VV"):
        load_real_scene(path)
    for detector in ("auto", "ml", "classical"):
        assert "channel order" in _upload(path, 422, detector=detector)["detail"]


def test_an_unknown_order_is_rejected(write):
    _upload(write("VH,VV"), 422, channel_order="HH,HV")


def test_same_key_with_another_order_is_not_answered_from_the_first(write):
    key, path = str(uuid.uuid4()), write("VH,VV")
    _upload(path, key=key, channel_order="VH,VV")
    _upload(path, 422, key=key, channel_order="VV,VH")


@pytest.mark.parametrize("side", [256, 1024])  # 1024 is above the direct budget: the classifier gets a reduced copy
def test_model_input_is_vh_then_vv(monkeypatch, side):
    engine, seen = get_ml_engine(), []
    for name in ("_forward_classifier", "_forward_segmenter"):
        real = getattr(engine, name)
        monkeypatch.setattr(engine, name, lambda x, real=real: (seen.append(np.asarray(x)), real(x))[1])
    engine.detect(vv=np.full((side, side), 0.75, np.float32), vh=np.full((side, side), 0.25, np.float32))
    assert len(seen) >= 2
    for x in seen:
        x = x.reshape(-1, *x.shape[-3:])
        assert np.allclose(x[:, 0], 0.25) and np.allclose(x[:, 1], 0.75)


def test_bundled_samples_name_their_channels():
    for name in ("demo_oil_scene_01", "demo_oil_scene_02", "demo_oil_scene_03", "demo_lookalike_scene_01", "demo_no_oil_scene_01"):
        scene = load_real_scene(os.path.join(SAMPLES, name + ".tif"))
        raw = tifffile.imread(os.path.join(SAMPLES, name + ".tif"))
        vv = raw[..., 1] if name == "demo_oil_scene_03" else raw[..., 0]
        assert np.corrcoef(scene.vv.ravel(), vv.ravel())[0, 1] > 0.95
