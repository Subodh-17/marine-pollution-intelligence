import { useCallback, useEffect, useRef, useState } from 'react'
import api from '../api'

// Bounded exponential backoff for free-tier cold starts (~30-60s Render sleep wake window).
// Zero infinite loops and zero keep-alive traffic after the server reports ready.
export const WAKE_BACKOFF_SCHEDULE_MS = [2000, 4000, 6000, 8000, 10000, 12000, 15000, 15000]
const SLOW_RESPONSE_THRESHOLD_MS = 4000

function isTransientWakeError(err) {
  if (!err?.response) return true
  const status = Number(err.response.status)
  return status === 502 || status === 503 || status === 504 || status === 429
}

export default function ServerStatusNotice({ recheckOn, onReady }) {
  const [state, setState] = useState('ok') // 'ok' | 'starting' | 'waking' | 'degraded' | 'unreachable'
  const [attempt, setAttempt] = useState(0)
  const [runId, setRunId] = useState(0)
  const [detail, setDetail] = useState('')
  const timerRef = useRef(null)
  const slowTimerRef = useRef(null)
  const genRef = useRef(0)
  const wasUnavailableRef = useRef(false)
  const onReadyRef = useRef(onReady)
  onReadyRef.current = onReady

  const clearTimers = useCallback(() => {
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current)
      timerRef.current = null
    }
    if (slowTimerRef.current !== null) {
      clearTimeout(slowTimerRef.current)
      slowTimerRef.current = null
    }
  }, [])

  const recheck = useCallback(() => {
    clearTimers()
    setRunId(n => n + 1)
  }, [clearTimers])

  useEffect(() => {
    if (!api.health) return undefined
    const myGen = ++genRef.current
    const maxAttempts = WAKE_BACKOFF_SCHEDULE_MS.length + 1
    clearTimers()

    const checkReadiness = async () => {
      if (typeof api.ready !== 'function') return { ok: true }
      try {
        const res = await api.ready()
        if (res && res.status && res.status !== 'ready') {
          return { ok: false, message: 'Server is online, but one or more readiness checks reported not ready.' }
        }
        return { ok: true }
      } catch (err) {
        if (err?.response?.status === 503) {
          return { ok: false, message: 'Server is online, but database or pipeline readiness checks are currently unavailable (HTTP 503).' }
        }
        // Only treat missing /ready (404) as non-blocking for backward compatibility with older mocks/builds.
        if (err?.response?.status === 404) return { ok: true }
        throw err
      }
    }

    const probe = async (retryIndex) => {
      if (genRef.current !== myGen) return
      setAttempt(retryIndex + 1)
      slowTimerRef.current = setTimeout(() => {
        if (genRef.current !== myGen) return
        setState(s => (s === 'ok' ? 'starting' : s))
      }, SLOW_RESPONSE_THRESHOLD_MS)

      try {
        await api.health()
        if (genRef.current !== myGen) return
        if (slowTimerRef.current !== null) {
          clearTimeout(slowTimerRef.current)
          slowTimerRef.current = null
        }
        const readyCheck = await checkReadiness()
        if (genRef.current !== myGen) return
        if (!readyCheck.ok) {
          setDetail(readyCheck.message || '')
          setState('degraded')
          return
        }
        const recovered = wasUnavailableRef.current
        wasUnavailableRef.current = false
        setDetail('')
        setState('ok')
        if (recovered && typeof onReadyRef.current === 'function') {
          onReadyRef.current()
        }
      } catch (err) {
        if (genRef.current !== myGen) return
        if (slowTimerRef.current !== null) {
          clearTimeout(slowTimerRef.current)
          slowTimerRef.current = null
        }
        // Non-wake HTTP errors (4xx, 500) are answered by the server itself, not sleep.
        if (!isTransientWakeError(err)) {
          setState('ok')
          return
        }
        wasUnavailableRef.current = true
        if (retryIndex < WAKE_BACKOFF_SCHEDULE_MS.length) {
          const waitMs = WAKE_BACKOFF_SCHEDULE_MS[retryIndex]
          setDetail(`Retrying automatically in ${Math.round(waitMs / 1000)}s`)
          setState('waking')
          timerRef.current = setTimeout(() => {
            timerRef.current = null
            void probe(retryIndex + 1)
          }, waitMs)
        } else {
          setDetail(`Server did not become ready after ${maxAttempts} attempts.`)
          setState('unreachable')
        }
      }
    }

    void probe(0)

    return () => {
      genRef.current += 1
      clearTimers()
    }
  }, [runId, recheckOn, clearTimers])

  // Re-check automatically when a visitor returns from opening the health page in another tab.
  useEffect(() => {
    if (state !== 'unreachable' && state !== 'degraded') return undefined
    window.addEventListener('focus', recheck)
    return () => window.removeEventListener('focus', recheck)
  }, [state, recheck])

  if (state === 'ok') return null

  const maxAttempts = WAKE_BACKOFF_SCHEDULE_MS.length + 1
  const isFailure = state === 'unreachable' || state === 'degraded'

  return (
    <div
      className="caveat-note"
      role={isFailure ? 'alert' : 'status'}
      aria-live={isFailure ? 'assertive' : 'polite'}
      style={{
        marginBottom: 'var(--sp-4)',
        display: 'flex',
        flexWrap: 'wrap',
        alignItems: 'center',
        justifyContent: 'space-between',
        gap: 'var(--sp-3)',
        ...(isFailure ? { borderLeftColor: 'var(--signal-coral)' } : {}),
      }}
    >
      {state === 'starting' && (
        <span>
          The analysis server is starting. Free-tier hosting sleeps when idle, so this can take up to a minute. This page will continue automatically when ready.
        </span>
      )}
      {state === 'waking' && (
        <>
          <span>
            The analysis server is waking up (attempt {attempt}/{maxAttempts}). Free-tier hosting sleeps when idle and usually takes 30–60 seconds to start. {detail ? `${detail}.` : ''} This page will continue automatically once ready.
          </span>
          <a className="btn-secondary" href={api.healthUrl} target="_blank" rel="noopener noreferrer">Open health page</a>
        </>
      )}
      {state === 'degraded' && (
        <>
          <span>{detail || 'The analysis server is online, but readiness checks reported a problem.'}</span>
          <button type="button" className="btn-secondary" onClick={recheck}>Check again</button>
        </>
      )}
      {state === 'unreachable' && (
        <>
          <span>
            The analysis server is temporarily unavailable. {detail} You can retry below, or open its health page in a new tab if the host is showing a browser check.
          </span>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 'var(--sp-2)' }}>
            <button type="button" className="btn-secondary" onClick={recheck}>Retry connection</button>
            <a className="btn-secondary" href={api.healthUrl} target="_blank" rel="noopener noreferrer">Wake the server</a>
          </div>
        </>
      )}
    </div>
  )
}
