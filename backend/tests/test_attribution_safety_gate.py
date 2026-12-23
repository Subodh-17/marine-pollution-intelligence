"""Vessel attribution must fail closed: no invented ships on real scenes, no permit without a
positive oil verdict, and no weaker detector overruling a valid ML "no slick" answer."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

import app.investigation.orchestrator as orch
from app.ais.schema import AISRecord
from app.investigation.policy import (
    STATUS_NO_AIS,
    STATUS_NO_OIL,
    STATUS_PERMITTED,
    STATUS_STALE_AIS,
    STATUS_UNCERTAIN,
    evaluate_attribution_eligibility,
)
from app.main import app
from app.persistence import db
from app.routing.spill_provider import HAZARD_CONFIRMED_OIL, classify_navigation_hazard

SAMPLES = os.path.join(os.path.dirname(__file__), "..", "data", "sample_sar")
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
BIG_MASK = np.ones((50, 50), dtype=bool)
OIL = {"oil_status": "LIKELY_OIL", "probabilities": {"Oil": 0.93, "No-Oil": 0.05, "Lookalike": 0.02}}


def _gate(classification, **kwargs):
    return evaluate_attribution_eligibility(
        scene_classification=classification, mask=BIG_MASK, observed_time=NOW, **kwargs)


def _sample(name):
    path = os.path.join(SAMPLES, name)
    if not os.path.exists(path):
        pytest.skip(f"bundled sample {name} not present")
    return path


# --- gate: permit only on a positive oil verdict ---------------------------------------------

@pytest.mark.parametrize("classification", [
    None,
    {},
    {"oil_status": "UNCERTAIN", "probabilities": {"Oil": 0.10}},
    {"oil_status": "UNCERTAIN", "probabilities": {"Oil": 0.29}},
    {"oil_status": "UNCERTAIN", "probabilities": {"Oil": 0.90}},
    {"oil_status": "SOMETHING_NEW", "probabilities": {"Oil": 0.90}},
    {"probabilities": {"Oil": 0.90}},
    {"oil_status": "LIKELY_OIL"},
    {"oil_status": "LIKELY_OIL", "probabilities": {"Oil": 0.29}},
    {"oil_status": "LIKELY_OIL", "probabilities": {"Oil": 0.499}},
    {"oil_status": "LIKELY_OIL", "probabilities": {"Oil": float("nan")}},
    {"oil_status": "LIKELY_OIL", "probabilities": {"Oil": "0.9"}},
])
def test_anything_short_of_a_positive_oil_verdict_needs_review(classification):
    result = _gate(classification)
    assert result.eligible is False
    assert result.status == STATUS_UNCERTAIN


@pytest.mark.parametrize("p_oil", [0.50, 0.93, 1.0])
def test_positive_oil_verdict_is_permitted(p_oil):
    result = _gate({"oil_status": "LIKELY_OIL", "probabilities": {"Oil": p_oil}})
    assert (result.eligible, result.status) == (True, STATUS_PERMITTED)


def test_failed_ais_freshness_check_is_not_treated_as_a_pass():
    broken = AISRecord(mmsi="1", timestamp="not a datetime", lat=19.0, lon=71.0, sog=1.0, cog=1.0)
    result = _gate(OIL, ais_records=[broken])
    assert (result.eligible, result.status) == (False, STATUS_STALE_AIS)


# --- no invented ships on real scenes --------------------------------------------------------

def test_missing_ais_withholds_vessels_but_oil_stays_a_route_hazard():
    result = _gate(OIL, ais_available=False)
    assert (result.eligible, result.status) == (False, STATUS_NO_AIS)
    inv = {"mode": "real_satellite", "satellite": {"attribution_status": STATUS_NO_AIS, "scene_classification": OIL,
                                                   "detector_provenance": "ML_REAL_ZENODO_TRAINED"}}
    assert classify_navigation_hazard(inv) == (HAZARD_CONFIRMED_OIL, STATUS_NO_AIS)


def test_missing_ais_does_not_hide_a_no_oil_verdict():
    assert _gate({"oil_status": "NO_OIL", "probabilities": {"Oil": 0.01}}, ais_available=False).status == STATUS_NO_OIL


def test_real_scene_never_gets_synthetic_vessels():
    client = TestClient(app)
    with open(_sample("demo_oil_scene_03.tif"), "rb") as f:
        r = client.post("/api/satellite/upload?center_lat=18.92&center_lon=72.825",
                        files={"file": ("scene.tif", f, "image/tiff")})
    assert r.status_code == 200
    body = r.json()
    assert body["satellite"]["canonical_verdict"] == "Oil"
    assert body["satellite"]["geometry"] is not None
    assert body["candidates"] == []
    assert body["satellite"]["attribution_gating"]["status"] == STATUS_NO_AIS
    ais = body["ais_summary"]
    assert ais["ais_source"] == "NOT_RUN"
    assert ais["total_raw_records"] == 0
    assert ais["excluded_vessels"] == []

    report = client.get(f"/api/report/{body['id']}", params={"fmt": "markdown"}).json()["markdown"]
    assert "AIS attribution was not run" in report

    summary = client.get("/api/command-center").json()
    assert summary["incidents"]["confirmed_oil"] == 1


def test_reanalysis_of_a_real_scene_never_adds_synthetic_vessels():
    """Also covers rows saved before this rule, which are stored as permitted with a synthetic fleet."""
    client = TestClient(app)
    inv = client.post("/api/spill/detect", params={"mode": "demo"}).json()
    assert inv["candidates"], "the demo itself must keep its illustrative vessels"
    assert inv["ais_summary"]["ais_source"] == "SYNTHETIC_DEMO"

    stored = orch._STORE[inv["id"]]
    stored.mode = "real_satellite"
    db.save_investigation(stored)

    r = client.post("/api/ais/analyze", params={"investigation_id": inv["id"], "search_radius_km": 200})
    assert r.status_code == 200
    assert (r.json()["candidates"], r.json()["excluded_vessels"], r.json()["total_raw_records"]) == ([], [], 0)

    r = client.post(f"/api/attribution/analyze?investigation_id={inv['id']}", json={"spatial_proximity": 50})
    assert r.status_code == 200
    assert (r.json()["candidates"], r.json()["attribution_status"]) == ([], STATUS_NO_AIS)


@pytest.mark.parametrize("endpoint", ["/api/ais/analyze", "/api/attribution/analyze"])
def test_reanalysis_never_swaps_missing_uploaded_ais_for_synthetic_vessels(endpoint, monkeypatch):
    client = TestClient(app)
    csv = ("MMSI,BaseDateTime,LAT,LON,SOG,COG,Heading,VesselName,VesselType,IMO\n"
           "444555666,2026-08-27T00:00:00,19.05,71.20,12.0,90,90,MV API TEST,Tanker,9444555\n")
    assert client.post("/api/ais/upload", files={"file": ("t.csv", csv, "text/csv")}).status_code == 200
    inv = client.post("/api/spill/detect", params={"mode": "custom_ais"}).json()
    assert inv["ais_summary"]["ais_source"] == "USER_UPLOADED_CSV"

    monkeypatch.setattr("app.main._get_user_ais_path", lambda owner=None: None)
    r = client.post(endpoint, params={"investigation_id": inv["id"]}, json={"spatial_proximity": 50})
    assert r.status_code == 409
    assert "no longer available" in r.json()["detail"]
    assert [c.mmsi for c in orch._STORE[inv["id"]].candidates] == [c["mmsi"] for c in inv["candidates"]]


# --- a valid ML "no slick" answer stands -----------------------------------------------------

def _ml(status, mask_px, confidence=0.97, **overrides):
    mask = np.zeros((64, 64), dtype=bool)
    mask.flat[:mask_px] = True
    fields = dict(method="ml_real", success=True, mask=mask, confidence=confidence, notes=[],
                  scene_classification={"oil_status": status} if status else None)
    return SimpleNamespace(**{**fields, **overrides})


ENGINE = SimpleNamespace(available=True, load_errors=[])


@pytest.mark.parametrize("status", ["NO_OIL", "LOOKALIKE"])
def test_no_slick_verdict_with_empty_mask_is_a_result(status):
    assert orch._evaluate_ml_outcome(_ml(status, 0), ENGINE, 0.35) is None


@pytest.mark.parametrize("ml_det", [
    _ml("LIKELY_OIL", 0),
    _ml("UNCERTAIN", 0),
    _ml(None, 0),
    _ml("NO_OIL", 0, confidence=float("nan")),
    _ml("NO_OIL", 0, success=False),
    _ml("NO_OIL", 0, mask=None),
])
def test_contradictory_or_broken_ml_output_still_falls_back(ml_det):
    assert orch._evaluate_ml_outcome(ml_det, ENGINE, 0.35)


@pytest.mark.parametrize("detector", ["auto", "ml"])
def test_clean_scene_keeps_the_ml_no_oil_verdict(detector):
    inv = orch.run_investigation(mode="real_satellite", image_path=_sample("demo_no_oil_scene_01.tif"),
                                 detector=detector)
    sat = inv.satellite
    assert sat["fallback_used"] is False
    assert sat["detector_provenance"] == "ML_REAL_ZENODO_TRAINED"
    assert sat["canonical_verdict"] == "No-Oil"
    assert sat["geometry"] is None
    assert inv.candidates == []
