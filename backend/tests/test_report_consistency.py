"""Tests for Section 11: report/export consistency and the exact required
disclaimer wording."""
from __future__ import annotations

from fastapi.testclient import TestClient


def client():
    from app.main import app
    return TestClient(app)


REQUIRED_DISCLAIMER = "All findings are decision-support indicators and not a legal determination of fault or responsibility."


def test_markdown_report_contains_exact_disclaimer():
    c = client()
    r = c.post("/api/spill/detect", params={"mode": "demo"})
    inv_id = r.json()["id"]
    rep = c.get(f"/api/report/{inv_id}", params={"fmt": "markdown"})
    assert rep.status_code == 200
    assert REQUIRED_DISCLAIMER in rep.json()["markdown"]


def test_markdown_report_includes_new_explainable_evidence_fields():
    """SIH requirement G: report exports must include factor-level evidence -
    this covers the new distance-from-detection-location, data-completeness,
    and confidence-level fields (requirement D/E) actually reaching the
    report, not just the API response."""
    c = client()
    r = c.post("/api/spill/detect", params={"mode": "demo"})
    inv_id = r.json()["id"]
    assert r.json()["candidates"], "demo investigation should produce at least one candidate"
    rep = c.get(f"/api/report/{inv_id}", params={"fmt": "markdown"}).json()["markdown"]
    assert "Distance to raw detection location" in rep
    assert "Data completeness" in rep
    assert "Confidence in this score" in rep


def test_pdf_report_generates_without_error():
    c = client()
    r = c.post("/api/spill/detect", params={"mode": "demo"})
    inv_id = r.json()["id"]
    rep = c.get(f"/api/report/{inv_id}", params={"fmt": "pdf"})
    assert rep.status_code == 200
    assert rep.headers["content-type"] == "application/pdf"
    assert len(rep.content) > 500  # a real, non-trivial PDF was produced


def test_geolocation_source_present_and_consistent_across_views():
    c = client()
    r = c.post("/api/spill/detect", params={"mode": "demo"})
    inv_id = r.json()["id"]
    inv = r.json()
    assert "geolocation_source" in inv["satellite"]

    rep = c.get(f"/api/report/{inv_id}", params={"fmt": "markdown"}).json()["markdown"]
    assert inv["satellite"]["geolocation_source"] in rep


def test_report_labels_scene_classification_and_absent_human_review():
    import pytest
    from app.investigation.orchestrator import Investigation
    from app.reports.generator import _LABELS, generate_markdown_report

    for raw_status, display_label in (
        ("LIKELY_OIL", "Oil"),
        ("NO_OIL", "No-Oil"),
        ("LOOKALIKE", "Lookalike"),
        ("UNCERTAIN", "Uncertain"),
    ):
        inv = Investigation(
            id=f"test-{raw_status.lower()}",
            created_at="2026-12-25T10:00:00",
            mode="real_satellite",
            data_sources={},
            satellite={
                "source": "USER_UPLOADED_REAL_IMAGE",
                "dataset_reference": "n/a",
                "method": "ml",
                "confidence": 0.85,
                "detector_provenance": "ML_REAL_ZENODO_TRAINED",
                "scene_classification": {
                    "label": display_label,
                    "oil_status": raw_status,
                    "confidence": 0.85,
                    "probabilities": {"Oil": 0.85, "No-Oil": 0.1, "Lookalike": 0.05},
                },
            },
            environment=None,
            drift={},
            ais_summary={"ais_source": "NOT_RUN", "reference_dataset": "n/a"},
            candidates=[],
            decisions=[],
        )
        md = generate_markdown_report(inv)
        assert f"-> **{_LABELS[raw_status]}**" in md
        assert f"**{raw_status}**" not in md
        assert "No human review or confirmation has occurred" in md

    absent = Investigation(
        id="test-no-sc",
        created_at="2026-12-25T10:00:00",
        mode="real_satellite",
        data_sources={},
        satellite={
            "source": "USER_UPLOADED_REAL_IMAGE",
            "dataset_reference": "n/a",
            "method": "classical",
            "confidence": 0.5,
            "detector_provenance": "CLASSICAL_DARK_SPOT",
        },
        environment=None,
        drift={},
        ais_summary={"ais_source": "NOT_RUN", "reference_dataset": "n/a"},
        candidates=[],
        decisions=[],
    )
    md_absent = generate_markdown_report(absent)
    assert "no model verdict or human review recorded" in md_absent.lower()
    assert "No human review or confirmation has occurred" in md_absent


def test_report_escapes_vessel_name_and_preserves_pua_and_backslashes_in_pdf(monkeypatch, tmp_path):
    from reportlab import platypus
    from app.investigation.orchestrator import Investigation
    from app.reports.generator import generate_markdown_report, generate_pdf_report
    from app.scoring.attribution import VesselCandidate

    evil_name = "MV [x](https://evil.example) <b>bad</b>\n## Injected"
    cand = VesselCandidate(
        mmsi="419000999",
        vessel_name=evil_name,
        vessel_type="Tanker",
        imo=None,
        min_distance_km=1.2,
        closest_approach_time="2026-12-25T05:00:00Z",
        time_delta_hours=0.5,
        final_score=80.0,
        confidence_level="MEDIUM",
        breakdown=[],
        behavior_flags=[],
        evidence_summary=["Near origin"],
        trajectory_points=[],
    )
    pua_note = "Literal \ue021\ue03c and slash\\*star"
    inv = Investigation(
        id="test-escape",
        created_at="2026-12-25T10:00:00",
        mode="real_satellite",
        data_sources={},
        satellite={
            "source": "USER_UPLOADED_REAL_IMAGE",
            "dataset_reference": "n/a",
            "method": "classical",
            "confidence": 0.5,
            "detector_provenance": "CLASSICAL_DARK_SPOT",
        },
        environment=None,
        drift={},
        ais_summary={
            "ais_source": "USER_UPLOADED_CSV",
            "reference_dataset": "ships.csv",
            "total_raw_records": 1,
            "cleaned_records": 1,
            "search_radius_km": 50,
            "within_spatial_filter": 1,
            "time_window_hours": 12,
            "within_final_filter": 1,
            "unique_vessels_in_window": 1,
            "window_start": "2026-12-25T00:00:00",
            "window_end": "2026-12-25T12:00:00",
        },
        candidates=[cand],
        decisions=[
            {"decision": "MORE_CHECKS", "name": "Asha", "name_verified": False, "note": pua_note, "at": "2026-12-25T10:05:00Z"}
        ],
    )
    md = generate_markdown_report(inv)
    assert "\n## Injected" not in md
    assert "](https://evil.example)" not in md
    assert "<b>bad</b>" not in md

    rendered = []
    real_para = platypus.Paragraph

    def capture(*args, **kw):
        p = real_para(*args, **kw)
        rendered.append(p.getPlainText())
        return p

    monkeypatch.setattr(platypus, "Paragraph", capture)
    generate_pdf_report(inv, str(tmp_path / "escape.pdf"))
    pdf_plain = "\n".join(rendered)
    assert "\ue021\ue03c" in pdf_plain
    assert "slash\\*star" in pdf_plain
    assert "MV [x](https://evil.example) <b>bad</b> ## Injected" in pdf_plain
