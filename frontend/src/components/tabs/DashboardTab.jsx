import { useEffect, useState } from 'react'
import KpiCards from '../KpiCards'
import DataSourceIndicator from '../DataSourceIndicator'
import InteractiveMap from '../InteractiveMap'
import api from '../../api'
import { DECISIONS, decisionBy } from '../../lib/decisions'
import { isLocationUnknown } from '../../lib/location'

function isPlainObject(v) {
  return Boolean(v) && typeof v === 'object' && !Array.isArray(v)
}

function isValidNonNegInt(v) {
  return typeof v === 'number' && Number.isFinite(v) && Number.isInteger(v) && v >= 0
}

function isValidPrimitiveField(v) {
  return v == null || typeof v === 'string' || typeof v === 'number' || typeof v === 'boolean'
}

function isValidCommandCenterPayload(data) {
  if (!isPlainObject(data)) return false
  const inc = data.incidents
  if (!isPlainObject(inc)) return false
  for (const key of ['total_investigations', 'confirmed_oil', 'lookalike_count', 'review_required']) {
    if (!isValidNonNegInt(inc[key])) return false
  }
  if (inc.no_oil_count !== undefined && !isValidNonNegInt(inc.no_oil_count)) return false
  if (inc.confirmed_oil + inc.lookalike_count + (inc.no_oil_count ?? 0) + inc.review_required > inc.total_investigations) {
    return false
  }
  if (data.data_sources !== undefined && !isPlainObject(data.data_sources)) return false
  if (data.data_sources?.persistence != null && !isPlainObject(data.data_sources.persistence)) return false
  if (data.model_readiness !== undefined && data.model_readiness !== null && !isPlainObject(data.model_readiness)) return false
  if (data.recent_acquisitions !== undefined) {
    if (!Array.isArray(data.recent_acquisitions)) return false
    for (const item of data.recent_acquisitions) {
      if (!isPlainObject(item)) return false
      for (const f of ['id', 'created_at', 'mode', 'detector_provenance', 'area_km2', 'slick_quartile', 'attribution_status', 'candidate_count']) {
        if (!isValidPrimitiveField(item[f])) return false
      }
      if (item.latest_decision != null && !['decision', 'name', 'at'].every(f => typeof item.latest_decision[f] === 'string')) return false
    }
  }
  return true
}

function sourceStatus(source) {
  if (/SYNTHETIC/.test(source || '')) return { label: 'DEMO SIM', color: 'var(--signal-amber)' }
  if (/UPLOADED/.test(source || '')) return { label: 'UPLOADED', color: 'var(--signal-green)' }
  if (source === 'LIVE_AIS') return { label: 'LIVE', color: 'var(--signal-green)' }
  return { label: 'NO DATA', color: 'var(--signal-coral)' }
}

function weatherStatus(env, provider) {
  if (!env) return { label: 'NOT CHECKED', color: 'var(--text-muted)' }
  if (/SYNTHETIC/.test(provider || env.source || '')) return { label: 'DEMO SIM', color: 'var(--signal-amber)' }
  if (provider === 'UNAVAILABLE' || env.source === 'UNAVAILABLE') return { label: 'UNAVAILABLE', color: 'var(--signal-coral)' }
  if (!provider || provider === 'NOT_RECORDED') return { label: 'NOT RECORDED', color: 'var(--signal-amber)' }
  return { label: 'ACTIVE', color: 'var(--signal-green)' }
}

export default function DashboardTab({
  investigation,
  selectedMmsi,
  onSelectVessel,
  onRunDemo,
  onUploadAis,
  onUploadSatellite,
  onSelectInvestigation,
}) {
  // Global command-center statistics. Keyed by request so a refetch (new
  // investigation or Retry) never shows the previous response as current,
  // and a failed request never falls back to numbers made up from the
  // currently open investigation.
  const [reloadCount, setReloadCount] = useState(0)
  const requestKey = `${investigation?.id ?? ''}#${reloadCount}`
  const [ccState, setCcState] = useState({ key: null, data: null, error: null })
  const hasCommandCenterApi = typeof api?.getCommandCenter === 'function'

  useEffect(() => {
    let cancelled = false
    if (!hasCommandCenterApi) return undefined
    api.getCommandCenter()
      .then((data) => {
        if (cancelled) return
        // A 200 without valid incident totals (e.g. {} or { incidents: [] })
        // is not usable as global statistics; treat it as an error instead.
        if (!isValidCommandCenterPayload(data)) {
          setCcState({
            key: requestKey,
            data: null,
            error: {
              kind: 'invalid',
              status: null,
              detail: 'The command-center response was incomplete (no incident totals).',
            },
          })
          return
        }
        setCcState({ key: requestKey, data, error: null })
      })
      .catch((err) => {
        if (!cancelled) {
          const detail = err?.response?.data?.detail
          const status = err?.response?.status ?? null
          setCcState({
            key: requestKey,
            data: null,
            error: {
              kind: status ? 'http' : 'network',
              status,
              detail: typeof detail === 'string' ? detail : null,
            },
          })
        }
      })
    return () => { cancelled = true }
  }, [requestKey, hasCommandCenterApi])

  const isCurrent = ccState.key === requestKey
  const commandData = isCurrent ? ccState.data : null
  const commandError = isCurrent ? ccState.error : null
  const commandLoading = hasCommandCenterApi && !isCurrent
  const retryCommandCenter = () => setReloadCount((n) => n + 1)

  // Persistence health as reported by the backend contract
  // (data_sources.persistence). REAL-TIME requires OPERATIONAL, durable === true,
  // complete === true, and is_fallback !== true.
  const persistence = commandData?.data_sources?.persistence || null
  const persistenceStatus = typeof persistence?.status === 'string' && persistence.status ? persistence.status : null
  const hasValidDurable = typeof persistence?.durable === 'boolean'
  const hasValidComplete = typeof persistence?.complete === 'boolean'
  const isPersistenceDurable = persistence?.durable === true
  const isPersistenceComplete = persistence?.complete === true
  const isPersistenceContradicted = (
    persistenceStatus === 'OPERATIONAL'
    && (persistence?.durable === false || persistence?.complete === false || persistence?.is_fallback === true)
  )
  const isPersistenceUnverified = (
    persistenceStatus === 'OPERATIONAL'
    && !isPersistenceContradicted
    && (!hasValidDurable || !hasValidComplete)
  )
  const isPersistenceOperational = (
    persistenceStatus === 'OPERATIONAL'
    && isPersistenceDurable
    && isPersistenceComplete
    && persistence?.is_fallback !== true
  )
  // Health not reported at all (older backend): never claim REAL-TIME.
  const persistenceUnknown = Boolean(commandData) && !persistenceStatus
  const errorLabel = commandError
    ? (commandError.kind === 'invalid'
      ? 'INVALID RESPONSE'
      : commandError.status ? `HTTP ${commandError.status}` : 'UNREACHABLE')
    : null

  // Investigation-specific (this scene only) - shown separately, never as
  // a substitute for the global totals.
  const attrStatus = investigation?.satellite?.attribution_gating?.status || investigation?.satellite?.attribution_status
  const oilStatus = investigation?.satellite?.scene_classification?.oil_status

  const incidents = commandData?.incidents || null
  const fmtCount = (value) => (incidents ? value : '—')

  const modelReadiness = commandData?.model_readiness
  const honestMetrics = modelReadiness?.honest_metrics || {}

  const sarSource = sourceStatus(investigation?.satellite?.source)
  const aisSource = sourceStatus(investigation?.ais_summary?.ais_source)
  const env = investigation?.environment
  const currentSource = weatherStatus(env, env?.current_provider)
  const windSource = weatherStatus(env, env?.wind_provider)
  const geo = investigation?.satellite?.geometry
  const locationUnknown = isLocationUnknown(investigation)
  const gating = investigation?.satellite?.attribution_gating || {}

  return (
    <div className="command-center-workspace">
      {/* Workspace Header */}
      <div className="section-head">
        <div>
          <span className="eyebrow">Coastal Surveillance & Environmental Protection</span>
          <h1 className="page-title">Maritime Pollution Intelligence Command Center</h1>
        </div>
        <div className="header-status-strip" style={{ display: 'flex', gap: '8px', alignItems: 'center' }}>
          <span className="bento-badge bento-badge--cyan">
            RUNTIME: {modelReadiness?.runtime ? modelReadiness.runtime.toUpperCase() : 'ONNX / CPU'}
          </span>
          <span className="bento-badge bento-badge--green">
            SAFETY GATING: FAIL-CLOSED
          </span>
        </div>
      </div>

      {/* Fail-closed Attribution Warning Banner */}
      {gating.gated && (
        <div className="safety-alert-banner safety-alert-banner--amber">
          <div style={{ flexShrink: 0, marginTop: '2px' }}>
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="var(--signal-amber)" strokeWidth="2">
              <path d="M10.29 3.86L1.82 18a2 2 0 001.71 3h16.94a2 2 0 001.71-3L13.71 3.86a2 2 0 00-3.42 0z"/>
              <line x1="12" y1="9" x2="12" y2="13"/>
              <line x1="12" y1="17" x2="12.01" y2="17"/>
            </svg>
          </div>
          <div>
            <strong style={{ color: 'var(--signal-amber)', fontSize: '13px', display: 'block', marginBottom: '2px' }}>
              ATTRIBUTION SAFETY GATE ACTIVE: {gating.status}
            </strong>
            <span style={{ fontSize: '12px', color: 'var(--text-secondary)', lineHeight: 1.5 }}>
              {gating.reason} Candidate vessel ranking has been safely withheld to avoid false accusations against commercial mariners.
            </span>
          </div>
        </div>
      )}

      {/* Active Data Source Provenance Indicator & KPI Summary */}
      {investigation && (
        <>
          <DataSourceIndicator
            dataSources={investigation.data_sources}
            geolocationSource={investigation.satellite?.geolocation_source}
            geolocationAssumed={investigation.satellite?.geolocation_is_assumed}
          />
          <KpiCards investigation={investigation} />
        </>
      )}

      {/* Primary Bento Grid */}
      <div className="bento-grid">
        {/* Bento Cell 1: Interactive Map (Span 8) */}
        <div className="bento-card bento-col-8" style={{ minHeight: '480px', padding: '12px' }}>
          <div className="bento-card__header">
            <h2 className="bento-card__title">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="var(--signal-cyan)" strokeWidth="2">
                <circle cx="12" cy="12" r="10"/>
                <polygon points="16.24 7.76 14.12 14.12 7.76 16.24 9.88 9.88 16.24 7.76"/>
              </svg>
              Tactical Maritime Map
            </h2>
            <div style={{ display: 'flex', gap: '6px' }}>
              {investigation ? (
                <span className={`bento-badge ${sarSource.label === 'DEMO SIM' ? 'bento-badge--amber' : 'bento-badge--green'}`}>{sarSource.label === 'DEMO SIM' ? 'DEMO SCENARIO' : 'INVESTIGATION'} #{investigation.id}</span>
              ) : (
                <span className="bento-badge bento-badge--amber">AWAITING INVESTIGATION</span>
              )}
            </div>
          </div>

          {investigation ? (
            <InteractiveMap
              investigation={investigation}
              height={430}
              selectedMmsi={selectedMmsi}
              onSelectVessel={onSelectVessel}
            />
          ) : (
            <div style={{
              height: '430px',
              display: 'flex',
              flexDirection: 'column',
              alignItems: 'center',
              justifyContent: 'center',
              background: 'var(--bg-inset)',
              borderRadius: 'var(--radius-sm)',
              border: '1px dashed var(--border-hairline)',
              padding: '24px',
              textAlign: 'center',
            }}>
              <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="var(--signal-cyan)" strokeWidth="1.5" style={{ opacity: 0.6, marginBottom: '12px' }}>
                <circle cx="12" cy="12" r="9"/>
                <path d="M12 3v18M3 12h18"/>
                <circle cx="12" cy="12" r="4"/>
              </svg>
              <h3 style={{ margin: '0 0 8px 0', fontFamily: 'var(--font-display)', color: 'var(--text-primary)' }}>
                No Active Geospatial Track Loaded
              </h3>
              <p style={{ margin: '0 0 16px 0', fontSize: '13px', color: 'var(--text-secondary)', maxWidth: '420px' }}>
                Launch a demonstration investigation or upload custom Sentinel-1 SAR imagery to render the interactive slick polygon, hindcast origin trajectory, and AIS vessel tracks.
              </p>
              {onRunDemo && (
                <button className="bento-action-btn bento-action-btn--primary" onClick={onRunDemo}>
                  ▶ RUN STANDARD DEMO INVESTIGATION
                </button>
              )}
            </div>
          )}
        </div>

        {/* Bento Cell 2: Surveillance Queue & Incident Stats (Span 4) */}
        <div className="bento-card bento-card--glass bento-col-4">
          <div className="bento-card__header">
            <h2 className="bento-card__title">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="var(--signal-amber)" strokeWidth="2">
                <path d="M18 8A6 6 0 006 8c0 7-3 9-3 9h18s-3-2-3-9"/>
                <path d="M13.73 21a2 2 0 01-3.46 0"/>
              </svg>
              Surveillance Posture
            </h2>
            {commandLoading ? (
              <span className="bento-badge bento-badge--cyan">LOADING</span>
            ) : commandError || !hasCommandCenterApi ? (
              <span className="bento-badge bento-badge--coral">
                {commandError?.status ? `HTTP ${commandError.status}` : commandError?.kind === 'invalid' ? 'INVALID RESPONSE' : 'UNAVAILABLE'}
              </span>
            ) : isPersistenceOperational ? (
              <span className="bento-badge bento-badge--cyan">REAL-TIME</span>
            ) : (persistenceUnknown || isPersistenceUnverified) ? (
              <span className="bento-badge bento-badge--amber">UNKNOWN</span>
            ) : persistenceStatus ? (
              <span className={`bento-badge ${persistenceStatus === 'DISABLED' ? 'bento-badge--amber' : 'bento-badge--coral'}`}>
                {isPersistenceContradicted ? 'DEGRADED' : persistenceStatus}
              </span>
            ) : null}
          </div>

          {(commandError || !hasCommandCenterApi) && (
            <div
              role="alert"
              data-testid="command-center-error"
              className="caveat-note"
              style={{ borderLeftColor: 'var(--signal-coral)', marginTop: 0, marginBottom: '12px' }}
            >
              <strong>Global dashboard statistics are unavailable</strong>
              {commandError?.status ? ` (HTTP ${commandError.status})` : ''}.
              {commandError?.detail ? <> {commandError.detail}</> : null}
              {' '}The totals below are not shown rather than estimated from the open investigation.
              {hasCommandCenterApi && (
                <div style={{ marginTop: '8px' }}>
                  <button type="button" className="btn-secondary" onClick={retryCommandCenter}>
                    Retry
                  </button>
                </div>
              )}
            </div>
          )}

          {persistenceUnknown && (
            <div
              role="status"
              data-testid="persistence-unknown-notice"
              className="caveat-note"
              style={{ borderLeftColor: 'var(--signal-amber)', marginTop: 0, marginBottom: '12px' }}
            >
              <strong>Persistence health not reported</strong> - the backend did not include
              persistence status, so whether these counts are durable and complete is unknown.
            </div>
          )}

          {persistenceStatus && !isPersistenceOperational && (
            <div
              role="status"
              data-testid="persistence-notice"
              className="caveat-note"
              style={{
                borderLeftColor: persistenceStatus === 'DISABLED' ? 'var(--signal-amber)' : 'var(--signal-coral)',
                marginTop: 0,
                marginBottom: '12px',
              }}
            >
              <strong>Persistence: {persistenceStatus}</strong>
              {persistence.backend ? ` (${persistence.backend})` : ''}
              {' - '}
              {persistence.fallback_reason
                || (persistenceStatus === 'DISABLED'
                  ? 'Database persistence is disabled; these counts come from this server process only.'
                  : isPersistenceUnverified
                    ? 'Persistence durability or completeness metadata is missing or invalid; health cannot be verified.'
                    : 'Counts are not confirmed durable and complete from the database.')}
              {(persistence.durable === false || persistence.complete === false) && (
                <div style={{ marginTop: '4px', fontFamily: 'var(--font-mono)', fontSize: '11px' }}>
                  {[
                    persistence.durable === false ? 'NOT DURABLE (lost on restart)' : null,
                    persistence.complete === false ? 'MAY BE INCOMPLETE' : null,
                  ].filter(Boolean).join(' · ')}
                </div>
              )}
            </div>
          )}

          <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '10px', marginBottom: '16px' }}>
            <div style={{ background: 'var(--bg-inset)', padding: '12px', borderRadius: '4px', border: '1px solid var(--border-hairline)' }}>
              <div style={{ fontSize: '10px', fontFamily: 'var(--font-mono)', color: 'var(--text-muted)' }}>TOTAL SCENES</div>
              <div style={{ fontSize: '24px', fontWeight: 'bold', fontFamily: 'var(--font-display)', color: 'var(--text-primary)' }}>
                {fmtCount(incidents?.total_investigations)}
              </div>
            </div>
            <div style={{ background: 'var(--bg-inset)', padding: '12px', borderRadius: '4px', border: '1px solid var(--border-hairline)' }}>
              <div style={{ fontSize: '10px', fontFamily: 'var(--font-mono)', color: 'var(--signal-coral)' }}>MODEL SAYS OIL (NOT REVIEWED)</div>
              <div style={{ fontSize: '24px', fontWeight: 'bold', fontFamily: 'var(--font-display)', color: 'var(--signal-coral)' }}>
                {fmtCount(incidents?.confirmed_oil)}
              </div>
            </div>
            <div style={{ background: 'var(--bg-inset)', padding: '12px', borderRadius: '4px', border: '1px solid var(--border-hairline)' }}>
              <div style={{ fontSize: '10px', fontFamily: 'var(--font-mono)', color: 'var(--signal-amber)' }}>LOOKALIKES</div>
              <div style={{ fontSize: '24px', fontWeight: 'bold', fontFamily: 'var(--font-display)', color: 'var(--signal-amber)' }}>
                {fmtCount(incidents?.lookalike_count)}
              </div>
            </div>
            <div style={{ background: 'var(--bg-inset)', padding: '12px', borderRadius: '4px', border: '1px solid var(--border-hairline)' }}>
              <div style={{ fontSize: '10px', fontFamily: 'var(--font-mono)', color: 'var(--signal-cyan)' }}>REVIEW QUEUE</div>
              <div style={{ fontSize: '24px', fontWeight: 'bold', fontFamily: 'var(--font-display)', color: 'var(--signal-cyan)' }}>
                {fmtCount(incidents?.review_required)}
              </div>
            </div>
          </div>

          {investigation && (
            <div
              data-testid="current-investigation-status"
              style={{ fontSize: '11px', color: 'var(--text-muted)', marginTop: '-8px', marginBottom: '14px', lineHeight: 1.5 }}
            >
              <span style={{ fontFamily: 'var(--font-mono)' }}>CURRENT INVESTIGATION ONLY</span>
              {' '}(this scene, not included as a global total): {' '}
              <span style={{ fontFamily: 'var(--font-mono)', color: 'var(--text-secondary)' }}>
                {attrStatus || 'NOT_RUN'}
                {oilStatus ? ` · ${oilStatus}` : ''}
              </span>
            </div>
          )}

          <div style={{ borderTop: '1px solid var(--border-hairline)', paddingTop: '12px' }}>
            <div style={{ fontSize: '11px', fontFamily: 'var(--font-mono)', color: 'var(--text-muted)', marginBottom: '8px' }}>
              DATA INGESTION PIPELINES
            </div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: '6px', fontSize: '12px' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }} data-testid="persistence-row">
                <span style={{ color: 'var(--text-secondary)' }}>Investigation Database:</span>
                <span
                  style={{
                    fontFamily: 'var(--font-mono)',
                    color: isPersistenceOperational
                      ? 'var(--signal-green)'
                      : persistenceStatus === 'DISABLED' || persistenceStatus === 'OPERATIONAL' || commandLoading
                        ? 'var(--signal-amber)'
                        : 'var(--signal-coral)',
                  }}
                >
                  ● {commandLoading
                    ? 'CHECKING'
                    : commandError
                      ? errorLabel
                      : isPersistenceUnverified
                        ? 'UNKNOWN'
                        : isPersistenceContradicted
                          ? (persistence?.durable === false
                            ? 'DEGRADED (NOT DURABLE)'
                            : persistence?.is_fallback === true
                              ? 'DEGRADED (FALLBACK)'
                              : 'DEGRADED (INCOMPLETE)')
                          : (persistenceStatus || 'UNKNOWN')}
                </span>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }} data-testid="sar-source-row">
                <span style={{ color: 'var(--text-secondary)' }}>SAR Imagery:</span>
                <span style={{ color: sarSource.color, fontFamily: 'var(--font-mono)' }}>● {sarSource.label}</span>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }} data-testid="ais-source-row">
                <span style={{ color: 'var(--text-secondary)' }}>AIS Vessel Data:</span>
                <span style={{ color: aisSource.color, fontFamily: 'var(--font-mono)' }}>● {aisSource.label}</span>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }} data-testid="current-source-row">
                <span style={{ color: 'var(--text-secondary)' }}>Ocean Current (CMEMS):</span>
                <span style={{ color: currentSource.color, fontFamily: 'var(--font-mono)' }} title={env?.fallback_reason}>● {currentSource.label}</span>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }} data-testid="wind-source-row">
                <span style={{ color: 'var(--text-secondary)' }}>Atmospheric Wind (ECMWF):</span>
                <span style={{ color: windSource.color, fontFamily: 'var(--font-mono)' }} title={env?.fallback_reason}>● {windSource.label}</span>
              </div>
              {investigation?.environment?.fallback_reason && (
                <div style={{ fontSize: '11px', color: 'var(--text-muted)', marginTop: '8px', padding: '6px 8px', background: 'rgba(255,255,255,0.03)', borderRadius: '4px', lineHeight: 1.4 }}>
                  <strong style={{ color: investigation?.environment?.source === 'UNAVAILABLE' ? 'var(--signal-coral)' : 'var(--signal-amber)' }}>
                    {investigation?.environment?.source === 'UNAVAILABLE' ? 'Metocean Notice: ' : 'Metocean Note: '}
                  </strong>
                  {investigation.environment.fallback_reason.length > 110
                    ? investigation.environment.fallback_reason.slice(0, 110) + '…'
                    : investigation.environment.fallback_reason}
                </div>
              )}
            </div>
          </div>
        </div>

        {/* Bento Cell 3: Model Reliability & Honesty Metrics Card (Span 4) */}
        <div className="bento-card bento-col-4">
          <div className="bento-card__header">
            <h2 className="bento-card__title">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="var(--signal-green)" strokeWidth="2">
                <rect x="2" y="3" width="20" height="14" rx="2" ry="2"/>
                <line x1="8" y1="21" x2="16" y2="21"/>
                <line x1="12" y1="17" x2="12" y2="21"/>
              </svg>
              Model accuracy
            </h2>
            <span className="bento-badge bento-badge--green">BENCHMARKED</span>
          </div>

          <div style={{ fontSize: '12px', color: 'var(--text-secondary)', marginBottom: '12px' }}>
            &ldquo;Whole app&rdquo; is what an upload gets, on {honestMetrics.full_pipeline?.num_scenes ?? 'the'} test scenes, without those known to overlap with the training data.{honestMetrics.full_pipeline?.scenes_not_readable > 0 && ` The app refused to judge ${honestMetrics.full_pipeline.scenes_not_readable} of them (more than half empty); they count as wrong and were not checked for overlap.`} The other figures test each model alone on all 450 test scenes, 81 of which overlap with training scenes.
          </div>

          <div style={{ display: 'flex', flexDirection: 'column', gap: '8px', fontSize: '12px' }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', padding: '6px 8px', background: 'var(--bg-inset)', borderRadius: '4px' }}>
              <span>Classifier alone, AUROC (Oil vs Rest):</span>
              <strong style={{ color: 'var(--signal-cyan)', fontFamily: 'var(--font-mono)' }}>
                {honestMetrics.classifier_metrics?.auroc != null ? honestMetrics.classifier_metrics.auroc : 'Unavailable'}
              </strong>
            </div>
            <div style={{ display: 'flex', justifyContent: 'space-between', padding: '6px 8px', background: 'var(--bg-inset)', borderRadius: '4px' }}>
              <span>Whole app, scenes without oil called oil:</span>
              <strong style={{ color: 'var(--signal-green)', fontFamily: 'var(--font-mono)' }}>
                {honestMetrics.full_pipeline ? `${(honestMetrics.full_pipeline.false_alarm_rate * 100).toFixed(1)}%` : 'Unavailable'}
              </strong>
            </div>
            <div style={{ display: 'flex', justifyContent: 'space-between', padding: '6px 8px', background: 'var(--bg-inset)', borderRadius: '4px' }}>
              <span>Whole app, share of oil area found:</span>
              <strong style={{ color: 'var(--signal-amber)', fontFamily: 'var(--font-mono)' }}>
                {honestMetrics.full_pipeline ? `${(honestMetrics.full_pipeline.oil_pixel_recall * 100).toFixed(1)}%` : 'Unavailable'}
              </strong>
            </div>
            <div style={{ display: 'flex', justifyContent: 'space-between', padding: '6px 8px', background: 'var(--bg-inset)', borderRadius: '4px' }}>
              <span>Segmenter alone, average recall per oil scene:</span>
              <strong style={{ color: 'var(--text-primary)', fontFamily: 'var(--font-mono)' }}>
                {honestMetrics.oil_scene_macro?.recall != null ? `${(honestMetrics.oil_scene_macro.recall * 100).toFixed(1)}%` : 'Unavailable'}
              </strong>
            </div>
          </div>

          <div style={{ marginTop: '12px', padding: '8px', background: 'rgba(255, 184, 77, 0.08)', borderRadius: '4px', borderLeft: '3px solid var(--signal-amber)' }}>
            <div style={{ fontSize: '11px', color: 'var(--signal-amber)', fontWeight: '600', marginBottom: '2px' }}>
              Q4 Large-Slick Under-segmentation
            </div>
            <div style={{ fontSize: '11px', color: 'var(--text-secondary)', lineHeight: 1.4 }}>
              Large slicks (&gt;11% frame) exhibit lower segmenter pixel recall due to ~50px U-Net receptive-field limits while precision remains conservative against false expansion.
            </div>
          </div>
        </div>

        {/* Bento Cell 4: Active Spill Diagnostics & Telemetry (Span 4) */}
        <div className="bento-card bento-col-4">
          <div className="bento-card__header">
            <h2 className="bento-card__title">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="var(--signal-coral)" strokeWidth="2">
                <path d="M12 2.69l5.66 5.66a8 8 0 11-11.31 0z"/>
              </svg>
              Slick Characterization & Geometry
            </h2>
            {geo ? (
              <span className="bento-badge bento-badge--coral">DETECTED</span>
            ) : (
              <span className="bento-badge bento-badge--cyan">STANDBY</span>
            )}
          </div>

          {geo ? (
            <div style={{ display: 'flex', flexDirection: 'column', gap: '8px', fontSize: '12px' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span style={{ color: 'var(--text-secondary)' }}>Measured Area:</span>
                <strong style={{ color: 'var(--text-primary)', fontFamily: 'var(--font-mono)' }}>{locationUnknown ? `${geo.area_px} pixels` : `${geo.area_km2} km²`}</strong>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span style={{ color: 'var(--text-secondary)' }}>Size Quartile:</span>
                <span className="bento-badge bento-badge--amber" style={{ padding: '1px 6px' }}>
                  {geo.slick_quartile ? geo.slick_quartile.toUpperCase() : 'CALCULATED'}
                </span>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span style={{ color: 'var(--text-secondary)' }}>Perimeter / Length:</span>
                <span style={{ fontFamily: 'var(--font-mono)' }}>{locationUnknown ? 'Location unknown' : `${geo.perimeter_km} km / ${geo.length_km} km`}</span>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span style={{ color: 'var(--text-secondary)' }}>Aspect Ratio / Orientation:</span>
                <span style={{ fontFamily: 'var(--font-mono)' }}>{geo.aspect_ratio} : 1{locationUnknown ? '' : ` (${geo.orientation_deg}°)`}</span>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span style={{ color: 'var(--text-secondary)' }}>Connected Components:</span>
                <span style={{ fontFamily: 'var(--font-mono)' }}>{geo.component_count ?? 1} parts (weighted centroid)</span>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span style={{ color: 'var(--text-secondary)' }}>Centroid Location:</span>
                <span style={{ fontFamily: 'var(--font-mono)', color: 'var(--signal-cyan)' }}>
                  {locationUnknown ? 'Location unknown' : `${geo.centroid_lat}°, ${geo.centroid_lon}°`}
                </span>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                <span style={{ color: 'var(--text-secondary)' }}>Attribution Candidates:</span>
                <span style={{ fontFamily: 'var(--font-mono)', color: gating.gated ? 'var(--signal-amber)' : 'var(--signal-coral)', fontWeight: 'bold' }}>
                  {gating.gated ? '0 (WITHHELD)' : `${investigation?.candidates?.length ?? 0} vessels ranked`}
                </span>
              </div>
            </div>
          ) : (
            <div style={{ padding: '20px 0', textAlign: 'center', color: 'var(--text-secondary)', fontSize: '13px' }}>
              No slick geometry in active buffer. Ingest satellite imagery to run characterization.
            </div>
          )}
        </div>

        {/* Bento Cell 5: Quick Action Launcher (Span 4) */}
        <div className="bento-card bento-col-4">
          <div className="bento-card__header">
            <h2 className="bento-card__title">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="var(--signal-cyan)" strokeWidth="2">
                <polygon points="5 3 19 12 5 21 5 3"/>
              </svg>
              Mission Operations
            </h2>
            <span className="bento-badge bento-badge--cyan">INTERACTIVE</span>
          </div>

          <div style={{ display: 'flex', flexDirection: 'column', gap: '10px' }}>
            {onRunDemo && (
              <button
                className="bento-action-btn bento-action-btn--primary"
                onClick={onRunDemo}
                style={{ width: '100%', justifyContent: 'center', padding: '10px' }}
              >
                ▶ RUN DEMO INVESTIGATION
              </button>
            )}

            {onUploadSatellite && (
              <button
                className="bento-action-btn"
                onClick={onUploadSatellite}
                style={{ width: '100%', justifyContent: 'center' }}
              >
                🛰 UPLOAD REAL SAR GEOTIFF (VV+VH)
              </button>
            )}

            {onUploadAis && (
              <button
                className="bento-action-btn"
                onClick={onUploadAis}
                style={{ width: '100%', justifyContent: 'center' }}
              >
                🚢 INGEST CUSTOM AIS TRAFFIC (CSV)
              </button>
            )}
          </div>

          <p style={{ fontSize: '11px', color: 'var(--text-muted)', marginTop: '12px', lineHeight: 1.4 }}>
            Processes Sentinel-1 single-band or dual-polarization imagery through despeckling, normalization, segmentation, advection hindcast, and AIS spatial-temporal correlation.
          </p>
        </div>

        {/* Bento Cell 6: Recent Satellite Acquisitions & Incident Stream (Span 12) */}
        <div className="bento-card bento-col-12">
          <div className="bento-card__header">
            <h2 className="bento-card__title">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="var(--signal-cyan)" strokeWidth="2">
                <polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/>
              </svg>
              Recent Satellite Acquisitions & Incident Log
            </h2>
            {commandData ? (
              <span className="bento-badge bento-badge--cyan">
                {commandData.recent_acquisitions?.length ?? 0} LOGGED INCIDENTS
              </span>
            ) : (
              <span className={`bento-badge ${commandLoading ? 'bento-badge--cyan' : 'bento-badge--coral'}`}>
                {commandLoading ? 'LOADING' : 'UNAVAILABLE'}
              </span>
            )}
          </div>

          {persistenceStatus && !isPersistenceOperational ? (
            <p data-testid="incident-log-source-note" style={{ fontSize: '11px', color: 'var(--signal-amber)', margin: '0 0 8px 0' }}>
              {isPersistenceUnverified
                ? 'Persistence metadata is incomplete - whether these records are durable and complete is unknown.'
                : `Showing ${persistence.summary_source === 'in_memory_fallback' ? 'in-memory fallback' : 'in-memory'} records (${persistenceStatus}) - not confirmed from a writable durable database.`}
            </p>
          ) : persistenceUnknown ? (
            <p data-testid="incident-log-source-note" style={{ fontSize: '11px', color: 'var(--signal-amber)', margin: '0 0 8px 0' }}>
              Persistence health not reported - whether these records are durable is unknown.
            </p>
          ) : null}

          {!commandData ? (
            <div style={{ padding: '16px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px' }}>
              {commandLoading
                ? 'Loading incident log…'
                : 'Incident log unavailable - global dashboard statistics could not be loaded.'}
            </div>
          ) : commandData.recent_acquisitions && commandData.recent_acquisitions.length > 0 ? (
            <div style={{ overflowX: 'auto' }}>
              <table className="rank-table" style={{ width: '100%', fontSize: '12px' }}>
                <thead>
                  <tr>
                    <th>Incident ID</th>
                    <th>Analysed</th>
                    <th>Mode</th>
                    <th>Detector Provenance</th>
                    <th>Area (km²)</th>
                    <th>Size Quartile</th>
                    <th>Attribution State</th>
                    <th>Vessels</th>
                    <th>Human decision</th>
                  </tr>
                </thead>
                <tbody>
                  {commandData.recent_acquisitions.map((item) => (
                    <tr
                      key={item.id}
                      style={{ cursor: onSelectInvestigation ? 'pointer' : 'default' }}
                      onClick={() => onSelectInvestigation && onSelectInvestigation(item.id)}
                    >
                      <td style={{ fontFamily: 'var(--font-mono)', fontWeight: 'bold', color: 'var(--signal-cyan)' }}>
                        #{item.id}
                      </td>
                      <td style={{ fontFamily: 'var(--font-mono)', color: 'var(--text-secondary)' }}>
                        {item.created_at ? new Date(/(?:Z|[+-]\d\d:\d\d)$/i.test(item.created_at) ? item.created_at : `${item.created_at}Z`).toLocaleString() : '—'}
                      </td>
                      <td>{item.mode}</td>
                      <td>
                        <span className="bento-badge bento-badge--cyan" style={{ fontSize: '10px' }}>
                          {item.detector_provenance}
                        </span>
                      </td>
                      <td style={{ fontFamily: 'var(--font-mono)' }}>{item.area_km2 ? `${item.area_km2} km²` : '—'}</td>
                      <td>
                        {item.slick_quartile ? (
                          <span className={`bento-badge ${String(item.slick_quartile).toUpperCase().startsWith('Q4') ? 'bento-badge--coral' : 'bento-badge--amber'}`}>
                            {String(item.slick_quartile).toUpperCase()}
                          </span>
                        ) : '—'}
                      </td>
                      <td>
                        <span className={`bento-badge ${
                          (item.attribution_status === 'ATTRIBUTION_PERMITTED' || item.attribution_status === 'CONFIRMED_OIL_ATTRIBUTION') ? 'bento-badge--green' :
                          item.attribution_status === 'ABSTAINED_LOOKALIKE' ? 'bento-badge--coral' :
                          'bento-badge--amber'
                        }`}>
                          {item.attribution_status}
                        </span>
                      </td>
                      <td style={{ fontFamily: 'var(--font-mono)' }}>{item.candidate_count}</td>
                      <td style={{ minWidth: 150, overflowWrap: 'anywhere' }}>
                        {item.latest_decision ? (
                          <>
                            <strong>{DECISIONS[item.latest_decision.decision] || item.latest_decision.decision}</strong>
                            <br />{decisionBy(item.latest_decision)}, {new Date(item.latest_decision.at).toLocaleString()}
                          </>
                        ) : item.latest_decision === null ? 'None yet' : '—'}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <div style={{ padding: '16px', textAlign: 'center', color: 'var(--text-muted)', fontSize: '13px' }}>
              {persistenceStatus && !isPersistenceOperational
                ? 'No investigations in this server process\'s in-memory store.'
                : persistenceUnknown
                  ? 'No investigations reported (persistence health unknown).'
                  : 'No historical investigations logged in persistent store. Run an investigation above to initialize the log.'}
            </div>
          )}
        </div>
      </div>

      <p className="caveat-note" style={{ marginTop: 'var(--sp-4)' }}>
        This workstation is an investigative decision-support system. Attribution scores are a transparent
        spatio-temporal correlation index, not a legal finding of fault. The highest-ranked vessel is a candidate for further investigation based on available evidence. Candidate vessels are withheld when scenes fail the oil-confirmation safety gate.
      </p>
    </div>
  )
}
