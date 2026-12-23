import { useCallback, useEffect, useState } from 'react'
import api from '../api'

// Free hosting stops the server when nobody uses it. Its host may then answer background requests
// with a browser check that only a person opening the address can pass, so offer that link.
export default function ServerStatusNotice({ recheckOn }) {
  const [state, setState] = useState('ok')
  const [attempt, setAttempt] = useState(0)
  const recheck = useCallback(() => setAttempt(n => n + 1), [])

  useEffect(() => {
    if (!api.health) return undefined
    let current = true
    const slow = setTimeout(() => setState(s => (s === 'ok' ? 'starting' : s)), 4000)
    Promise.resolve(api.health())
      .then(() => 'ok', e => (e?.response ? 'ok' : 'unreachable'))
      .then(next => {
        clearTimeout(slow)
        if (current) setState(next)
      })
    return () => {
      current = false
      clearTimeout(slow)
    }
  }, [attempt, recheckOn])

  // The visitor comes back from the tab that wakes the server.
  useEffect(() => {
    if (state !== 'unreachable') return undefined
    window.addEventListener('focus', recheck)
    return () => window.removeEventListener('focus', recheck)
  }, [state, recheck])

  if (state === 'ok') return null
  return (
    <div className="caveat-note" role="status" style={{ marginBottom: 'var(--sp-4)', display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 'var(--sp-3)' }}>
      {state === 'starting' ? (
        <span>The analysis server is starting. This can take up to a minute.</span>
      ) : (
        <>
          <span>
            The analysis server is not answering. It goes to sleep when nobody uses it. Open it in a new
            tab, wait until that page shows “ok” (about a minute), then come back here and try again.
          </span>
          <a className="btn-secondary" href={api.healthUrl} target="_blank" rel="noopener noreferrer">Wake the server</a>
          <button type="button" className="btn-secondary" onClick={recheck}>Check again</button>
        </>
      )}
    </div>
  )
}
