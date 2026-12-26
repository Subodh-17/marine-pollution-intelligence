import { useEffect, useState } from 'react'
import api from '../api'
import { getAuthToken, getAuthUsername } from '../lib/auth'
import { DECISIONS, decisionBy } from '../lib/decisions'
import './CaseDecision.css'

export default function CaseDecision({ investigation, onUpdateInvestigation }) {
  const [form, setForm] = useState({ decision: '', name: '', note: '' })
  const [saving, setSaving] = useState(false)
  const [message, setMessage] = useState(null)
  const [authEnabled, setAuthEnabled] = useState(null)
  const { decisions } = investigation
  const hasDecisions = Boolean(decisions)
  const hasToken = Boolean(getAuthToken())

  useEffect(() => {
    // When backend auth is off, a stale token in storage must not hide the name input.
    if (!hasDecisions || !hasToken || typeof api.getConfig !== 'function') return
    let cancelled = false
    Promise.resolve(api.getConfig()).then(cfg => {
      if (!cancelled && typeof cfg?.auth_enabled === 'boolean') setAuthEnabled(cfg.auth_enabled)
    }).catch(() => {})
    return () => { cancelled = true }
  }, [hasDecisions, hasToken])

  if (!decisions) return null // an older server cannot save them

  const signedIn = hasToken && authEnabled !== false
  const set = (field) => (e) => setForm(f => ({ ...f, [field]: e.target.value }))

  async function save(e) {
    e.preventDefault()
    setSaving(true)
    setMessage(null)
    try {
      const result = await api.saveDecision(investigation.id, form)
      setForm(f => ({ ...f, decision: '', note: '' }))
      setMessage(result.persisted
        ? { text: 'Your decision is saved with this case.' }
        : { warning: true, text: 'Your decision is kept only until the server restarts, because no database is connected.' })
      onUpdateInvestigation?.(prev => prev?.id === investigation.id ? { ...prev, decisions: result.decisions } : prev)
    } catch (err) {
      setMessage({ error: true, text: `Your decision was not saved. ${err?.response?.data?.detail || 'The server could not be reached. Try again.'}` })
    } finally {
      setSaving(false)
    }
  }

  return (
    <section className="case-decision" aria-labelledby="case-decision-title">
      <h2 id="case-decision-title">Your decision on this case</h2>
      {decisions.length === 0 ? <p>No person has recorded a decision yet.</p> : (
        <ul>
          {decisions.map((d, i) => (
            <li key={`${d.at}-${decisions.length - i}`}>
              <strong>{DECISIONS[d.decision] || d.decision}</strong>, {decisionBy(d)}, {new Date(d.at).toLocaleString()}
              {d.note && <span className="case-decision__note">{d.note}</span>}
            </li>
          ))}
        </ul>
      )}
      <form onSubmit={save}>
        <label>
          Decision
          <select value={form.decision} onChange={set('decision')} required>
            <option value="">Choose…</option>
            {Object.entries(DECISIONS).map(([code, label]) => <option key={code} value={code}>{label}</option>)}
          </select>
        </label>
        {signedIn
          ? <p>Signed in as <strong>{getAuthUsername()}</strong></p>
          : <label>Your name<input value={form.name} onChange={set('name')} maxLength={80} autoComplete="name" required /></label>}
        <label className="case-decision__wide">
          Note (optional)
          <textarea value={form.note} onChange={set('note')} maxLength={1000} rows={2} />
        </label>
        <button type="submit" className="btn-run-demo" disabled={saving}>{saving ? 'Saving…' : 'Save decision'}</button>
      </form>
      <p>
        This records your opinion about the slick. It does not change the software&apos;s findings and is not a finding against any ship.
        {!signedIn && ' Nobody checks your name, and everyone who opens this case can see your name and note.'}
      </p>
      {message && (
        <p role={message.error ? 'alert' : 'status'} className={message.error ? 'case-decision__error' : message.warning ? 'case-decision__warning' : 'case-decision__saved'}>
          {message.text}
        </p>
      )}
    </section>
  )
}
