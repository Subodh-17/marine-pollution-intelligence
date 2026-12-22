"""
Spill zone provider: retrieves detected oil spill polygons from active investigations
and persisted database records.
"""
from __future__ import annotations

from typing import List
from app.routing.models import SpillAvoidanceZone
from app.investigation.orchestrator import _STORE, get_investigation
from app.persistence import db as _db
from app.investigation.policy import (
    STATUS_BELOW_MIN_AREA,
    STATUS_DEMO_SCENE,
    STATUS_INVALID_TIMESTAMP,
    STATUS_NO_AIS,
    STATUS_PERMITTED,
    STATUS_STALE_AIS,
    STATUS_UNCERTAIN,
)

# Navigation-hazard policy (allow-list, fail closed).
#
# The attribution policy (app/investigation/policy.py) runs its oil-presence
# gates first - empty mask, LOOKALIKE, NO_OIL - and only then the
# attribution-specific gates. So every status that comes AFTER those gates
# still means "the scene was classified as oil"; it only says vessel
# attribution was withheld. Those remain navigation hazards:
#   - confirmed oil: attribution permitted, or withheld only for AIS/timestamp
#     reasons, AND the trained model gave the verdict on an uploaded image;
#   - precautionary: ambiguous (no positive oil verdict of at least 50%) or
#     below the attribution minimum area - kept as hazards because avoiding a
#     possible slick is the safe navigational default, but labelled as such.
#     An oil verdict from any other detector is precautionary too;
#   - demo: the built-in slick, shown only when its own investigation is open.
# Anything else - LOOKALIKE, NO_OIL, EMPTY_MASK, NOT_RUN, a missing status
# (pre-gating legacy rows) or a status this code does not recognise - is
# NOT a hazard.
HAZARD_CONFIRMED_OIL = "CONFIRMED_OIL"
HAZARD_PRECAUTIONARY = "PRECAUTIONARY_UNCONFIRMED"
HAZARD_DEMO = "DEMO_SCENARIO"

_CONFIRMED_OIL_STATUSES = frozenset({
    STATUS_PERMITTED,
    "CONFIRMED_OIL_ATTRIBUTION",  # legacy name for ATTRIBUTION_PERMITTED in older persisted rows
    STATUS_INVALID_TIMESTAMP,
    STATUS_STALE_AIS,
    STATUS_NO_AIS,
    STATUS_DEMO_SCENE,
})
_PRECAUTIONARY_STATUSES = frozenset({STATUS_UNCERTAIN, STATUS_BELOW_MIN_AREA})
_NON_OIL_SCENE_CLASSES = frozenset({"LOOKALIKE", "NO_OIL"})


def classify_navigation_hazard(inv_dict: dict) -> tuple[str | None, str | None]:
    """Returns (hazard_basis, gating_status). hazard_basis is None when the
    investigation must not be used as a route hazard."""
    sat = inv_dict.get("satellite") or {}
    gating_status = (sat.get("attribution_gating") or {}).get("status") or sat.get("attribution_status")
    if sat.get("geolocation_is_assumed"):  # nobody knows where it is, so no area can be avoided
        return None, gating_status
    oil_status = (sat.get("scene_classification") or {}).get("oil_status")
    if oil_status in _NON_OIL_SCENE_CLASSES:
        return None, gating_status
    if gating_status not in _CONFIRMED_OIL_STATUSES | _PRECAUTIONARY_STATUSES:
        return None, gating_status
    if inv_dict.get("mode") != "real_satellite":
        return HAZARD_DEMO, gating_status
    if gating_status in _CONFIRMED_OIL_STATUSES and sat.get("detector_provenance") == "ML_REAL_ZENODO_TRAINED":
        return HAZARD_CONFIRMED_OIL, gating_status
    return HAZARD_PRECAUTIONARY, gating_status


def _zone_from(inv_id: str, inv_dict: dict, name_prefix: str) -> SpillAvoidanceZone | None:
    geo = (inv_dict.get("satellite") or {}).get("geometry")
    if not (geo and geo.get("polygon_latlon") and len(geo["polygon_latlon"]) >= 3):
        return None
    basis, gating_status = classify_navigation_hazard(inv_dict)
    if basis is None:
        return None
    name = f"{name_prefix} {inv_id[:8]}"
    if basis == HAZARD_PRECAUTIONARY:
        name += " (precautionary - oil not confirmed)"
    elif basis == HAZARD_DEMO:
        name = f"Demo slick, not real: {inv_id[:8]}"
    return SpillAvoidanceZone(
        id=f"inv_{inv_id}",
        name=name,
        polygon_latlon=geo["polygon_latlon"],
        buffer_nm=2.0,
        centroid_lat=geo.get("centroid_lat"),
        centroid_lon=geo.get("centroid_lon"),
        area_km2=geo.get("area_km2"),
        active=True,
        hazard_basis=basis,
        attribution_status=gating_status,
    )


def resolve_active_spill_zones(
    investigation_id: str | None = None,
    owner: str | None = None,
) -> List[SpillAvoidanceZone]:
    """
    Discovers detected spill polygons from:
    1. Specifically requested investigation ID if provided.
    2. Any active in-memory or persisted investigations with detected slick geometries
       (scoped to `owner` when provided), except demo slicks.
    An empty list means no hazard is on record; nothing is ever made up.

    Paths 1 and 2 apply the same navigation-hazard allow-list
    (`classify_navigation_hazard`), so Lookalike/No-Oil/unknown scenes are
    never returned as hazards, even when requested explicitly.
    """
    zones: List[SpillAvoidanceZone] = []
    seen_ids = set()

    # If specific investigation requested, return strictly its geometry (never substitute demo data)
    if investigation_id:
        inv = get_investigation(investigation_id)
        if inv:
            if owner is not None and getattr(inv, "owner", "anonymous") != owner:
                return []
            inv_dict = inv.to_dict() if hasattr(inv, "to_dict") else inv
            zone = _zone_from(investigation_id, inv_dict, "Spill: Investigation")
            if zone is not None:
                zones.append(zone)
        return zones

    # Check in-memory store
    try:
        for inv_id, inv in list(_STORE.items()):
            if inv_id in seen_ids:
                continue
            if owner is not None and getattr(inv, "owner", "anonymous") != owner:
                continue
            inv_dict = inv.to_dict() if hasattr(inv, "to_dict") else inv
            zone = _zone_from(inv_id, inv_dict, "Active Slick: Inv")
            if zone is not None and zone.hazard_basis != HAZARD_DEMO:
                zones.append(zone)
                seen_ids.add(inv_id)
                if len(zones) >= 5:
                    break
    except Exception:
        pass

    # Check persisted database investigations if more zones are needed (Section 6 & Phase 4 persistence requirement)
    if len(zones) < 5:
        try:
            persisted_list = _db.list_investigations(owner=owner, limit=10)
            for item in persisted_list:
                inv_id = item.get("id")
                if not inv_id or inv_id in seen_ids:
                    continue
                inv_data = _db.load_investigation(inv_id)
                if not inv_data:
                    continue
                if owner is not None and inv_data.get("_owner") != owner:
                    continue
                zone = _zone_from(inv_id, inv_data, "Persisted Slick: Inv")
                if zone is not None and zone.hazard_basis != HAZARD_DEMO:
                    zones.append(zone)
                    seen_ids.add(inv_id)
                    if len(zones) >= 5:
                        break
        except Exception:
            pass

    return zones
