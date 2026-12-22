// Navigation-hazard allow-list. Mirrors classify_navigation_hazard() in
// backend/app/routing/spill_provider.py - keep the two in sync.
//
// Statuses after the policy's oil-presence gates still mean "classified as
// oil" (attribution was only withheld), so they stay hazards. Lookalike,
// no-oil, empty-mask, not-run, missing or unrecognised statuses are never
// drawn or routed around as oil.

export const HAZARD_CONFIRMED_OIL = 'CONFIRMED_OIL'
export const HAZARD_PRECAUTIONARY = 'PRECAUTIONARY_UNCONFIRMED'

const CONFIRMED_OIL_STATUSES = new Set([
  'ATTRIBUTION_PERMITTED',
  'CONFIRMED_OIL_ATTRIBUTION', // legacy name for ATTRIBUTION_PERMITTED
  'ABSTAINED_INVALID_TIMESTAMP',
  'ABSTAINED_STALE_AIS',
  'ABSTAINED_NO_AIS_DATA',
])
const PRECAUTIONARY_STATUSES = new Set(['REVIEW_REQUIRED_UNCERTAIN', 'ABSTAINED_BELOW_MIN_AREA'])
const NON_OIL_SCENE_CLASSES = new Set(['LOOKALIKE', 'NO_OIL'])

export function navigationHazardBasis(investigation) {
  const sat = investigation?.satellite || {}
  const gatingStatus = sat.attribution_gating?.status || sat.attribution_status
  const oilStatus = sat.scene_classification?.oil_status
  if (sat.geolocation_is_assumed) return null // nobody knows where it is
  if (NON_OIL_SCENE_CLASSES.has(oilStatus)) return null
  if (CONFIRMED_OIL_STATUSES.has(gatingStatus)) return HAZARD_CONFIRMED_OIL
  if (PRECAUTIONARY_STATUSES.has(gatingStatus)) return HAZARD_PRECAUTIONARY
  return null
}
