export function formatSourceLabel(source) {
  if (!source) return source
  if (source === 'USER_UPLOADED_REAL_IMAGE') return 'Uploaded satellite image'
  if (source === 'SYNTHETIC_DEMO') return 'Simulated demonstration data'
  return source
}

export function formatMethodLabel(method) {
  if (!method) return method
  if (method === 'CLASSICAL_DARK_SPOT') return 'Classical dark-spot detection'
  if (method === 'hybrid_dark_spot_morphology') return 'Dark-spot threshold and shape analysis'
  return method
}
