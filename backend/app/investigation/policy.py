"""
Centralized Vessel Attribution Eligibility & Safety Policy.
Enforces fail-closed safeguards across all investigation pipelines and API endpoints:
- Orchestration pipeline (orchestrator.py)
- Sub-analysis endpoints (/api/ais/analyze, /api/attribution/analyze)
- Custom upload & manual mask evaluation

SCIENTIFIC CONTRACT (ML Audit §3 & Phase 2 Priority 5):
Ungated attribution falsely flagged 34% of Lookalike/No-Oil scenes with accused vessels.
This policy guarantees fail-closed abstention when:
1. Scene classifier indicates Lookalike or No-Oil (on the test scenes the whole app still called 4.2% [12 of 285] of the scenes without oil "Oil")
2. Mask is empty, malformed, or below configurable minimum area threshold
3. Temporal correlation timestamps are missing or stale
4. The scene lacks a positive oil verdict (LIKELY_OIL with P(Oil) >= 0.50), routing to human review
5. No real AIS data covers the scene (synthetic demo vessels are never paired with real imagery)
6. The slick is the built-in demo and the vessels are real (nobody may be suspected of an invented spill)

Terminology strictly adheres to non-defamatory phrasing ("candidate vessel", "spatio-temporal association").
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
import numpy as np

from app.config import get_settings
from app.logging_config import get_logger

_log = get_logger("policy")

STATUS_PERMITTED = "ATTRIBUTION_PERMITTED"
STATUS_LOOKALIKE = "ABSTAINED_LOOKALIKE"
STATUS_NO_OIL = "ABSTAINED_NO_OIL"
STATUS_EMPTY_MASK = "ABSTAINED_EMPTY_MASK"
STATUS_BELOW_MIN_AREA = "ABSTAINED_BELOW_MIN_AREA"
STATUS_UNCERTAIN = "REVIEW_REQUIRED_UNCERTAIN"
STATUS_INVALID_TIMESTAMP = "ABSTAINED_INVALID_TIMESTAMP"
STATUS_STALE_AIS = "ABSTAINED_STALE_AIS"
STATUS_NO_AIS = "ABSTAINED_NO_AIS_DATA"
STATUS_DEMO_SCENE = "ABSTAINED_DEMO_SCENE"

NO_AIS_REASON = (
    "No real AIS data is available for this satellite scene, so no vessels were evaluated. "
    "Synthetic demo vessels are never paired with real imagery."
)
CLASSICAL_REVIEW_NOTE = (
    "Needs human review: only the trained model on a two-band (VV and VH) radar image can give an Oil verdict. "
    "The classical detector found an oil-like dark area, but it cannot confirm oil."
)


def has_ais_for_scene(mode: Optional[str], ais_source: Optional[str]) -> bool:
    """An uploaded image has ship data only when the user's own file covers it."""
    return mode != "real_satellite" or ais_source == "USER_UPLOADED_CSV"


def is_real_ais_on_demo_scene(mode: Optional[str], ais_source: Optional[str]) -> bool:
    """Every mode except real_satellite analyses the built-in demo slick."""
    return mode != "real_satellite" and "SYNTHETIC" not in (ais_source or "")


def send_classical_oil_to_review(mode: Optional[str], detector_provenance: Optional[str], scene_classification: Any) -> bool:
    """Turns a classical "Oil" verdict on an uploaded image into "Uncertain", in place. Returns whether it did."""
    if (
        mode != "real_satellite"
        or not str(detector_provenance or "CLASSICAL").startswith("CLASSICAL")
        or not isinstance(scene_classification, dict)
        or scene_classification.get("oil_status") != "LIKELY_OIL"
    ):
        return False
    scene_classification.update(
        label="Uncertain", canonical_label="Uncertain", oil_status="UNCERTAIN",
        reasoning=f"{CLASSICAL_REVIEW_NOTE} {scene_classification.get('reasoning') or ''}".strip(),
    )
    return True


@dataclass
class AttributionEligibility:
    eligible: bool
    status: str
    reason: str
    mask_pixels: int = 0
    min_required_pixels: int = 250
    oil_status: Optional[str] = None
    oil_probability: Optional[float] = None
    evidence_provenance: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "eligible": self.eligible,
            "status": self.status,
            "reason": self.reason,
            "mask_pixels": self.mask_pixels,
            "min_required_pixels": self.min_required_pixels,
            "oil_status": self.oil_status,
            "oil_probability": self.oil_probability,
            "evidence_provenance": self.evidence_provenance,
        }


def evaluate_attribution_eligibility(
    scene_classification: Optional[Dict[str, Any]] = None,
    mask: Optional[np.ndarray] = None,
    observed_time: Optional[datetime] = None,
    min_mask_area_px: Optional[int] = None,
    ais_records: Optional[List[Any]] = None,
    max_ais_staleness_hours: float = 72.0,
    mask_pixels: Optional[int] = None,
    ais_available: bool = True,
    real_ais_on_demo_scene: bool = False,
    no_ais_reason: str = NO_AIS_REASON,
) -> AttributionEligibility:
    """Evaluates whether vessel attribution is safe and permitted.
    Guarantees fail-closed behavior across all input modes.
    """
    settings = get_settings()
    min_px = min_mask_area_px if min_mask_area_px is not None else settings.min_attribution_mask_px

    # Calculate mask pixels safely
    if mask_pixels is None:
        mask_pixels = 0
        if mask is not None:
            try:
                if isinstance(mask, np.ndarray):
                    mask_pixels = int(np.sum(mask > 0))
            except Exception:
                mask_pixels = 0

    oil_status = None
    oil_prob = None
    if isinstance(scene_classification, dict):
        oil_status = scene_classification.get("oil_status") or scene_classification.get("predicted_class")
        probs = scene_classification.get("probabilities") or scene_classification.get("class_probabilities")
        if isinstance(probs, dict):
            oil_prob = probs.get("Oil")

    # Standard evidence provenance structure
    provenance = {
        "observed_location_verified": mask_pixels > 0,
        "computed_trajectory": "hindcast_advection_model",
        "model_inference": "SceneClassifierV2_TwoNetworkOutline" if scene_classification else "classical_dark_spot",
        "candidate_association": "spatio_temporal_correlation_index",
        "human_reviewed_conclusion": False,
        "attribution_policy": "SIH26143_FAIL_CLOSED_V2",
    }

    # 1. Gate on Empty Mask
    if mask_pixels == 0:
        return AttributionEligibility(
            eligible=False,
            status=STATUS_EMPTY_MASK,
            reason="No verified slick pixels detected in SAR scene. Vessel attribution is safely abstained.",
            mask_pixels=0,
            min_required_pixels=min_px,
            oil_status=oil_status,
            oil_probability=oil_prob,
            evidence_provenance=provenance,
        )

    # 2. Gate on Scene Classification Lookalike
    if oil_status == "LOOKALIKE":
        return AttributionEligibility(
            eligible=False,
            status=STATUS_LOOKALIKE,
            reason=(
                "Radar feature identified as oceanographic Lookalike (e.g. biogenic film, low wind, "
                "internal waves). Fail-closed safety gate prevents false accusations against commercial traffic."
            ),
            mask_pixels=mask_pixels,
            min_required_pixels=min_px,
            oil_status=oil_status,
            oil_probability=oil_prob,
            evidence_provenance=provenance,
        )

    # 3. Gate on Scene Classification No-Oil
    if oil_status == "NO_OIL":
        return AttributionEligibility(
            eligible=False,
            status=STATUS_NO_OIL,
            reason=(
                "Scene classified as clean open water (No-Oil). Isolated dark pixels represent noise or "
                "sub-threshold clutter. Vessel attribution is barred."
            ),
            mask_pixels=mask_pixels,
            min_required_pixels=min_px,
            oil_status=oil_status,
            oil_probability=oil_prob,
            evidence_provenance=provenance,
        )

    # 4. Gate on Minimum Mask Area (Noise / Speckle artifact rejection)
    if mask_pixels < min_px:
        return AttributionEligibility(
            eligible=False,
            status=STATUS_BELOW_MIN_AREA,
            reason=(
                f"Segmented region ({mask_pixels} px) is below minimum attribution threshold ({min_px} px). "
                "Micro-patches lack sufficient geometric continuity for spatiotemporal drift correlation."
            ),
            mask_pixels=mask_pixels,
            min_required_pixels=min_px,
            oil_status=oil_status,
            oil_probability=oil_prob,
            evidence_provenance=provenance,
        )

    # 5. Allow-list: only a positive oil verdict passes; missing, unknown or NaN values go to review
    if not (oil_status == "LIKELY_OIL" and isinstance(oil_prob, (int, float)) and oil_prob >= 0.50):
        return AttributionEligibility(
            eligible=False,
            status=STATUS_UNCERTAIN,
            reason=(
                f"Scene classification is ambiguous (verdict {oil_status or 'missing'}, oil probability "
                f"{oil_prob if oil_prob is not None else 'missing'}). Candidate scoring needs a positive oil "
                "verdict of at least 50%; analyst review required."
            ),
            mask_pixels=mask_pixels,
            min_required_pixels=min_px,
            oil_status=oil_status,
            oil_probability=oil_prob,
            evidence_provenance=provenance,
        )

    # 6. Gate on AIS availability
    if not ais_available:
        return AttributionEligibility(
            eligible=False,
            status=STATUS_NO_AIS,
            reason=no_ais_reason,
            mask_pixels=mask_pixels,
            min_required_pixels=min_px,
            oil_status=oil_status,
            oil_probability=oil_prob,
            evidence_provenance=provenance,
        )
    if real_ais_on_demo_scene:
        return AttributionEligibility(
            eligible=False,
            status=STATUS_DEMO_SCENE,
            reason="This slick is the built-in demo, not a real spill, so real vessels are not scored against it.",
            mask_pixels=mask_pixels,
            min_required_pixels=min_px,
            oil_status=oil_status,
            oil_probability=oil_prob,
            evidence_provenance=provenance,
        )

    # 7. Gate on Observation Timestamp
    if observed_time is None:
        return AttributionEligibility(
            eligible=False,
            status=STATUS_INVALID_TIMESTAMP,
            reason="Missing observation timestamp. Spatio-temporal vessel correlation cannot be computed.",
            mask_pixels=mask_pixels,
            min_required_pixels=min_px,
            oil_status=oil_status,
            oil_probability=oil_prob,
            evidence_provenance=provenance,
        )

    # 8. Gate on Stale AIS Data (if AIS records provided)
    if ais_records:
        try:
            valid_pings = [r for r in ais_records if getattr(r, "timestamp", None) is not None]
            obs_utc = observed_time.replace(tzinfo=timezone.utc) if observed_time.tzinfo is None else observed_time
            closest_hours = min(
                abs((p.timestamp.replace(tzinfo=timezone.utc) if p.timestamp.tzinfo is None else p.timestamp) - obs_utc).total_seconds()
                for p in valid_pings
            ) / 3600.0
        except Exception as exc:
            _log.warning("ais_time_gap_not_computed", extra={"error": type(exc).__name__})
            closest_hours = None
        if closest_hours is None or closest_hours > max_ais_staleness_hours:
            return AttributionEligibility(
                eligible=False,
                status=STATUS_STALE_AIS,
                reason=(
                    "AIS timestamps could not be checked against the observation time."
                    if closest_hours is None else
                    f"Nearest available AIS ping is {closest_hours:.1f} hours away from observation "
                    f"(exceeds maximum allowed staleness of {max_ais_staleness_hours:.0f} hours)."
                ),
                mask_pixels=mask_pixels,
                min_required_pixels=min_px,
                oil_status=oil_status,
                oil_probability=oil_prob,
                evidence_provenance=provenance,
            )

    # All safety gates passed
    return AttributionEligibility(
        eligible=True,
        status=STATUS_PERMITTED,
        reason="The scene has a positive oil verdict, a large enough slick and matching times. Candidate scoring permitted.",
        mask_pixels=mask_pixels,
        min_required_pixels=min_px,
        oil_status=oil_status,
        oil_probability=oil_prob,
        evidence_provenance=provenance,
    )


def apply_current_policy(data: Dict[str, Any]) -> None:
    """Brings a stored investigation in line with today's rules, in place, so results saved by an
    older version cannot name vessels or confirm oil that would be withheld now."""
    sat = data.get("satellite") or {}
    ais = data.get("ais_summary") or {}
    mode = data.get("mode")
    classification = sat.get("scene_classification")
    reviewed = send_classical_oil_to_review(mode, sat.get("detector_provenance"), classification)
    if reviewed:
        sat["canonical_verdict"] = "Uncertain"
        sat["detection_notes"] = [CLASSICAL_REVIEW_NOTE, *(sat.get("detection_notes") or [])]

    if mode == "real_satellite" and "SYNTHETIC" in (ais.get("ais_source") or ""):
        ais.update(ais_source="NOT_RUN", reference_dataset=NO_AIS_REASON, excluded_vessels=[])
        ais.update({k: 0 for k in ("total_raw_records", "cleaned_records", "within_spatial_filter",
                                   "within_final_filter", "unique_vessels_in_window") if k in ais})
        if data.get("data_sources"):
            data["data_sources"]["ais"] = "MarineCadastre AIS (reference schema) -> NOT_RUN"

    stored = sat.get("attribution_gating") or {}
    stored_status = stored.get("status") or sat.get("attribution_status")
    if not (reviewed or data.get("candidates") or stored_status in (STATUS_PERMITTED, "CONFIRMED_OIL_ATTRIBUTION")):
        return
    observed = sat.get("observed_time") or ((data.get("drift") or {}).get("observed") or {}).get("timestamp")
    try:
        observed_time = datetime.fromisoformat(observed)
    except (TypeError, ValueError):
        observed_time = None
    result = evaluate_attribution_eligibility(
        scene_classification=classification,
        mask_pixels=int((sat.get("geometry") or {}).get("area_px") or 0),
        observed_time=observed_time,
        ais_available=has_ais_for_scene(mode, ais.get("ais_source")),
        real_ais_on_demo_scene=is_real_ais_on_demo_scene(mode, ais.get("ais_source")),
    )
    if result.eligible:
        return
    data["candidates"] = []
    sat["attribution_status"] = result.status
    sat["attribution_gating"] = {**stored, "gated": True, "status": result.status, "reason": result.reason,
                                 "oil_status": result.oil_status}
    ais.update(attribution_status=result.status, attribution_gated=True, attribution_decision_reason=result.reason)
