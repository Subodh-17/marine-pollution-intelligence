import { useEffect, useState } from 'react'
import { isProtectedApiMediaUrl, resolveImageryUrl } from './mediaUrl'
import {
  getAuthGeneration,
  getAuthRequired,
  getAuthToken,
  notifyAuthRequired,
  subscribeAuthRequiredState,
  subscribeAuthToken,
} from './auth'

const DIRECT_MEDIA_RE = /^(data:|blob:)/i

// Fetches protected backend SAR imagery endpoints using the HTTP
// `Authorization: Bearer <token>` header and exposes an object URL (`blob:`),
// so tokens never appear in URLs, query parameters, logs, or browser history.
//
// Security & lifecycle guarantees (RB-03 / IR-07 / IR-10):
//   - Attaches Bearer tokens ONLY to URLs whose origin and `/api/` prefix match
//     the configured backend API (`isProtectedApiMediaUrl`), never third-party URLs.
//   - When auth is required (post-401 / signed out) and token is null, NEVER
//     falls back to an unauthenticated plain `<img>` request — shows `authError`
//     immediately across all mounted instances until a new session token arrives.
//   - Clears stale `manualFailure` state automatically on token change so
//     re-login recovers mounted gallery cards and map overlays without remounting.
export function useAuthenticatedMedia(urlOrPath) {
  const resolved = resolveImageryUrl(urlOrPath)
  const [token, setToken] = useState(() => getAuthToken())
  const [authRequired, setAuthRequired] = useState(() => getAuthRequired())
  const [manualFailure, setManualFailure] = useState({ url: null, token: null })
  const [state, setState] = useState({
    sourceUrl: null,
    tokenUsed: null,
    blobUrl: null,
    failed: false,
    authError: false,
  })

  useEffect(() => {
    const unsubTok = subscribeAuthToken((nextToken) => setToken(nextToken))
    const unsubReq = subscribeAuthRequiredState((nextReq) => setAuthRequired(nextReq))
    return () => {
      unsubTok()
      unsubReq()
    }
  }, [])

  const isDirect = Boolean(resolved && DIRECT_MEDIA_RE.test(resolved))
  const isProtected = Boolean(resolved && !isDirect && isProtectedApiMediaUrl(resolved))
  const needsAuthFetch = Boolean(isProtected && token)

  useEffect(() => {
    if (!needsAuthFetch) {
      return undefined
    }
    const controller = new AbortController()
    const sentGeneration = getAuthGeneration()
    const sentToken = token
    let activeObjectUrl = null
    let cancelled = false

    fetch(resolved, {
      method: 'GET',
      headers: { Authorization: `Bearer ${sentToken}` },
      credentials: 'same-origin',
      signal: controller.signal,
    })
      .then(async (resp) => {
        if (!resp.ok) {
          if (resp.status === 401) {
            if (cancelled || sentGeneration !== getAuthGeneration() || sentToken !== getAuthToken()) {
              return
            }
            setState({
              sourceUrl: resolved,
              tokenUsed: sentToken,
              blobUrl: null,
              failed: true,
              authError: true,
            })
            notifyAuthRequired('session_expired', { generation: sentGeneration, token: sentToken })
            return
          }
          if (!cancelled && sentGeneration === getAuthGeneration()) {
            setState({
              sourceUrl: resolved,
              tokenUsed: sentToken,
              blobUrl: null,
              failed: true,
              authError: false,
            })
          }
          return
        }
        const blob = await resp.blob()
        activeObjectUrl = URL.createObjectURL(blob)
        if (cancelled || sentGeneration !== getAuthGeneration()) {
          URL.revokeObjectURL(activeObjectUrl)
          activeObjectUrl = null
          return
        }
        setState({
          sourceUrl: resolved,
          tokenUsed: sentToken,
          blobUrl: activeObjectUrl,
          failed: false,
          authError: false,
        })
      })
      .catch(() => {
        if (!cancelled && sentGeneration === getAuthGeneration()) {
          setState({
            sourceUrl: resolved,
            tokenUsed: sentToken,
            blobUrl: null,
            failed: true,
            authError: false,
          })
        }
      })

    return () => {
      cancelled = true
      controller.abort()
      if (activeObjectUrl) {
        URL.revokeObjectURL(activeObjectUrl)
      }
    }
  }, [needsAuthFetch, resolved, token])

  const markFailed = () => {
    if (resolved) {
      setManualFailure({ url: resolved, token })
    }
  }

  const isManualFailed = manualFailure.url === resolved && manualFailure.token === token

  if (!resolved) {
    return { src: null, loading: false, failed: true, authError: false, isExternal: false, markFailed }
  }

  if (isDirect || !isProtected) {
    return {
      src: resolved,
      loading: false,
      failed: isManualFailed,
      authError: false,
      isExternal: !isDirect && !isProtected,
      markFailed,
    }
  }

  if (needsAuthFetch) {
    const matched = state.sourceUrl === resolved && state.tokenUsed === token
    const failed = (matched && state.failed) || isManualFailed
    return {
      src: matched && !failed ? state.blobUrl : null,
      loading: !matched,
      failed,
      authError: matched ? state.authError : false,
      isExternal: false,
      markFailed,
    }
  }

  // Protected API endpoint when no token exists: if auth is required (401/expired/logged out),
  // never fall back to an unauthenticated <img> request.
  if (authRequired || (state.sourceUrl === resolved && state.authError)) {
    return {
      src: null,
      loading: false,
      failed: true,
      authError: true,
      isExternal: false,
      markFailed,
    }
  }

  // Default public AUTH_ENABLED=false mode
  return {
    src: resolved,
    loading: false,
    failed: isManualFailed,
    authError: false,
    isExternal: false,
    markFailed,
  }
}
