import { useRef, useState } from 'react'
import { useDialogA11y } from '../lib/useDialogA11y'

// The server refuses anything shorter.
const MIN_PASSWORD = 8

export default function AuthLoginModal({ onClose, onLogin, onRegister }) {
  const dialogRef = useRef(null)
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [repeat, setRepeat] = useState('')
  const [creating, setCreating] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)

  useDialogA11y(dialogRef, () => {
    if (!busy) onClose()
  })

  const submit = async (e) => {
    e.preventDefault()
    if (busy || !username.trim() || !password) return
    if (creating && password.length < MIN_PASSWORD) return setError(`Use a password of at least ${MIN_PASSWORD} characters.`)
    if (creating && password !== repeat) return setError('The two passwords do not match.')
    setBusy(true)
    setError(null)
    try {
      await (creating ? onRegister : onLogin)(username.trim(), password)
      onClose()
    } catch (err) {
      const { status, data } = err?.response || {}
      if (creating && status === 403) setError('This server does not accept new accounts. Ask the person who runs it.')
      else if (typeof data?.detail === 'string') setError(data.detail)
      else if (!status) setError('The server did not answer. Wait a minute and try again.')
      else setError(creating ? 'The account could not be created. Try again.' : 'Sign in failed. Check username and password.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <div className="drawer-backdrop" onClick={() => { if (!busy) onClose() }} />
      <div
        ref={dialogRef}
        tabIndex={-1}
        className="panel modal-dialog-panel"
        role="dialog"
        aria-modal="true"
        aria-labelledby="auth-login-title"
        style={{
          position: 'fixed', top: '50%', left: '50%', transform: 'translate(-50%,-50%)',
          zIndex: 905, width: 440, maxWidth: '92vw',
        }}
      >
        <form onSubmit={submit}>
          <h3 id="auth-login-title" style={{ marginTop: 0, fontFamily: 'var(--font-display)' }}>
            {creating ? 'Create an account' : 'Sign in'}
          </h3>
          <p style={{ fontSize: 13, color: 'var(--text-secondary)', lineHeight: 1.55 }}>
            {creating
              ? 'Your investigations and images are saved to your account, and other accounts cannot open them.'
              : 'You need an account to run an analysis and to see saved investigations and images.'}
          </p>
          {error && (
            <div role="alert" style={{ color: 'var(--signal-coral)', fontSize: 13, marginBottom: 10 }}>
              {error}
            </div>
          )}
          <label style={{ display: 'block', marginBottom: 10, fontSize: 13, color: 'var(--text-secondary)' }}>
            Username
            <input
              type="text"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              autoComplete="username"
              maxLength={128}
              required
              style={{ width: '100%', marginTop: 4, padding: '8px 10px' }}
            />
          </label>
          <label style={{ display: 'block', marginBottom: 14, fontSize: 13, color: 'var(--text-secondary)' }}>
            Password
            <input
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              autoComplete={creating ? 'new-password' : 'current-password'}
              maxLength={1024}
              required
              style={{ width: '100%', marginTop: 4, padding: '8px 10px' }}
            />
          </label>
          {creating && (
            <>
              <label style={{ display: 'block', marginBottom: 10, fontSize: 13, color: 'var(--text-secondary)' }}>
                Repeat password
                <input
                  type="password"
                  value={repeat}
                  onChange={(e) => setRepeat(e.target.value)}
                  autoComplete="new-password"
                  maxLength={1024}
                  required
                  style={{ width: '100%', marginTop: 4, padding: '8px 10px' }}
                />
              </label>
              <p style={{ fontSize: 13, color: 'var(--text-secondary)', lineHeight: 1.55 }}>
                Use at least {MIN_PASSWORD} characters. A forgotten password cannot be reset here, so keep it safe.
              </p>
            </>
          )}
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, justifyContent: 'flex-end' }}>
            <button
              type="button"
              className="btn-secondary"
              style={{ marginRight: 'auto' }}
              onClick={() => { setCreating(c => !c); setRepeat(''); setError(null) }}
              disabled={busy}
            >
              {creating ? 'I have an account' : 'Create an account'}
            </button>
            <button type="button" className="btn-secondary" onClick={onClose} disabled={busy}>Cancel</button>
            <button type="submit" className="btn-run-demo" disabled={busy || !username.trim() || !password || (creating && !repeat)}>
              {creating ? (busy ? 'Creating…' : 'Create account') : (busy ? 'Signing in…' : 'Sign in')}
            </button>
          </div>
        </form>
      </div>
    </>
  )
}
