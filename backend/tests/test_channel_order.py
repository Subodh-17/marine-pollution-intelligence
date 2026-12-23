"""The model was trained on VH, VV, while users' files come in either order. A scene must get the same answer
whichever way round its channels are stored, and a file that does not name them must never be guessed at."""
import os
import time
import uuid
from dataclasses import replace

import numpy as np
import pytest
import tifffile
from fastapi.testclient import TestClient

from app.main import app
from app.ml.detector import get_ml_engine
from app.satellite.real_image import UnsupportedImageFormat, load_real_scene
from app.satellite.utm import UtmGeoTransform

SAMPLES = os.path.join(os.path.dirname(__file__), "..", "data", "sample_sar")
ORDERS = ["VV,VH", "VH,VV"]


def _gdal(names):
    items = "".join(f'<Item name="DESCRIPTION" sample="{i}" role="description">{n}</Item>' for i, n in enumerate(names))
    return (42112, "s", 0, f"<GDALMetadata>{items}</GDALMetadata>", True)


def _snap(names):
    """SNAP's header. It also lists virtual bands "[name]" and filter bands "(name)", which are not in the file."""
    extra = {"[": "<VIRTUAL_BAND>true</VIRTUAL_BAND>\n", "(": '<Filter_Band_Info bandType="GeneralFilterBand"></Filter_Band_Info>\n'}
    bands = "".join(
        f"<Spectral_Band_Info>\n<BAND_INDEX>{i}</BAND_INDEX>\n<BAND_DESCRIPTION />\n<BAND_NAME>{n.strip('[]()')}</BAND_NAME>\n"
        f"{extra.get(n[0], '')}</Spectral_Band_Info>"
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
        assert sat["confidence"] == pytest.approx(0.9983, abs=0.002)
    assert "read from the file" in named["dataset_reference"]
    assert "entered by the user" in entered["dataset_reference"]


def test_names_in_the_file_win_over_the_entered_order(write):
    sat = _upload(write("VH,VV", _gdal(["VH", "VV"])), detector="ml", channel_order="VV,VH")["satellite"]
    assert sat["canonical_verdict"] == "Oil"
    assert any("differs from the one in the file" in n for n in sat["detection_notes"])


@pytest.mark.parametrize("names", [None, ["Band 1", "Band 2"], ["VV"]])
def test_unnamed_channels_are_refused_not_guessed(write, names):
    path = write("VH,VV", *([_gdal(names)] if names else []))
    with pytest.raises(UnsupportedImageFormat, match="which is VV"):
        load_real_scene(path)
    for detector in ("auto", "ml", "classical"):
        assert "channel order" in _upload(path, 422, detector=detector)["detail"]


@pytest.mark.parametrize("names,wrong", [(["VH"], "VV,VH"), (["VH", "band_2"], "VV,VH"), (["band_1", "VV"], "VV,VH")])
def test_an_entered_order_must_agree_with_the_channels_that_are_named(write, names, wrong):
    path = write("VH,VV", _gdal(names))
    assert "does not match" in _upload(path, 422, channel_order=wrong)["detail"]
    np.testing.assert_array_equal(load_real_scene(path, channel_order="VH,VV").vv,
                                  load_real_scene(write("VH,VV"), channel_order="VH,VV").vv)


@pytest.mark.parametrize("entered", [None, *ORDERS])
@pytest.mark.parametrize("tags", [[_gdal(["HH", "HV"])], [_gdal(["HH"])], [_gdal(["VV", "VV"])], [_gdal(["VV", "VV_VH_ratio"])],
                                  [_snap(["Sigma0_HH", "Sigma0_HV"])], [_gdal(["VV", "VH"]), _snap(["VH", "VV"])]])
def test_channels_named_as_anything_but_one_vv_and_one_vh_are_refused(write, tags, entered):
    params = {"channel_order": entered} if entered else {}
    assert "channel names in this file" in _upload(write("VH,VV", *tags), 422, **params)["detail"]


@pytest.mark.parametrize("order,bands", [
    ("VV,VH", ["[x_VH]", "Sigma0_VV", "Sigma0_VH"]),
    ("VH,VV", ["[x_VV]", "Sigma0_VH", "Sigma0_VV"]),
    ("VH,VV", ["(x_VV)", "Sigma0_VH", "Sigma0_VV"]),
    ("VH,VV", ["Amplitude_VH", "[Intensity_VH]", "Amplitude_VV", "[Intensity_VV]"]),
    ("VH,VV", ["Sigma0_VH", "Sigma0_VV", "[VV_VH_ratio]"]),
])
def test_snap_bands_that_are_not_in_the_file_do_not_shift_the_names(write, order, bands):
    assert load_real_scene(write(order, _snap(bands))).file_channel_order == order


def test_an_unknown_order_is_rejected(write):
    _upload(write("VH,VV"), 422, channel_order="HH,HV")


def _upload_in_background(path, **params):
    client = TestClient(app)
    job = _upload(path, 202, async_job=True, detector="ml", **params)
    deadline = time.monotonic() + 30
    while job["status"] not in ("completed", "failed") and time.monotonic() < deadline:
        time.sleep(0.05)
        job = client.get(f"/api/jobs/{job['id']}").json()
    if job["status"] == "failed":
        return job["error"]
    return client.get(f"/api/spill/{job['result_investigation_id']}").json()["satellite"]


@pytest.mark.parametrize("order", ORDERS)
def test_background_upload_uses_the_entered_order(write, order):  # the website always uploads this way
    sat = _upload_in_background(write(order), channel_order=order)
    assert sat["canonical_verdict"] == "Oil"
    assert "entered by the user" in sat["dataset_reference"]


def test_background_upload_without_an_order_is_refused(write):
    assert "which is VV" in _upload_in_background(write("VH,VV"))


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


def test_width_of_the_scene_is_known(write):
    scene = load_real_scene(write("VV,VH"), channel_order="VV,VH")
    assert scene.geolocation_is_assumed and scene.width_km == pytest.approx(max(scene.original_shape[:2]) / 100)
    located = replace(scene, geolocation_is_assumed=False, geotransform=UtmGeoTransform(32643, 500_000, 2_000_000, 80.0, -40.0))
    assert located.width_km == pytest.approx(max(scene.image.shape[0] * 40, scene.image.shape[1] * 80) / 1000)
