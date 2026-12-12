import './PersistenceBanner.css'

/**
 * Global operational banner surfacing durable persistence, cache-reconciliation,
 * background job status, or HTTP 429 queue saturation across tabs.
 */
export default function PersistenceBanner({
  persistenceState,
  onRetrySync,
  syncing = false,
  onDismiss,
}) {
  if (!persistenceState) return null

  const {
    kind = 'info',
    title,
    message,
    investigationId,
    canRefreshFromDb = false,
  } = persistenceState

  return (
    <div
      className={`persistence-banner persistence-banner--${kind}`}
      role={kind === 'error' ? 'alert' : 'status'}
      aria-live={kind === 'error' ? 'assertive' : 'polite'}
      data-testid="persistence-banner"
    >
      <div className="persistence-banner__content">
        <strong className="persistence-banner__title">{title}</strong>
        {message && <span className="persistence-banner__message">{message}</span>}
      </div>
      <div className="persistence-banner__actions">
        {canRefreshFromDb && investigationId && typeof onRetrySync === 'function' && (
          <button
            type="button"
            className="btn-secondary persistence-banner__btn"
            onClick={() => onRetrySync(investigationId)}
            disabled={syncing}
            data-testid="persistence-refresh-btn"
          >
            {syncing ? 'Refreshing…' : 'Refresh from database'}
          </button>
        )}
        {typeof onDismiss === 'function' && (
          <button
            type="button"
            className="btn-secondary persistence-banner__btn"
            onClick={onDismiss}
            aria-label="Dismiss status notice"
          >
            Dismiss
          </button>
        )}
      </div>
    </div>
  )
}
