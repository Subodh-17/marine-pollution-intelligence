import { useRef, useState } from 'react'
import { useDialogA11y } from '../lib/useDialogA11y'

export default function AuthLoginModal({ onClose, onLogin }) {
  const dialogRef = useRef(null)
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)

  useDialogA11y(dialogRef, () => {
    if (!busy) onClose()
  })

  const submit = async (e) => {
    e.preventDefault()
    if (busy || !username.trim() || !password) return
    setBusy(true)
    setError(null)
    try {
      await onLogin(username.trim(), password)
      onClose()
    } catch (err) {
      setError(err?.response?.data?.detail || 'Sign in failed. Check username and password.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <div className="drawer-backdrop" onClick={() => { if (!busy) onClose() }} />
      <form
        ref={dialogRef}
        tabIndex={-1}
        onSubmit={submit}
        className="panel modal-dialog-panel"
        role="dialog"
        aria-modal="true"
        aria-labelledby="auth-login-title"
        style={{
          position: 'fixed', top: '50%', left: '50%', transform: 'translate(-50%,-50%)',
          zIndex: 905, width: 400, maxWidth: '92vw',
        }}
      >
        <h3 id="auth-login-title" style={{ marginTop: 0, fontFamily: 'var(--font-display)' }}>
          Authentication Required
        </h3>
        <p style={{ fontSize: 12.5, color: 'var(--text-secondary)', lineHeight: 1.55 }}>
          This deployment enforces authenticated access (`AUTH_ENABLED=true`). Sign in to view protected
          investigations and SAR imagery.
        </p>
        {error && (
          <div style={{ color: 'var(--signal-coral)', fontSize: 12.5, marginBottom: 10 }}>
            {error}
          </div>
        )}
        <label style={{ display: 'block', marginBottom: 10, fontSize: 12, color: 'var(--text-secondary)' }}>
          Username
          <input
            type="text"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            autoComplete="username"
            required
            style={{ width: '100%', marginTop: 4, padding: '8px 10px' }}
          />
        </label>
        <label style={{ display: 'block', marginBottom: 14, fontSize: 12, color: 'var(--text-secondary)' }}>
          Password
          <input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            autoComplete="current-password"
            required
            style={{ width: '100%', marginTop: 4, padding: '8px 10px' }}
          />
        </label>
        <div style={{ display: 'flex', gap: 10, justifyContent: 'flex-end' }}>
          <button type="button" className="btn-secondary" onClick={onClose} disabled={busy}>Cancel</button>
          <button type="submit" className="btn-run-demo" disabled={busy || !username.trim() || !password}>
            {busy ? 'Signing in…' : 'Sign in'}
          </button>
        </div>
      </form>
    </>
  )
}
