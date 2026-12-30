export function formatSourceLabel(source) {
  if (!source) return source
  if (source === 'USER_UPLOADED_REAL_IMAGE') return 'Uploaded satellite image'
  if (source === 'SYNTHETIC_DEMO') return 'Simulated demonstration data'
  return source
}

const PLAIN_STATUS = {
  ATTRIBUTION_PERMITTED: 'Ships ranked',
  CONFIRMED_OIL_ATTRIBUTION: 'Ships ranked',
  ABSTAINED_BELOW_MIN_AREA: 'Not ranked: slick too small',
  ABSTAINED_DEMO_SCENE: 'Not ranked: demo scene',
  ABSTAINED_EMPTY_MASK: 'Not ranked: no slick outline',
  ABSTAINED_INVALID_TIMESTAMP: 'Not ranked: image time unknown',
  ABSTAINED_LOOKALIKE: 'Not ranked: look-alike',
  ABSTAINED_NO_AIS_DATA: 'Not ranked: no ship data',
  ABSTAINED_NO_OIL: 'Not ranked: no oil',
  ABSTAINED_STALE_AIS: 'Not ranked: ship data too old',
  REVIEW_REQUIRED_UNCERTAIN: 'Not ranked: needs review',
  classical_dark_spot: 'Dark-spot threshold and shape analysis',
  synthetic_demo_scene: 'Simulated scene',
}

// FIXED_CASE_VALUES from the API as readable text; anything already written as text is kept.
export function plainStatus(value) {
  if (!value) return value
  if (PLAIN_STATUS[value]) return PLAIN_STATUS[value]
  const text = String(value)
  if (!/^[A-Za-z0-9]+(_[A-Za-z0-9]+)*$/.test(text)) return text
  const words = text.replace(/_/g, ' ').toLowerCase()
  return words[0].toUpperCase() + words.slice(1)
}

// A UUID is shown by its first eight characters; the full id stays in the report and in tooltips.
export function shortId(id) {
  const text = String(id ?? '')
  return /^[0-9a-f]{8}-[0-9a-f-]{27}$/i.test(text) ? text.slice(0, 8) : text
}

export function formatMethodLabel(method) {
  if (!method) return method
  if (method === 'CLASSICAL_DARK_SPOT') return 'Classical dark-spot detection'
  if (method === 'hybrid_dark_spot_morphology') return 'Dark-spot threshold and shape analysis'
  return method
}
