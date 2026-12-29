import './Header.css'
import ThemeToggle from './ThemeToggle'
import { shortId } from '../lib/formatters'

function RadarMark() {
  return (
    <svg className="header__mark" viewBox="0 0 26 26" fill="none" xmlns="http://www.w3.org/2000/svg">
      <circle cx="13" cy="13" r="11" stroke="var(--signal-cyan-dim)" strokeWidth="1.2" />
      <circle cx="13" cy="13" r="6.5" stroke="var(--signal-cyan-dim)" strokeWidth="1" />
      <path d="M13 13 L13 2.2 A10.8 10.8 0 0 1 23.8 13 Z" fill="var(--signal-cyan)" opacity="0.55" />
      <circle cx="13" cy="13" r="1.6" fill="var(--signal-amber)" />
    </svg>
  )
}

export default function Header({
  investigationId,
  onRunDemo,
  running,
  onUploadClick,
  onUploadSatelliteClick,
  authUsername,
  authRequired,
  onSignOut,
  onOpenSignIn,
}) {
  return (
    <header className="header">
      <div className="header__brand">
        <RadarMark />
        <div className="header__title">
          Marine Pollution Intelligence
          {investigationId
            ? <small title={investigationId}>Investigation #{shortId(investigationId)}</small>
            : <small>Oil slick detection, drift and ship evidence</small>}
        </div>
      </div>
      <div className="header__actions">
        <ThemeToggle />
        {authUsername && (
          <button
            type="button"
            className="btn-secondary"
            data-testid="logout-btn"
            onClick={onSignOut}
            title={`Signed in as ${authUsername}`}
          >
            Sign out<span className="header__user"> ({authUsername})</span>
          </button>
        )}
        {!authUsername && authRequired && (
          <button
            type="button"
            className="btn-secondary"
            data-testid="signin-btn"
            onClick={onOpenSignIn}
          >
            Sign in
          </button>
        )}
        <button type="button" className="btn-secondary" onClick={onUploadSatelliteClick}>Analyze satellite image</button>
        <button type="button" className="btn-secondary" onClick={onUploadClick}>Analyze AIS data</button>
        {/* No onRunDemo on the start page: its own "Run demo" button is right below. */}
        {onRunDemo && (
          <button type="button" className="btn-run-demo" onClick={onRunDemo} disabled={running}>
            {running && <span className="spinner" aria-hidden="true" />}
            {running ? 'Analyzing…' : 'Run demo'}
          </button>
        )}
      </div>
    </header>
  )
}
