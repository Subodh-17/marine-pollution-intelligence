"""
Investigation report generator (Section 31).

Produces a Markdown report (source of truth) and a PDF rendering of it.
Content is generated entirely from the `Investigation` result object - no
values are invented here. Language follows Section 19 (never asserts proven
causation) and Section 37 (states limitations explicitly).
"""
from __future__ import annotations

import re

from app.investigation.orchestrator import Investigation

# Plain wording for the codes stored with an investigation. The screen and the PDF both show this text.
_LABELS = {
    "SYNTHETIC_DEMO": "Simulated demonstration data",
    "USER_UPLOADED_REAL_IMAGE": "Uploaded satellite image",
    "USER_UPLOADED_CSV": "Uploaded AIS file",
    "LIVE_AIS": "Live AIS provider",
    "LIVE_AIS_UNAVAILABLE_FALLBACK_SYNTHETIC": "Simulated demonstration data (live AIS was not available)",
    "NOT_RUN": "Not run",
    "REAL_OPEN_METEO": "Open-Meteo",
    "PARTIAL_REAL": "Open-Meteo (wind only)",
    "REAL_MET_NORWAY": "MET Norway",
    "REAL": "Configured weather provider",
    "MIXED": "More than one source",
    "UNAVAILABLE": "Not available",
    "CLASSICAL_DARK_SPOT": "Classical dark-spot detection",
    "CLASSICAL_DARK_SPOT_ML_FALLBACK": "Classical dark-spot detection (the trained model gave no usable result)",
    "hybrid_dark_spot_morphology": "Dark-spot threshold and shape analysis",
    "ML_REAL_ZENODO_TRAINED": "Model trained on real Sentinel-1 images (Zenodo)",
    "ML_PROTOTYPE_SYNTHETIC_TRAINED": "Prototype model trained on simulated images",
    "LIKELY_OIL": "Model prediction: likely oil (not human-confirmed)",
    "NO_OIL": "Model prediction: no oil (not human-confirmed)",
    "LOOKALIKE": "Model prediction: possible look-alike (not human-confirmed)",
    "UNCERTAIN": "Model prediction: uncertain — needs human review",
}
# Codes also appear inside stored sentences. Single words such as REAL are left alone there.
_CODE_IN_TEXT = re.compile(r"\b(" + "|".join(code for code in _LABELS if "_" in code) + r")\b")

_PROVIDERS = {
    "OPEN_METEO_NOAA_GFS_ECMWF": "Open-Meteo (NOAA GFS / ECMWF)",
    "MET_NORWAY_ECMWF": "MET Norway (ECMWF)",
    "OPEN_METEO_COPERNICUS_CMEMS": "Copernicus Marine, via Open-Meteo",
    "COPERNICUS_CMEMS": "Copernicus Marine, via Open-Meteo",
    "OPEN_METEO_MARINE": "Open-Meteo Marine",
    "CUSTOM_LIVE_HTTP": "Configured weather provider",
    "SYNTHETIC_TRIGONOMETRIC_DEMO": "Simulated demonstration data",
}


def _provider(code: str | None) -> str:
    return _PROVIDERS.get(code, code or "source not recorded")


def _reading(text: str, value: float | None, provider: str | None) -> str:
    if value is None:
        return "Not recorded" if provider == "NOT_RECORDED" else "Not available"
    return f"{text} — {_provider(provider)}"


def _valid_time(env: dict) -> str:
    # MET Norway wind can be up to 3 hours away from the hour used for currents and waves.
    wind_only = env.get("current_speed_ms") is None or env.get("wind_provider") == "MET_NORWAY_ECMWF"
    valid = env.get("data_valid_time")
    return f"{'Wind data' if wind_only else 'Data'} valid for: " + (f"{valid[:16].replace('T', ' ')} UTC" if valid else "not recorded")


def _data_used(sat: dict, env: dict | None, drift: dict, ais: dict, unknown: str | None) -> list[str]:
    lines = [f"Satellite scene: {_LABELS.get(sat['source'], sat['source'])}."]
    if not env:
        lines.append(f"Wind, current and wave data were not requested: {unknown or 'no slick was detected.'}")
    elif env.get("wind_speed_ms") is None:
        lines.append("Wind, current and wave data were not available, so no drift was calculated.")
    else:
        readings = [
            (name, env.get(value), env.get(provider)) for name, value, provider in (
                ("wind", "wind_speed_ms", "wind_provider"),
                ("ocean currents", "current_speed_ms", "current_provider"),
                ("wave height", "wave_height_m", "wave_provider"),
            )
        ]
        lines.append(
            "Weather and sea data used: "
            + "; ".join(f"{name} from {_provider(provider)}" for name, value, provider in readings if value is not None)
            + f". {_valid_time(env)}."
        )
        for state, wording in ((False, "Not available for this run"), (True, "Not recorded when this case was saved")):
            names = [n for n, value, provider in readings if value is None and (provider == "NOT_RECORDED") is state]
            if names:
                lines.append(f"{wording}: {', '.join(names)}.")
    if drift.get("drift_status") == "DEGRADED_PARTIAL_WIND":
        lines.append("Ocean currents are missing from some or all of the drift track (see Section 7).")
    source = ais.get("ais_source")
    lines.append("Ship data: not used." if source == "NOT_RUN" else f"Ship data: {_LABELS.get(source, source)}.")
    return lines


def _origin_regions(drift: dict) -> str:
    """The origin regions and what they rest on; empty for cases saved before the ensemble existed."""
    e, p = drift.get("ensemble"), drift["probable_origin"]
    if not e or p.get("region_50_km2") is None or p.get("region_90_km2") is None:
        return ""
    low, high = e["wind_factor_range"]
    unknown = f" ({e['current_unknown_ms']} m/s for the {e['hours_without_current']:g} h traced back without a current of their own)" if e.get("hours_without_current") else ""
    return (
        f"**Origin region if released then:** {p['region_50_km2']:.0f} km² holds 50% and {p['region_90_km2']:.0f} km² holds 90% of {e['members']} model runs  \n"
        f"**What varies between runs:** wind factor {low:.0%} to {high:.0%}, turn {e['deflection_range_deg'][0]:.0f}° to {e['deflection_range_deg'][1]:.0f}°, "
        f"current error {e['current_error_ms']} m/s{unknown}, wind error {e['wind_error_ms']} m/s (standard deviations), spreading {e['diffusion_m2s']:.0f} m²/s  \n"
        "**Limit:** the regions show the spread of the model. They were not checked against real drifters or spills and are not a measured probability.  \n"
    )


def _fmt_pt(p: dict) -> str:
    if p["label"] == "OBSERVED":
        return f"OBSERVED ({p['timestamp']}): {p['lat']:.4f}, {p['lon']:.4f}"
    return f"{p['label']} ({p['timestamp']}): {p['lat']:.4f}, {p['lon']:.4f}  [uncertainty ~{p['uncertainty_km']} km]"


# Detector-aware confidence wording (see MODEL_CARD.md "ML confidence must
# be honest"): the confidence NUMBER's actual mechanism differs by which
# detector produced the final result, so the report must never caption a
# classical heuristic score as if it were an ML softmax score, or vice versa
# - and a fallback result must say so explicitly, not read as if the ML
# model itself produced it.
_CONFIDENCE_WORDING = {
    "CLASSICAL_DARK_SPOT": "heuristic score",
    "ML_PROTOTYPE_SYNTHETIC_TRAINED": "model score",
    "ML_REAL_ZENODO_TRAINED": "model score",
    "CLASSICAL_DARK_SPOT_ML_FALLBACK": "heuristic classical score (ML fallback)",
}
_CONFIDENCE_WORDING_LONG = {
    "CLASSICAL_DARK_SPOT": (
        "heuristic detection confidence — a 0–100% plausibility index (elongation, texture, "
        "solidity, size) from the classical dark-spot detector, not the chance "
        "that it is right"
    ),
    "ML_PROTOTYPE_SYNTHETIC_TRAINED": (
        "model score — the prototype classifier's own output, not the chance that it is right, "
        "and the model is not validated on real Sentinel-1 data (see Model Card)"
    ),
    "ML_REAL_ZENODO_TRAINED": (
        "model score — the classifier's own output, not the chance that it is right; the model was "
        "trained on the real Zenodo Sentinel-1 SAR Oil Spill Dataset (see Model Card §6b)"
    ),
    "CLASSICAL_DARK_SPOT_ML_FALLBACK": (
        "heuristic classical detection confidence — ML detection was requested but did not "
        "produce a usable result, so the classical detector's heuristic score is reported "
        "instead (see the explicit fallback reason in Section 2/3 detection notes)"
    ),
}


def _confidence_wording(detector_provenance: str) -> str:
    return _CONFIDENCE_WORDING.get(detector_provenance, "heuristic score")


def _confidence_wording_long(detector_provenance: str) -> str:
    return _CONFIDENCE_WORDING_LONG.get(
        detector_provenance,
        "heuristic detection confidence — a 0–100% plausibility index, not the chance "
        "that it is right",
    )


def _image_time(sat: dict) -> str:
    if "observed_time" not in sat:
        return "not recorded"  # saved before image times were kept, when the upload time was used
    if not sat["observed_time"]:
        return "unknown"
    source = {"entered_by_user": "entered by the user", "file": "read from the file"}.get(sat["observed_time_source"], "demo scenario")
    return f"{sat['observed_time'].replace('T', ' ')} UTC ({source})"


_DECISIONS = {"OIL_CONFIRMED": "Oil spill confirmed", "NOT_OIL": "Not an oil spill", "MORE_CHECKS": "More checks needed"}
_PUNCTUATION = r"([!-/:-@\[-`{-~])"


def _decision_by(d: dict) -> str:
    return f"{d['name']} ({'signed in' if d['name_verified'] else 'name not verified'})"


def _plain_md(text: str) -> str:
    # Typed by a visitor or read from an uploaded file, so none of it may act as formatting, a link, or a heading.
    return re.sub(_PUNCTUATION, r"\\\1", " ".join(str(text).splitlines()))


def _decision_line(d: dict) -> str:
    note = f" Note: {_plain_md(d['note'])}" if d["note"] else ""
    return f"**{_DECISIONS[d['decision']]}**, {_plain_md(_decision_by(d))}, {d['at'][:16].replace('T', ' ')} UTC.{note}"


def generate_markdown_report(inv: Investigation) -> str:
    sat = inv.satellite
    geo = sat.get("geometry") or {}
    age = sat.get("age_estimate") or {}
    env = inv.environment
    drift = inv.drift
    unknown = {
        "LOCATION_UNKNOWN": "the scene's location is unknown.", "TIME_UNKNOWN": "the image time is unknown.",
    }.get(drift.get("drift_status"))
    ais = inv.ais_summary
    candidates = inv.candidates

    lines = []
    lines.append("# MARINE POLLUTION INTELLIGENCE INVESTIGATION REPORT")
    lines.append(f"\n**Investigation ID:** {inv.id}  \n**Generated:** {str(inv.created_at)[:16].replace('T', ' ')} UTC  \n**Mode:** {inv.mode}\n")

    lines.append("## Decision by a person")
    if inv.decisions:
        lines.append(_decision_line(inv.decisions[0]))
        lines.append(
            "\nThis is that person's opinion about the slick. It does not change the software's findings below, "
            "and it is not a finding against any ship."
        )
        if inv.decisions[1:]:
            lines.append("\nEarlier decisions:\n")
            lines.extend(f"- {_decision_line(d)}" for d in inv.decisions[1:])
    else:
        lines.append("No person has recorded a decision on this case. No human review or confirmation has occurred; everything below comes from the software.")

    detector_provenance = sat.get("detector_provenance", "CLASSICAL_DARK_SPOT")
    scene_classification = sat.get("scene_classification")

    lines.append("\n---\n## 1. Incident Overview")
    if scene_classification and scene_classification.get("oil_status") not in (None, "LIKELY_OIL"):
        # Phase 3 safety requirement: this must be impossible to miss, and
        # must appear even when a segmentation mask was also produced (see
        # app/ml/detector.py's scene_classification docstring for why the
        # two can disagree).
        verdict = scene_classification["oil_status"]
        verdict_wording = {
            "NO_OIL": "**NO OIL** - the scene classifier does not consider this scene to contain oil",
            "LOOKALIKE": "**SAR LOOK-ALIKE / UNCERTAIN TARGET** - a SAR dark-region anomaly consistent with a "
                          "non-oil cause (e.g. low-wind area, ship wake, natural slick, rain), not a confirmed "
                          "or likely oil spill",
            "UNCERTAIN": "**NEEDS HUMAN REVIEW** - the detector could not "
                          "reliably assign any of Oil / No-Oil / Lookalike",
        }.get(verdict, _LABELS.get(verdict, verdict))
        lines.append(
            f"> **Scene classification verdict: {verdict_wording}** "
            f"(classifier: {scene_classification['label']}, {_confidence_wording(detector_provenance)} "
            f"{scene_classification['confidence']*100:.1f}%). This applies regardless of whether a segmentation mask is shown below - a "
            f"segmentation mask being present does NOT override this verdict."
        )
    if sat.get("geometry"):
        lines.append(
            f"An oil-slick-like feature was detected in this SAR scene (source: {sat['source']}) "
            f"with a {_confidence_wording(detector_provenance)} of **{sat['confidence']*100:.1f}%**. "
            f"This report documents the automated detection, drift reconstruction, "
            f"and AIS-based candidate-vessel analysis performed for this incident. "
            f"**All findings below are decision-support indicators, not a legal "
            f"determination of fault.**"
        )
        if detector_provenance == "CLASSICAL_DARK_SPOT_ML_FALLBACK":
            fallback_notes = [n for n in sat.get("detection_notes", []) if n.startswith("ML_") or "fallback" in n.lower()]
            lines.append(
                "\n> **ML fallback notice:** ML detection was requested for this scene but did "
                "not produce a usable result, so the classical detector's output is reported "
                "above instead. " + (fallback_notes[0] if fallback_notes else "See Section 2/3 detection notes for the specific reason.")
            )
    else:
        lines.append(
            f"No oil-slick-like feature was detected in this SAR scene (source: {sat['source']}) above "
            f"the detector's plausibility threshold. No hindcast, origin estimate, or AIS "
            f"attribution analysis was performed, since none of those steps have a valid "
            f"location or time to anchor to without a detected slick. See Section 3 for "
            f"detector notes."
        )

    lines.append("\n## 2. Satellite Observation")
    lines.append(
        f"- Data source: {sat['source']} (reference dataset: {sat['dataset_reference']})\n"
        f"- Detection method: {sat['method']}\n"
        f"- Geolocation source: **{sat.get('geolocation_source', 'assumed_center_coordinates')}**"
        f"{' (set by the simulated scenario, not read from a file)' if sat.get('geolocation_source') == 'synthetic_demo_scene' else ' (assumed/approximate, not read from the file)' if sat.get('geolocation_is_assumed') else ' (read from the file' + chr(39) + 's embedded GeoTIFF tags)'}\n"
        f"- Image taken: **{_image_time(sat)}**\n"
        f"- Notes: " + "; ".join(sat.get("detection_notes", [])[:5])
    )

    lines.append("\n## 3. Oil Slick Detection")
    lines.append(
        f"Detection confidence ({_confidence_wording_long(detector_provenance)}): "
        f"**{sat['confidence']*100:.1f}%**"
    )
    lines.append(f"Detector provenance: **{detector_provenance}**")
    lines.append(f"Processing method: **{sat.get('method', 'n/a')}**")
    if scene_classification:
        lines.append(
            f"Scene classification: **{scene_classification['label']}** "
            f"({_confidence_wording(detector_provenance)} {scene_classification['confidence']*100:.1f}%) -> "
            f"**{_LABELS.get(scene_classification['oil_status'], scene_classification['oil_status'])}**  \n"
            f"Class scores: " + ", ".join(
                f"{k} {v*100:.1f}%" for k, v in scene_classification["probabilities"].items()
            )
        )
        if scene_classification.get("score_reliability"):
            lines.append(f"\nHow reliable is this score? {scene_classification['score_reliability']}")
    else:
        lines.append("Scene classification: not available (no model verdict or human review recorded).")

    model_info = sat.get("model_provenance_info")
    if model_info:
        lines.append("\n**Model provenance:**")
        lines.append(f"- Model: {model_info.get('model_name')} (version: {model_info.get('model_version')})")
        lines.append(
            f"- Trained on real Sentinel-1 SAR data: "
            f"**{'Yes' if model_info.get('is_real_data_trained') else 'No'}**"
        )
        lines.append(f"- Training dataset: {model_info.get('dataset_used_for_training')}")
        if model_info.get("dataset_dois"):
            dois = model_info["dataset_dois"]
            lines.append("- Dataset DOIs: " + ", ".join(f"{k}: https://doi.org/{v}" for k, v in dois.items()))
        lines.append(f"- Input channels: {model_info.get('input_channels')}  |  Preprocessing version: `{model_info.get('preprocessing_version')}`")
        if model_info.get("training_date"):
            lines.append(f"- Training date: {model_info.get('training_date')}")
        if model_info.get("dataset_split"):
            lines.append(f"- Dataset split (train/val samples): {model_info['dataset_split']}")
        lines.append(
            "- Evaluation status: "
            + (
                "trained on real data - see this checkpoint's own `evaluation_report.json`/`.md` "
                "(app/ml/evaluate_real.py output) for held-out metrics of the model alone; the accuracy "
                "of the whole app, where it has been measured, is under the limitations below."
                if model_info.get("is_real_data_trained") else
                "not evaluated against real Sentinel-1 SAR data - this checkpoint is a synthetic-"
                "trained prototype (see Model Card §6)."
            )
        )
        if model_info.get("limitations"):
            lines.append("- Model limitations:")
            for lim in model_info["limitations"]:
                lines.append(f"  - {lim}")

    lines.append("\n## 4. Slick Characterisation")
    if drift.get("drift_status") == "LOCATION_UNKNOWN":
        lines.append(
            f"- Size in the image: **{geo['area_px']} pixels**  |  Aspect ratio: {geo['aspect_ratio']}\n"
            f"- Area in km², length, width, orientation and coordinates: **not available, the scene's location is unknown**"
        )
    elif geo:
        area_note = " (rough estimate, see model limitations)" if detector_provenance == "ML_REAL_ZENODO_TRAINED" else ""
        lines.append(
            f"- Area: **{geo['area_km2']} km²**{area_note}\n"
            f"- Length: **{geo['length_km']} km**  |  Width: **{geo['width_km']} km**\n"
            f"- Aspect ratio: {geo['aspect_ratio']}  |  Orientation: {geo['orientation_deg']}°\n"
            f"- Centroid: {geo['centroid_lat']}°, {geo['centroid_lon']}°\n"
            f"- Perimeter: {geo['perimeter_km']} km"
        )
    else:
        lines.append("No slick geometry available.")

    lines.append("\n## 5. Estimated Spill Age")
    if unknown:
        lines.append(f"**Not available, {unknown}**")
    elif not geo or age.get("confidence") in (None, "unavailable"):
        lines.append(f"**{age.get('caveat', 'Age estimate unavailable / low confidence: no slick was characterised.')}**")
    else:
        lines.append(
            f"Estimated age: **~{age['hours']} hours** (range {age['hours_low']}-{age['hours_high']} h). "
            f"Confidence: **{age['confidence']}**. Method: {age['method']}.\n\n"
            f"> {age['caveat']}"
        )

    lines.append("\n## 6. Environmental Conditions")
    if env:
        wind_str = _reading(f"{env.get('wind_speed_ms')} m/s from {env.get('wind_dir_deg')}°", env.get("wind_speed_ms"), env.get("wind_provider"))
        current_str = _reading(f"{env.get('current_speed_ms')} m/s toward {env.get('current_dir_deg')}°", env.get("current_speed_ms"), env.get("current_provider"))
        wave_str = _reading(f"{env.get('wave_height_m')} m", env.get("wave_height_m"), env.get("wave_provider"))
        lines.append(
            f"- Wind: {wind_str}\n"
            f"- Current: {current_str}\n"
            f"- Wave height: {wave_str}\n"
            + (f"- {_valid_time(env)}\n" if env.get("wind_speed_ms") is not None else "")
            + f"- Data source: **{_LABELS.get(env['source'], env['source'])}**"
            + (f" (retrieved: {env['retrieved_at']})" if env.get("retrieved_at") else "")
        )
        if env.get("fallback_reason"):
            lines.append(f"\n> **Why not a higher-priority source:** {env['fallback_reason']}")
    else:
        lines.append("Not evaluated — " + (unknown or "no slick location was available to sample environmental conditions at."))

    lines.append("\n## 7. Hindcast Analysis")
    if drift.get("probable_origin"):
        lines.append("Backward trajectory (oldest to observed):\n")
        for p in drift["backward_track"]:
            lines.append(f"- {_fmt_pt(p)}")
        lines.append(f"- {_fmt_pt(drift['observed'])}" + (f"  [slick radius ~{drift['observed']['uncertainty_km']} km]" if drift.get("ensemble") else ""))
    else:
        lines.append("Not computed — " + (unknown if unknown else "environmental data unavailable." if sat.get("geometry") else "no slick was detected to hindcast from."))
    for note in drift.get("notes", []):
        lines.append(f"\n> {note}")

    lines.append("\n## 8. Oldest Traced Position")
    origin = drift.get("probable_origin")
    if origin:
        lines.append(
            f"**Position:** {origin['lat']}°, {origin['lon']}°  \n"
            f"**Time:** {origin['timestamp']}. The model traces back no further; the oil may have been released at any time since.  \n"
            f"**Confidence:** {drift['origin_confidence']} (falls with the number of hours traced back)  \n"
            + _origin_regions(drift) +
            f"**Environment data source used for drift:** {_LABELS.get(drift['environment_source'], drift['environment_source'])}"
        )
    else:
        lines.append("Not available — " + (unknown if unknown else "environmental data unavailable for drift reconstruction." if sat.get("geometry") else "no slick was detected in this scene."))

    lines.append("\n## 9. Forward Forecast")
    if drift.get("forward_track"):
        for p in drift["forward_track"]:
            lines.append(f"- {_fmt_pt(p)}")
    else:
        lines.append("Not computed — " + (unknown if unknown else "environmental data unavailable for drift forecast." if sat.get("geometry") else "no slick was detected to forecast from."))

    lines.append("\n## 10. AIS Traffic Reconstruction")
    if ais.get("ais_source") == "NOT_RUN":
        lines.append(f"Not run: {ais['reference_dataset']}")
    else:
        lines.append(
            f"- AIS source: **{ais['ais_source']}** (reference: {ais['reference_dataset']})\n"
            f"- Raw records ingested: {ais['total_raw_records']}\n"
            f"- After cleaning: {ais['cleaned_records']}\n"
            f"- Within {ais['search_radius_km']} km of the slick's position at that time, or inside its position range where that is wider: {ais['within_spatial_filter']}\n"
            f"- Of those, in the investigated period: {ais['within_final_filter']}\n"
            f"- Unique vessels in final candidate pool: {ais['unique_vessels_in_window']}\n"
            f"- Investigated period: {ais['window_start']} -> {ais['window_end']}"
        )

    lines.append("\n## 11. Candidate Vessel Analysis")
    if not candidates:
        lines.append("No candidate vessels — AIS attribution was not run for this investigation." if ais.get("ais_source") == "NOT_RUN" else "No candidate vessels found within the search parameters.")
    else:
        lines.append("A high place in this list is a lead, not proof. Ships that are not in the AIS data are not listed.")
    for i, c in enumerate(candidates[:10], start=1):
        cd = c.to_dict()
        lines.append(f"\n### {i}. {_plain_md(cd['vessel_name'] or cd['mmsi'])} (MMSI {_plain_md(cd['mmsi'])}) - Score {cd['final_score']}/100")
        lines.append(f"- Closest distance to the slick's position at that time: {cd['min_distance_km']} km  |  Hours outside the traced drift period: {cd['time_delta_hours']}")
        if cd.get("distance_from_detection_km") is not None:
            lines.append(
                f"- Distance to raw detection location: {cd['distance_from_detection_km']} km  |  "
                f"Time delta from detection: {cd.get('time_delta_from_detection_hours')} h"
            )
        lines.append(
            f"- Data completeness: {cd['data_completeness_pct']}%  |  "
            f"Confidence in this score: **{cd['confidence_level']}** (data-quality confidence, not a probability of guilt)"
        )
        if cd.get("data_warnings"):
            lines.append("- Missing-data warnings: " + "; ".join(cd["data_warnings"]))
        for e in cd["evidence_summary"]:
            lines.append(f"  - {e}")

    lines.append("\n## 12. Vessel Ranking")
    lines.append("| Rank | Vessel | MMSI | Distance to the slick at that time | Time delta | Score | Confidence | Data completeness |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for i, c in enumerate(candidates, start=1):
        cd = c.to_dict()
        vessel_cell = _plain_md(cd['vessel_name']) if cd['vessel_name'] else '-'
        lines.append(
            f"| {i} | {vessel_cell} | {_plain_md(cd['mmsi'])} | {cd['min_distance_km']} km | "
            f"{cd['time_delta_hours']} h | {cd['final_score']} | {cd['confidence_level']} | {cd['data_completeness_pct']}% |"
        )

    lines.append("\n## 13. Evidence Breakdown (Top Candidate)")
    top = candidates[0].to_dict() if candidates else None
    if top and not top["final_score"]:
        lines.append("No top candidate: no ship came close enough to the slick's position to score.")
    elif top:
        lines.append(f"**{_plain_md(top['vessel_name'] or top['mmsi'])} - Final Score: {top['final_score']}/100**\n")
        for b in top["breakdown"]:
            lines.append(f"- {b['component'].replace('_',' ').title()}: {b['points']}/{b['max_points']} — {b['explanation']}")

    lines.append("\n## 14. Attribution Confidence")
    lines.append(
        "Attribution scores are a **transparent, weighted spatio-temporal correlation index**, "
        "not a statistical probability of guilt and not a legal finding. **AIS-based vessel "
        "ranking is probabilistic investigative assistance** intended to prioritise which vessels "
        "warrant further human investigation - it is not a determination of fault."
        + (" The highest-ranked vessel is described as the **highest-priority candidate** for further "
           "investigation, based on the available evidence." if top and top["final_score"] else "")
    )

    lines.append("\n## 15. Limitations")
    lines.append(
        "- SAR dark-spot detection can false-positive on low-wind areas, biogenic slicks, and other look-alikes.\n"
        f"- Detection confidence for this investigation is a {_confidence_wording(detector_provenance)} "
        "(not the chance that it is right); classical scores are a plausibility index from "
        "shape/texture, model scores are the classifier's own output.\n"
        "- The drift model is a simplified advection model (centroid transport; no coastline, and no separate wave drift)."
        + (" Its origin regions show the spread of the model and were not checked against real drifters or spills." if drift.get("ensemble") else "") + "\n"
        + "".join(f"- {line}\n" for line in _data_used(sat, env, drift, ais, unknown)) +
        "- Spill age is a low-confidence, single-scene heuristic.\n"
        "- AIS data can contain gaps, spoofing, or errors; absence of AIS proximity does not exonerate a vessel, "
        "and presence does not prove responsibility.\n"
        "- AIS-based vessel ranking is probabilistic investigative assistance, not a legal or "
        "statistical determination of fault.\n"
        "- This system is an investigative decision-support tool, not a legal proof engine."
    )

    lines.append(
        "\n---\n**All findings are decision-support indicators and not a legal determination "
        "of fault or responsibility.**"
    )

    return _CODE_IN_TEXT.sub(lambda m: _LABELS[m[0]], "\n".join(lines))


def csv_safe(value):
    """Uploaded AIS files choose the vessel names, and spreadsheets run text that starts like a formula."""
    return f"'{value}" if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def generate_csv_report(inv: Investigation) -> str:
    """Flat key/value CSV summary of the same provenance/limitations facts
    the Markdown/PDF report states in prose - model provenance, dataset DOI,
    model version, processing method, confidence, evaluation status,
    detection limitations, and the AIS-ranking-is-probabilistic disclaimer
    (Part H requirement) - for spreadsheet-based downstream consumption."""
    import csv
    import io

    sat = inv.satellite
    detector_provenance = sat.get("detector_provenance", "CLASSICAL_DARK_SPOT")
    model_info = sat.get("model_provenance_info") or {}
    latest = next(iter(inv.decisions), None)

    rows = [
        ("investigation_id", inv.id),
        ("generated_at_utc", inv.created_at),
        ("mode", inv.mode),
        ("human_decision", _DECISIONS[latest["decision"]] if latest else "none recorded"),
        ("human_decision_by", _decision_by(latest) if latest else "n/a"),
        ("human_decision_at_utc", latest["at"] if latest else "n/a"),
        ("human_decision_note", latest["note"] if latest else "n/a"),
        ("image_taken_utc", _image_time(sat)),
        ("detector_provenance", detector_provenance),
        ("processing_method", sat.get("method", "n/a")),
        ("confidence_pct", round(sat.get("confidence", 0.0) * 100, 1)),
        ("confidence_wording", _confidence_wording(detector_provenance)),
        ("model_name", model_info.get("model_name", "n/a")),
        ("model_version", model_info.get("model_version", "n/a")),
        ("is_real_data_trained", model_info.get("is_real_data_trained", False)),
        ("dataset_used_for_training", model_info.get("dataset_used_for_training", "n/a")),
        ("dataset_dois", "; ".join(f"{k}: https://doi.org/{v}" for k, v in (model_info.get("dataset_dois") or {}).items()) or "n/a"),
        ("preprocessing_version", model_info.get("preprocessing_version") or "n/a"),
        ("training_date", model_info.get("training_date") or "n/a"),
        (
            "evaluation_status",
            (
                "trained on real data - see this checkpoint's own evaluation_report.json/.md"
                if model_info.get("is_real_data_trained")
                else "synthetic-trained prototype - not evaluated against real Sentinel-1 SAR data"
            ) if model_info else "n/a (classical detector - not a trained model)",
        ),
        ("model_limitations", " | ".join(model_info.get("limitations") or []) or "n/a"),
        (
            "ais_ranking_disclaimer",
            "AIS-based vessel ranking is probabilistic investigative assistance, not a legal or "
            "statistical determination of fault.",
        ),
        ("top_candidate_vessel", (inv.candidates[0].to_dict()["vessel_name"] or inv.candidates[0].to_dict()["mmsi"]) if inv.candidates and inv.candidates[0].to_dict()["final_score"] else "n/a"),
        ("top_candidate_score", inv.candidates[0].to_dict()["final_score"] if inv.candidates and inv.candidates[0].to_dict()["final_score"] else "n/a"),
    ]

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["field", "value"])
    writer.writerows((field, csv_safe(value)) for field, value in rows)
    return buf.getvalue()


def generate_pdf_report(inv: Investigation, out_path: str) -> str:
    """Render the investigation to a PDF at `out_path`.

    Portability note: `out_path` is
    used exactly as given via `pathlib.Path`, so both forward-slash and
    backslash-style paths work correctly on Windows, Linux, and macOS. The
    parent directory is created automatically if it doesn't exist yet -
    previously, callers (including the test suite) had to pre-create it
    themselves, and a missing directory raised a raw FileNotFoundError from
    inside reportlab instead of a clear, actionable error.
    """
    import os
    from pathlib import Path
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    from reportlab.lib import colors

    out_path = str(Path(out_path))
    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    md = generate_markdown_report(inv)
    styles = getSampleStyleSheet()
    h1 = ParagraphStyle("h1", parent=styles["Heading1"], fontSize=16, spaceAfter=8)
    h2 = ParagraphStyle("h2", parent=styles["Heading2"], fontSize=12, spaceBefore=10, spaceAfter=4)
    body = ParagraphStyle("body", parent=styles["BodyText"], fontSize=9.5, leading=13)

    doc = SimpleDocTemplate(out_path, pagesize=A4, topMargin=18 * mm, bottomMargin=18 * mm)
    story = []
    escaped_punct = re.compile(r"\\" + _PUNCTUATION)

    def _pdf_escape(text: str) -> str:
        # Process escaped punctuation segment-by-segment so literal backslashes
        # and Unicode PUA characters never collide with sentinel placeholders.
        parts: list[str] = []
        pos = 0
        for m in escaped_punct.finditer(text):
            chunk = text[pos:m.start()]
            parts.append(
                chunk.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
                .replace("**", "")
                .replace("*", "")
            )
            parts.append(f"&#{ord(m[1])};")
            pos = m.end()
        tail = text[pos:]
        parts.append(
            tail.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace("**", "")
            .replace("*", "")
        )
        return "".join(parts)

    for raw_line in md.split("\n"):
        line = raw_line.strip()
        if not line:
            story.append(Spacer(1, 4))
            continue
        safe = _pdf_escape(line)
        if line.startswith("# "):
            story.append(Paragraph(safe.lstrip("# "), h1))
        elif line.startswith("## "):
            story.append(Paragraph(safe.lstrip("# "), h2))
        elif line.startswith("### "):
            story.append(Paragraph(f"<b>{safe.lstrip('# ')}</b>", body))
        elif line.startswith("|"):
            continue  # tables rendered separately below for readability
        else:
            story.append(Paragraph(safe, body))

    # append a clean ranking table at the end for readability
    if inv.candidates:
        story.append(Spacer(1, 8))
        story.append(Paragraph("Vessel Ranking (table)", h2))
        data = [["Rank", "Vessel", "MMSI", "Distance (km)", "Time delta (h)", "Score", "Confidence", "Data %"]]
        for i, c in enumerate(inv.candidates, start=1):
            cd = c.to_dict()
            data.append([
                str(i), cd["vessel_name"] or "-", cd["mmsi"], str(cd["min_distance_km"]),
                str(cd["time_delta_hours"]), str(cd["final_score"]), cd["confidence_level"],
                str(cd["data_completeness_pct"]),
            ])
        t = Table(data, repeatRows=1)
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0b3d5c")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ]))
        story.append(t)

    doc.build(story)
    return out_path
