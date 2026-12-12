import { useMemo, useState } from 'react'
import './RankingTab.css'

const RANK_COLORS = ['var(--signal-coral)', 'var(--signal-amber)', 'var(--signal-cyan)', 'var(--layer-neutral)', 'var(--layer-neutral)']
const PAGE_SIZE = 20

function behaviourLevel(flags) {
  if (flags.some(f => f.severity === 'high')) return 'high'
  if (flags.some(f => f.severity === 'notable')) return 'notable'
  return 'none'
}

export default function RankingTab({ investigation, onSelectVessel }) {
  const [searchQuery, setSearchQuery] = useState('')
  const [sortBy, setSortBy] = useState('score_desc')
  const [showCompare, setShowCompare] = useState(false)
  const [visibleCount, setVisibleCount] = useState(PAGE_SIZE)

  const candidates = useMemo(() => investigation.candidates || [], [investigation.candidates])
  const aisSummary = investigation.ais_summary || {}
  const sat = investigation.satellite || {}
  const gating = sat.attribution_gating || {
    gated: aisSummary.attribution_gated || false,
    status: aisSummary.attribution_status || 'CONFIRMED_OIL_ATTRIBUTION',
    reason: aisSummary.attribution_decision_reason || '',
  }

  const filteredCandidates = useMemo(() => {
    const q = searchQuery.trim().toLowerCase()
    const base = candidates.map((c, idx) => ({ ...c, originalRank: idx + 1 }))
    const filtered = q
      ? base.filter((c) =>
        (c.vessel_name || '').toLowerCase().includes(q)
        || String(c.mmsi || '').toLowerCase().includes(q))
      : base
    return [...filtered].sort((a, b) => {
      if (sortBy === 'distance_asc') return (a.min_distance_km ?? 9999) - (b.min_distance_km ?? 9999)
      if (sortBy === 'time_asc') return Math.abs(a.time_delta_hours ?? 999) - Math.abs(b.time_delta_hours ?? 999)
      return (b.final_score ?? 0) - (a.final_score ?? 0)
    })
  }, [candidates, searchQuery, sortBy])

  const displayedCandidates = filteredCandidates.slice(0, visibleCount)
  const origin = investigation.drift?.probable_origin

  return (
    <div className="ranking-tab-workspace">
      <div className="section-head">
        <div>
          <span className="eyebrow">Stage 13–15 · Explainable Spatio-Temporal Attribution</span>
          <h1 className="page-title">Candidate Vessel Ranking & Safety Attribution</h1>
        </div>
        <div style={{ display: 'flex', gap: '8px', alignItems: 'center' }}>
          <span className={`bento-badge ${gating.gated ? 'bento-badge--coral' : 'bento-badge--green'}`}>
            POLICY: {gating.status || (candidates.length > 0 ? 'CONFIRMED' : 'NO_CANDIDATES')}
          </span>
          <span className="bento-badge bento-badge--cyan">
            RADIUS: {aisSummary.search_radius_km ?? 50} KM
          </span>
        </div>
      </div>

      {/* Fail-closed safety banner (Audit §3) */}
      {gating.gated && (
        <div className="safety-alert-banner safety-alert-banner--coral" style={{ marginBottom: 'var(--sp-4)' }}>
          <div style={{ flexShrink: 0, marginTop: '2px' }}>
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="var(--signal-coral)" strokeWidth="2">
              <polygon points="7.86 2 16.14 2 22 7.86 22 16.14 16.14 22 7.86 22 2 16.14 2 7.86 7.86 2"/>
              <line x1="12" y1="8" x2="12" y2="12"/>
              <line x1="12" y1="16" x2="12.01" y2="16"/>
            </svg>
          </div>
          <div>
            <strong style={{ color: 'var(--signal-coral)', fontSize: '14px', display: 'block', marginBottom: '4px' }}>
              ATTRIBUTION ABSTAINED: {gating.status}
            </strong>
            <p style={{ fontSize: '12.5px', color: 'var(--text-secondary)', margin: '0 0 6px 0', lineHeight: 1.5 }}>
              {gating.reason || 'Vessel attribution has failed closed to prevent unverified accusations.'}
            </p>
            <div style={{ fontSize: '11.5px', color: 'var(--text-muted)', fontFamily: 'var(--font-mono)' }}>
              Audit §3 Finding: The naive attribution policy flagged nearby vessels in 34% of lookalike/non-oil scenes. To protect innocent maritime operators, ranking requires explicit oil classification confirmation and minimum slick area (≥ 250 px).
            </div>
          </div>
        </div>
      )}

      {/* Candidates table or abstention display */}
      <div className="panel">
        {candidates.length > 0 ? (
          <>
            <div className="ranking-toolbar">
              <div className="ranking-filter-group">
                <div className="ranking-field">
                  <label htmlFor="ranking-search-input">Search vessel or MMSI</label>
                  <input
                    id="ranking-search-input"
                    type="search"
                    placeholder="Filter by vessel name or MMSI..."
                    value={searchQuery}
                    onChange={(e) => {
                      setSearchQuery(e.target.value)
                      setVisibleCount(PAGE_SIZE)
                    }}
                  />
                </div>
                <div className="ranking-field">
                  <label htmlFor="ranking-sort-select">Sort order</label>
                  <select
                    id="ranking-sort-select"
                    value={sortBy}
                    onChange={(e) => setSortBy(e.target.value)}
                  >
                    <option value="score_desc">Highest Index</option>
                    <option value="distance_asc">Closest to Origin (km)</option>
                    <option value="time_asc">Closest Time Delta (h)</option>
                  </select>
                </div>
              </div>
              <div style={{ display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap' }}>
                {origin && (
                  <span className="caveat-inline">
                    Origin anchor: {Number(origin.lat).toFixed(3)}°, {Number(origin.lon).toFixed(3)}° · Radius {aisSummary.search_radius_km ?? 50} km
                  </span>
                )}
                {filteredCandidates.length >= 2 && (
                  <button
                    type="button"
                    className="btn-secondary"
                    style={{ fontSize: 11.5, padding: '6px 10px' }}
                    onClick={() => setShowCompare(s => !s)}
                  >
                    {showCompare ? 'Hide top-2 compare' : 'Compare top 2'}
                  </button>
                )}
              </div>
            </div>

            {showCompare && filteredCandidates.length >= 2 && (
              <div className="ranking-compare-grid" data-testid="ranking-compare-panel">
                {filteredCandidates.slice(0, 2).map((c) => (
                  <div key={c.mmsi} className="ranking-compare-card">
                    <strong>#{c.originalRank} {c.vessel_name || c.mmsi}</strong>
                    <div style={{ color: 'var(--text-muted)', marginTop: 4 }}>
                      MMSI {c.mmsi} · Score {c.final_score}/100 · {c.min_distance_km} km · Δ {c.time_delta_hours} h
                    </div>
                    <div style={{ marginTop: 4, color: 'var(--text-secondary)' }}>
                      {(c.evidence_summary || [])[0] || `Confidence: ${c.confidence_level || 'evaluated'}`}
                    </div>
                  </div>
                ))}
              </div>
            )}

            <div className="table-scroll-wrap">
              <table className="rank-table">
                <thead>
                  <tr>
                    <th>Rank</th>
                    <th>Candidate Vessel</th>
                    <th>MMSI</th>
                    <th>Distance to Origin</th>
                    <th>Time Δ</th>
                    <th>Behaviour Anomaly</th>
                    <th>Attribution Index</th>
                  </tr>
                </thead>
                <tbody>
                  {displayedCandidates.map((c, i) => {
                    const level = behaviourLevel(c.behavior_flags || [])
                    const selectThisVessel = () => onSelectVessel(c.mmsi)
                    const badgeColor = RANK_COLORS[Math.min(c.originalRank - 1, 4)]
                    return (
                      <tr
                        key={c.mmsi}
                        className={c.originalRank === 1 ? 'top-candidate' : ''}
                        onClick={selectThisVessel}
                        onKeyDown={e => {
                          if (e.key === 'Enter' || e.key === ' ') {
                            e.preventDefault()
                            selectThisVessel()
                          }
                        }}
                        tabIndex={0}
                        role="button"
                        aria-label={`View evidence breakdown for ${c.vessel_name || `vessel ${c.mmsi}`}, rank ${c.originalRank}, score ${c.final_score}`}
                      >
                        <td>
                          <span className="rank-badge" style={{ background: badgeColor }}>
                            {c.originalRank}
                          </span>
                        </td>
                        <td>
                          {c.vessel_name || '—'}
                          <div style={{ fontSize: 11, color: 'var(--text-muted)' }}>{c.vessel_type || 'Commercial Vessel'}</div>
                        </td>
                        <td className="mmsi-cell">{c.mmsi}</td>
                        <td>{c.min_distance_km} km</td>
                        <td>{c.time_delta_hours} h</td>
                        <td>
                          <span className={`behaviour-tag ${level}`}>{level === 'none' ? 'normal' : level}</span>
                        </td>
                        <td>
                          <div className="score-cell">
                            <div className="score-track">
                              <div
                                className="score-fill"
                                style={{ width: `${c.final_score}%`, background: badgeColor || RANK_COLORS[Math.min(i, 4)] }}
                              />
                            </div>
                            <span className="score-num">{c.final_score}</span>
                          </div>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>

            {filteredCandidates.length === 0 && (
              <p className="caveat-note" style={{ marginTop: 12 }}>
                No candidate vessels matched "{searchQuery}". Clear the filter to inspect all {candidates.length} candidates.
              </p>
            )}

            {filteredCandidates.length > PAGE_SIZE && (
              <div className="ranking-pagination">
                <span>
                  Showing {displayedCandidates.length} of {filteredCandidates.length} candidates
                </span>
                {visibleCount < filteredCandidates.length && (
                  <button
                    type="button"
                    className="btn-secondary"
                    onClick={() => setVisibleCount(v => v + PAGE_SIZE)}
                  >
                    Show more candidates
                  </button>
                )}
              </div>
            )}
          </>
        ) : (
          <div style={{ padding: '32px 16px', textAlign: 'center' }}>
            <svg width="40" height="40" viewBox="0 0 24 24" fill="none" stroke="var(--text-muted)" strokeWidth="1.5" style={{ marginBottom: '12px' }}>
              <circle cx="12" cy="12" r="10"/>
              <line x1="4.93" y1="4.93" x2="19.07" y2="19.07"/>
            </svg>
            <h3 style={{ margin: '0 0 8px 0', fontFamily: 'var(--font-display)', color: 'var(--text-primary)' }}>
              {gating.gated ? 'Attribution Withheld by Safety Gate' : 'No Candidate Vessels Found'}
            </h3>
            <p style={{ margin: '0 auto', maxWidth: '500px', fontSize: '13px', color: 'var(--text-secondary)' }}>
              {gating.gated
                ? 'Candidate vessel scoring is suppressed for this scene because satellite evidence did not meet the positive oil classification threshold.'
                : 'No commercial or fishing vessels with active AIS transmissions were detected within the spatial search radius and hindcast time window.'}
            </p>
          </div>
        )}
      </div>

      {/* AIS Excluded Traffic Summary */}
      {aisSummary.excluded_vessels && aisSummary.excluded_vessels.length > 0 && (
        <div className="panel" style={{ marginTop: 'var(--sp-4)' }}>
          <h2 style={{ marginTop: 0, fontFamily: 'var(--font-display)', fontSize: 14 }}>
            Excluded Nearby Traffic Summary ({aisSummary.excluded_vessels.length} vessels evaluated)
          </h2>
          <p style={{ fontSize: '12px', color: 'var(--text-secondary)', marginBottom: '12px' }}>
            Vessels detected in regional AIS feeds that did not meet spatial or temporal correlation criteria with the estimated spill origin:
          </p>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(280px, 1fr))', gap: '8px' }}>
            {aisSummary.excluded_vessels.slice(0, 6).map((ex, idx) => (
              <div key={idx} style={{ background: 'var(--bg-inset)', padding: '8px 10px', borderRadius: '4px', fontSize: '11.5px', border: '1px solid var(--border-hairline)' }}>
                <div style={{ display: 'flex', justifyContent: 'space-between', fontWeight: '600', color: 'var(--text-primary)' }}>
                  <span>{ex.vessel_name ? `${ex.vessel_name} (MMSI ${ex.mmsi})` : `MMSI ${ex.mmsi}`}</span>
                  <span style={{ color: 'var(--text-muted)' }}>{ex.min_distance_km != null ? `${ex.min_distance_km} km` : (ex.vessel_type || 'Excluded')}</span>
                </div>
                <div style={{ color: 'var(--text-muted)', fontSize: '11px', marginTop: '2px' }}>
                  Reason: {ex.reason || ex.exclusion_reason || 'Outside temporal/spatial filter'}
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      <p className="caveat-note" style={{ marginTop: 'var(--sp-4)' }}>
        Select a row to see the full explainable evidence breakdown for that vessel. Scores are a
        transparent spatio-temporal correlation index — not proof of responsibility. Candidate vessels are withheld when scenes fail the oil-confirmation safety gate.
      </p>
    </div>
  )
}
