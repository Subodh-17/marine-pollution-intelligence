// Session-scoped Bearer token storage and auth event signaling.
// Access tokens are kept exclusively in memory + sessionStorage (never URLs,
// query parameters, localStorage, browser history, or console logs) and sent
// via the HTTP `Authorization: Bearer <token>` header.

const AUTH_TOKEN_KEY = 'mpi_auth_token'
const AUTH_USER_KEY = 'mpi_auth_username'

let inMemoryToken = null
let authRequiredState = false
let sessionGeneration = 0
const tokenListeners = new Set()
const expiredListeners = new Set()
const authRequiredListeners = new Set()

export function getAuthToken() {
  if (inMemoryToken) return inMemoryToken
  try {
    const raw = window.sessionStorage.getItem(AUTH_TOKEN_KEY)
    if (raw && raw.trim()) {
      inMemoryToken = raw.trim()
      return inMemoryToken
    }
  } catch {
    /* sessionStorage unavailable */
  }
  return null
}

export function getAuthUsername() {
  try {
    const u = window.sessionStorage.getItem(AUTH_USER_KEY)
    return u && u.trim() ? u.trim() : null
  } catch {
    return null
  }
}

export function getAuthRequired() {
  return authRequiredState
}

export function getAuthGeneration() {
  return sessionGeneration
}

function _emitAuthRequiredState(next) {
  if (authRequiredState !== next) {
    authRequiredState = next
    authRequiredListeners.forEach((fn) => fn(next))
  }
}

export function setAuthSession(token, username = null) {
  const clean = typeof token === 'string' && token.trim() ? token.trim() : null
  inMemoryToken = clean
  sessionGeneration += 1
  try {
    if (clean) window.sessionStorage.setItem(AUTH_TOKEN_KEY, clean)
    else window.sessionStorage.removeItem(AUTH_TOKEN_KEY)
    if (username && clean) window.sessionStorage.setItem(AUTH_USER_KEY, String(username))
    else window.sessionStorage.removeItem(AUTH_USER_KEY)
  } catch {
    /* best-effort only */
  }
  if (clean) {
    _emitAuthRequiredState(false)
  }
  tokenListeners.forEach((fn) => fn(clean))
}

export function clearAuthSession({ requireAuth = false } = {}) {
  setAuthSession(null, null)
  _emitAuthRequiredState(Boolean(requireAuth))
}

export function notifyAuthRequired(reason = 'unauthorized', expectedSession = null) {
  if (expectedSession != null) {
    const curGen = sessionGeneration
    const curTok = getAuthToken()
    if (typeof expectedSession === 'object') {
      if (expectedSession.generation !== undefined && expectedSession.generation !== curGen) {
        return false
      }
      if (expectedSession.token !== undefined && expectedSession.token !== curTok) {
        return false
      }
    } else if (expectedSession !== curTok) {
      return false
    }
  }
  clearAuthSession({ requireAuth: true })
  expiredListeners.forEach((fn) => fn(reason))
  return true
}

export function requestSignIn() {
  expiredListeners.forEach((fn) => fn('user_requested'))
}

export function subscribeAuthToken(fn) {
  tokenListeners.add(fn)
  return () => tokenListeners.delete(fn)
}

export function subscribeAuthRequired(fn) {
  expiredListeners.add(fn)
  return () => expiredListeners.delete(fn)
}

export function subscribeAuthRequiredState(fn) {
  authRequiredListeners.add(fn)
  return () => authRequiredListeners.delete(fn)
}
