// Single source of truth for how each possible `satellite.detector_provenance`
// value and verdict-aware confidence metadata are presented in the UI.
//
// Backend (see backend/app/investigation/orchestrator.py) only ever
// produces exactly one of these values - never a fifth, and never
// silently defaults to an ambiguous label. The frontend mirrors that: any
// unrecognized value here is treated as a bug to surface, not something to
// paper over with a generic fallback string.

export const DETECTOR_PROVENANCE = {
  CLASSICAL: 'CLASSICAL_DARK_SPOT',
  ML: 'ML_PROTOTYPE_SYNTHETIC_TRAINED',
  ML_REAL: 'ML_REAL_ZENODO_TRAINED',
  ML_FALLBACK: 'CLASSICAL_DARK_SPOT_ML_FALLBACK',
}

const MODEL_SCORE_CAVEAT = 'A model score is the classifier\u2019s own output, not the chance that it is right.'

const PROVENANCE_INFO = {
  [DETECTOR_PROVENANCE.CLASSICAL]: {
    shortLabel: 'SAR Detection',
    badge: 'SAR Detection',
    confidenceSub: 'Heuristic detection confidence',
    confidenceInline: '(heuristic)',
    confidenceCaveat:
      'Heuristic detection confidence — a 0–100% plausibility index (elongation, texture, ' +
      'solidity, size), not the chance that it is right.',
  },
  [DETECTOR_PROVENANCE.ML]: {
    shortLabel: 'AI Model (Development Dataset)',
    badge: 'AI Model — Development Dataset',
    confidenceSub: 'Model score',
    confidenceInline: '(model score)',
    confidenceCaveat:
      `${MODEL_SCORE_CAVEAT} This prototype is not validated on real Sentinel-1 data (see Model Card).`,
  },
  [DETECTOR_PROVENANCE.ML_REAL]: {
    shortLabel: 'AI Model (Zenodo Trained)',
    badge: 'AI Model — Zenodo Trained',
    confidenceSub: 'Model score',
    confidenceInline: '(model score)',
    confidenceCaveat:
      `${MODEL_SCORE_CAVEAT} See the ML Training page for how accurate the whole app was on held-out test scenes.`,
  },
  [DETECTOR_PROVENANCE.ML_FALLBACK]: {
    shortLabel: 'SAR Analysis (Alternate Processing)',
    badge: 'SAR Analysis — Alternate Processing',
    confidenceSub: 'Heuristic confidence (ML fallback)',
    confidenceInline: '(heuristic — ML fallback)',
    confidenceCaveat:
      'Heuristic detection confidence — ML detection was requested but did not produce a usable ' +
      'result, so the classical detector\u2019s plausibility index is reported instead. This is NOT ' +
      'an ML confidence score; see detection notes for the specific fallback reason.',
  },
}

const UNKNOWN_PROVENANCE_INFO = {
  shortLabel: 'Unknown detector',
  badge: 'Unrecognized detector provenance',
  confidenceSub: 'Detection confidence (provenance unrecognized)',
  confidenceInline: '(unrecognized provenance)',
  confidenceCaveat:
    'This result\u2019s detector_provenance value was not one of the known states ' +
    '(CLASSICAL_DARK_SPOT / ML_PROTOTYPE_SYNTHETIC_TRAINED / ML_REAL_ZENODO_TRAINED / ' +
    'CLASSICAL_DARK_SPOT_ML_FALLBACK). Treat this confidence number with extra caution and ' +
    'report it as a bug.',
}

export function getProvenanceInfo(provenance) {
  return PROVENANCE_INFO[provenance] || UNKNOWN_PROVENANCE_INFO
}

export function isKnownProvenance(provenance) {
  return Object.prototype.hasOwnProperty.call(PROVENANCE_INFO, provenance)
}

export function normalizeVerdictLabel(rawLabel, oilStatus) {
  const cleaned = String(rawLabel || '').trim().toLowerCase()
  if (cleaned === 'no oil' || cleaned === 'no-oil' || cleaned === 'no_oil') return 'No-Oil'
  if (cleaned === 'lookalike' || cleaned === 'look-alike') return 'Lookalike'
  if (cleaned === 'oil') return 'Oil'
  if (cleaned === 'uncertain') return 'Uncertain'
  if (oilStatus === 'NO_OIL') return 'No-Oil'
  if (oilStatus === 'LOOKALIKE') return 'Lookalike'
  if (oilStatus === 'LIKELY_OIL') return 'Oil'
  if (oilStatus === 'UNCERTAIN') return 'Uncertain'
  return null
}

function describeConfidenceKind(kind, fallbackSub) {
  switch (kind) {
    case 'calibrated_probability': // temperature-scaled, but still not the chance of being right
    case 'probability':
      return 'Model score'
    case 'mean_mask_probability':
      return 'Mean mask score'
    case 'heuristic_score':
    case 'heuristic_plausibility':
      return 'Heuristic plausibility score'
    default:
      return fallbackSub
  }
}

export function getConfidencePresentation(sat) {
  const provenanceInfo = getProvenanceInfo(sat?.detector_provenance)
  const sc = sat?.scene_classification || null
  const verdict = normalizeVerdictLabel(sat?.canonical_verdict || sc?.label, sc?.oil_status)
  const kind = sat?.confidence_kind || sc?.score_type || null
  const isHeuristic = kind === 'heuristic_score' || kind === 'heuristic_plausibility'
  const baseKindSub = describeConfidenceKind(kind, provenanceInfo.confidenceSub)

  if (verdict === 'No-Oil') {
    return {
      verdict,
      kpiLabel: 'Scene verdict: No-Oil',
      kpiSub: isHeuristic ? 'No-Oil heuristic confidence' : 'No-Oil model score',
      kpiAccent: 'var(--signal-green)',
      tableLabel: 'Verdict confidence (No-Oil)',
      inlineHint: isHeuristic
        ? '(No-Oil heuristic confidence — not oil spill probability)'
        : '(No-Oil model score — not oil spill probability)',
      caveat:
        `This percentage scores the No-Oil verdict, it is NOT an oil-detection probability. ${provenanceInfo.confidenceCaveat}`,
    }
  }
  if (verdict === 'Lookalike') {
    return {
      verdict,
      kpiLabel: 'Scene verdict: Lookalike',
      kpiSub: isHeuristic ? 'Lookalike heuristic confidence' : 'Lookalike model score',
      kpiAccent: 'var(--signal-amber)',
      tableLabel: 'Verdict confidence (Lookalike)',
      inlineHint: isHeuristic
        ? '(Lookalike heuristic confidence — not oil spill probability)'
        : '(Lookalike model score — not oil spill probability)',
      caveat:
        `This percentage scores the verdict that the dark feature is an ocean lookalike rather than oil. ${provenanceInfo.confidenceCaveat}`,
    }
  }
  if (verdict === 'Uncertain') {
    return {
      verdict,
      kpiLabel: 'Scene verdict: Uncertain',
      kpiSub: isHeuristic ? 'Top-class heuristic confidence' : 'Top model score (below threshold)',
      kpiAccent: 'var(--signal-amber)',
      tableLabel: 'Top-class confidence',
      inlineHint: '(ambiguous scene classification confidence)',
      caveat: provenanceInfo.confidenceCaveat,
    }
  }
  return {
    verdict: verdict || 'Oil',
    kpiLabel: 'Spill detected',
    kpiSub: baseKindSub,
    kpiAccent: 'var(--signal-coral)',
    tableLabel: 'Detection confidence',
    inlineHint:
      kind === 'mean_mask_probability' ? '(mean mask score)' : provenanceInfo.confidenceInline,
    caveat: provenanceInfo.confidenceCaveat,
  }
}
