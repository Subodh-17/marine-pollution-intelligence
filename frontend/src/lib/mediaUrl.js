const ABSOLUTE_MEDIA_RE = /^(data:|blob:|https?:\/\/)/i

export function resolveImageryUrl(urlOrPath, apiBaseUrl = import.meta.env.VITE_API_BASE_URL || '/api') {
  if (typeof urlOrPath !== 'string' || !urlOrPath.trim()) {
    return null
  }
  const trimmed = urlOrPath.trim()
  if (ABSOLUTE_MEDIA_RE.test(trimmed)) {
    return trimmed
  }
  const normalizedBase = String(apiBaseUrl || '/api').replace(/\/+$/, '')
  if (trimmed.startsWith('/api/')) {
    return `${normalizedBase}${trimmed.slice(4)}`
  }
  if (trimmed.startsWith('/')) {
    return `${normalizedBase}${trimmed}`
  }
  return trimmed
}

// Restricts Bearer header attachment strictly to URLs targeting the configured
// backend API origin and prefix (never external third-party URLs or data:/blob: URIs).
export function isProtectedApiMediaUrl(resolvedUrl, apiBaseUrl = import.meta.env.VITE_API_BASE_URL || '/api') {
  if (typeof resolvedUrl !== 'string' || !resolvedUrl.trim()) return false
  if (/^(data:|blob:)/i.test(resolvedUrl)) return false
  try {
    const pageOrigin =
      typeof window !== 'undefined' && window.location?.origin
        ? window.location.origin
        : 'http://localhost'
    const baseParsed = new URL(String(apiBaseUrl || '/api'), pageOrigin)
    const targetParsed = new URL(resolvedUrl, pageOrigin)
    if (targetParsed.origin !== baseParsed.origin) return false
    const basePrefix = baseParsed.pathname.replace(/\/+$/, '') || '/api'
    return (
      targetParsed.pathname === basePrefix ||
      targetParsed.pathname.startsWith(`${basePrefix}/`)
    )
  } catch {
    return false
  }
}
