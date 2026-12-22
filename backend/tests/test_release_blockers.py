"""What may be called oil, a hazard or a candidate vessel, also for older saved results, and limits on server load."""
from __future__ import annotations

import copy
import os
import struct
import time
import zlib

import numpy as np
import pytest
import tifffile
from fastapi.testclient import TestClient

import app.investigation.orchestrator as orch
from app.config import get_settings
from app.investigation.policy import STATUS_DEMO_SCENE, STATUS_NO_AIS, STATUS_UNCERTAIN
from app.main import app
from app.persistence import db
from app.routing.spill_provider import (
    HAZARD_CONFIRMED_OIL, HAZARD_DEMO, HAZARD_PRECAUTIONARY, classify_navigation_hazard, resolve_active_spill_zones,
)
from app.satellite.real_image import UnsupportedImageFormat, check_tiff

SAMPLES = os.path.join(os.path.dirname(__file__), "..", "data", "sample_sar")
REAL_OIL = os.path.join(SAMPLES, "demo_oil_scene_03.tif")
GEO = [(33550, "d", 3, (0.0001, 0.0001, 0.0), True), (33922, "d", 6, (0, 0, 0, 71.2, 19.05, 0), True),
       (34735, "H", 12, (1, 1, 0, 2, 1024, 0, 1, 2, 2048, 0, 1, 4326), True)]


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def dark_shape(tmp_path):
    """A located single-band picture of a dark shape: the classical detector takes it for oil."""
    yy, xx = np.mgrid[:512, :512]
    image = 0.6 + np.random.default_rng(3).normal(0, 0.03, (512, 512))
    image[((xx - 256) / 150) ** 2 + ((yy - 256) / 30) ** 2 < 1] *= 0.45
    path = str(tmp_path / "shape.tif")
    tifffile.imwrite(path, (image.clip(0, 1) * 255).astype("uint8"), photometric="minisblack", extratags=GEO)
    return path


# --- real ships and the demo slick -------------------------------------------------------------

def _run_with_own_ais(client):
    origin = client.post("/api/spill/detect", params={"mode": "demo"}).json()["drift"]["probable_origin"]
    rows = "".join(f"419000123,2026-08-27T0{h}:00:00,{origin['lat']},{origin['lon']},9,45,45,REAL SHIP,Tanker\n" for h in range(4, 9))
    csv = "MMSI,BaseDateTime,LAT,LON,SOG,COG,Heading,VesselName,VesselType\n" + rows
    assert client.post("/api/ais/upload", files={"file": ("t.csv", csv, "text/csv")}).status_code == 200
    return client.post("/api/spill/detect", params={"mode": "custom_ais"}).json()


def test_real_ships_are_never_suspects_for_the_demo_slick(client):
    body = _run_with_own_ais(client)
    assert body["ais_summary"]["ais_source"] == "USER_UPLOADED_CSV"
    assert body["ais_summary"]["unique_vessels_in_window"] == 1, "the ship must be close enough to have been ranked"
    assert (body["candidates"], body["satellite"]["attribution_gating"]["status"]) == ([], STATUS_DEMO_SCENE)
    for url, payload in (("/api/ais/analyze", None), ("/api/attribution/analyze", {"spatial_proximity": 50})):
        r = client.post(url, params={"investigation_id": body["id"]}, json=payload)
        assert (r.status_code, r.json()["candidates"]) == (200, [])
    assert client.get("/api/vessels/ranking", params={"investigation_id": body["id"]}).json() == []


def test_live_ships_are_never_suspects_for_the_demo_slick(monkeypatch):
    monkeypatch.setattr(orch, "resolve_ais_records",
                        lambda *a, fallback_records, **k: (fallback_records, "LIVE_AIS", "live"))
    inv = orch.run_investigation(mode="live_ais")
    assert (inv.candidates, inv.satellite["attribution_status"]) == ([], STATUS_DEMO_SCENE)


def test_the_demo_keeps_its_illustrative_ranking(client):
    assert client.post("/api/spill/detect", params={"mode": "demo"}).json()["candidates"]


# --- route hazards -----------------------------------------------------------------------------

def test_no_spill_means_no_hazard():
    assert resolve_active_spill_zones() == []


def test_demo_slick_is_labelled_and_never_joins_real_hazards(client):
    inv = client.post("/api/spill/detect", params={"mode": "demo"}).json()
    [zone] = resolve_active_spill_zones(investigation_id=inv["id"])
    assert zone.hazard_basis == HAZARD_DEMO and "not real" in zone.name
    assert resolve_active_spill_zones() == []
    orch._STORE.clear()
    assert resolve_active_spill_zones() == [], "nor when read back from the database"


def test_only_the_trained_model_can_confirm_a_hazard():
    inv = orch.run_investigation(mode="real_satellite", image_path=REAL_OIL).to_dict()
    inv["satellite"].update(attribution_status=STATUS_NO_AIS, geolocation_is_assumed=False,
                            attribution_gating={"status": STATUS_NO_AIS}, scene_classification={"oil_status": "LIKELY_OIL"})
    for provenance, expected in (("ML_REAL_ZENODO_TRAINED", HAZARD_CONFIRMED_OIL), ("CLASSICAL_DARK_SPOT", HAZARD_PRECAUTIONARY),
                                 ("CLASSICAL_DARK_SPOT_ML_FALLBACK", HAZARD_PRECAUTIONARY), (None, HAZARD_PRECAUTIONARY)):
        inv["satellite"]["detector_provenance"] = provenance
        assert classify_navigation_hazard(inv)[0] == expected, provenance


# --- the classical detector cannot confirm oil in an uploaded image ----------------------------

@pytest.mark.parametrize("detector", ["auto", "classical"])
def test_single_band_picture_goes_to_human_review(dark_shape, detector):
    inv = orch.run_investigation(mode="real_satellite", image_path=dark_shape, detector=detector)
    sat = inv.satellite
    assert sat["geometry"]["area_px"] > 250, "the shape must be found, or this proves nothing"
    assert (sat["canonical_verdict"], sat["scene_classification"]["oil_status"]) == ("Uncertain", "UNCERTAIN")
    assert sat["attribution_status"] == STATUS_UNCERTAIN
    assert any("human review" in n for n in sat["detection_notes"])
    [zone] = resolve_active_spill_zones()
    assert zone.hazard_basis == HAZARD_PRECAUTIONARY


def test_trained_model_can_still_say_oil():
    inv = orch.run_investigation(mode="real_satellite", image_path=REAL_OIL, detector="auto")
    assert (inv.satellite["canonical_verdict"], inv.satellite["attribution_status"]) == ("Oil", STATUS_NO_AIS)


# --- results saved under older rules -----------------------------------------------------------

def _save_as(inv, **changes):
    old = copy.deepcopy(inv)
    old.id = "savedbefore1"
    old._version = 0
    for key, value in changes.items():
        setattr(old, key, value)
    assert db.save_investigation(old)
    orch._STORE.clear()
    return old.id


def test_saved_ranking_of_invented_ships_on_a_real_scene_is_withheld(client):
    inv_id = _save_as(orch.run_investigation(mode="demo"), mode="real_satellite")
    names = [c["vessel_name"] for c in db.load_investigation(inv_id)["candidates"]]
    assert names, "the stored row must hold ships"
    body = client.get(f"/api/spill/{inv_id}").json()
    assert (body["candidates"], body["ais_summary"]["excluded_vessels"], body["ais_summary"]["ais_source"]) == ([], [], "NOT_RUN")
    assert body["satellite"]["attribution_gating"]["gated"] is True
    assert client.get("/api/vessels/ranking", params={"investigation_id": inv_id}).json() == []
    served = [client.get(f"/api/report/{inv_id}").json()["markdown"]]
    served += [client.get(f"/api/export/{inv_id}/{f}").text for f in ("vessels.csv", "vessel_tracks.geojson")]
    assert not [n for n in names for text in served if n in text]


def test_saved_ranking_of_real_ships_on_the_demo_slick_is_withheld(client):
    inv = orch.run_investigation(mode="demo")
    inv_id = _save_as(inv, mode="custom_ais", ais_summary={**inv.ais_summary, "ais_source": "USER_UPLOADED_CSV"})
    body = client.get(f"/api/spill/{inv_id}").json()
    assert (body["candidates"], body["satellite"]["attribution_status"]) == ([], STATUS_DEMO_SCENE)


def test_saved_demo_keeps_its_ranking(client):
    inv = orch.run_investigation(mode="demo")
    body = client.get(f"/api/spill/{_save_as(inv)}").json()
    assert [c["mmsi"] for c in body["candidates"]] == [c.mmsi for c in inv.candidates]


def test_saved_classical_oil_verdict_becomes_human_review(client):
    inv_id = _save_as(orch.run_investigation(mode="demo"), mode="real_satellite")
    sat = client.get(f"/api/spill/{inv_id}").json()["satellite"]
    assert (sat["canonical_verdict"], sat["attribution_status"]) == ("Uncertain", STATUS_UNCERTAIN)


# --- server load -------------------------------------------------------------------------------

def _tiles_sharing_one_block(path, side, junk=0):
    """`side` x `side` tiles of 16x16 px that all point at one block, which expands to almost 1 MB."""
    blob = zlib.compress(bytes(1024 * 1024 - 1), 9) + bytes(junk)
    n = side * side
    offsets = 8 + len(blob)
    ifd = offsets + 8 * n
    ifd += ifd % 2
    tags = [(256, 4, 1, side * 16), (257, 4, 1, side * 16), (258, 3, 1, 8), (259, 3, 1, 8), (262, 3, 1, 1), (277, 3, 1, 1),
            (322, 3, 1, 16), (323, 3, 1, 16), (324, 4, n, offsets), (325, 4, n, offsets + 4 * n)]
    body = b"II*\0" + struct.pack("<I", ifd) + blob + struct.pack(f"<{n}I", *[8] * n) + struct.pack(f"<{n}I", *[len(blob)] * n)
    body = body.ljust(ifd, b"\0") + struct.pack("<H", len(tags)) + b"".join(struct.pack("<HHII", *t) for t in tags) + bytes(4)
    with open(path, "wb") as f:
        f.write(body)


@pytest.mark.parametrize("junk", [0, 5_000_000])
def test_small_file_cannot_keep_the_server_busy(tmp_path, junk):
    path = str(tmp_path / "shared.tif")
    _tiles_sharing_one_block(path, 100, junk)
    start = time.process_time()
    with tifffile.TiffFile(path) as tf, pytest.raises(UnsupportedImageFormat, match="more data than"):
        check_tiff(tf)
    assert time.process_time() - start < 10


def test_ordinary_compressed_scene_still_passes(tmp_path):
    path = str(tmp_path / "ok.tif")
    noise = np.random.default_rng(0).normal(size=(2, 1500, 1500)).astype("float32")
    tifffile.imwrite(path, noise, photometric="minisblack", planarconfig="separate", tile=(256, 256), compression="zlib")
    with tifffile.TiffFile(path) as tf:
        check_tiff(tf)


def test_one_image_is_analysed_at_a_time_by_default(monkeypatch):
    monkeypatch.delenv("MAX_CONCURRENT_INFERENCE", raising=False)
    monkeypatch.delenv("MAX_CONCURRENT_SYNC_INFERENCE", raising=False)
    get_settings.cache_clear()
    assert get_settings().max_concurrent_inference == 1


def test_upload_refused_as_busy_leaves_no_file(client, monkeypatch, tmp_path):
    import tempfile
    import app.main as main
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(main, "_SYNC_INFLIGHT_COUNT", main.MAX_CONCURRENT_SYNC_INFERENCE)
    with open(REAL_OIL, "rb") as f:
        r = client.post("/api/satellite/upload", files={"file": ("s.tif", f, "image/tiff")})
    assert r.status_code == 429
    assert [p.name for p in tmp_path.iterdir() if p.suffix == ".tif"] == []
