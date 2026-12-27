// Navigation-hazard allow-list. Mirrors classify_navigation_hazard() in
// backend/app/routing/spill_provider.py - keep the two in sync.
//
// Statuses after the policy's oil-presence gates still mean "classified as
// oil" (attribution was only withheld), so they stay hazards, but only the
// trained model on an uploaded image can confirm one. Lookalike,
// no-oil, empty-mask, not-run, missing or unrecognised statuses are never
// drawn or routed around as oil.

export const HAZARD_CONFIRMED_OIL = 'CONFIRMED_OIL'
export const HAZARD_PRECAUTIONARY = 'PRECAUTIONARY_UNCONFIRMED'
export const HAZARD_DEMO = 'DEMO_SCENARIO'

const CONFIRMED_OIL_STATUSES = new Set([
  'ATTRIBUTION_PERMITTED',
  'CONFIRMED_OIL_ATTRIBUTION', // legacy name for ATTRIBUTION_PERMITTED
  'ABSTAINED_INVALID_TIMESTAMP',
  'ABSTAINED_STALE_AIS',
  'ABSTAINED_NO_AIS_DATA',
  'ABSTAINED_DEMO_SCENE',
])
const PRECAUTIONARY_STATUSES = new Set(['REVIEW_REQUIRED_UNCERTAIN', 'ABSTAINED_BELOW_MIN_AREA'])
const NON_OIL_SCENE_CLASSES = new Set(['LOOKALIKE', 'NO_OIL'])

/** The outline of every patch of a slick, largest first. Older saved cases have the largest one only. */
export const slickOutlines = (geo) =>
  (geo?.polygons_latlon?.length ? geo.polygons_latlon : [geo?.polygon_latlon]).filter(p => p?.length >= 3)

export function navigationHazardBasis(investigation) {
  const sat = investigation?.satellite || {}
  const gatingStatus = sat.attribution_gating?.status || sat.attribution_status
  const oilStatus = sat.scene_classification?.oil_status
  if (sat.geolocation_is_assumed) return null // nobody knows where it is
  if (NON_OIL_SCENE_CLASSES.has(oilStatus)) return null
  if (!CONFIRMED_OIL_STATUSES.has(gatingStatus) && !PRECAUTIONARY_STATUSES.has(gatingStatus)) return null
  if (investigation.mode !== 'real_satellite') return HAZARD_DEMO
  if (CONFIRMED_OIL_STATUSES.has(gatingStatus) && sat.detector_provenance === 'ML_REAL_ZENODO_TRAINED') return HAZARD_CONFIRMED_OIL
  return HAZARD_PRECAUTIONARY
}
