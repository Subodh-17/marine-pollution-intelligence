import { useState } from 'react'
import InteractiveMap from '../InteractiveMap'
import api from '../../api'
import './AisTab.css'

const RANK_COLORS = ['var(--signal-coral)', 'var(--signal-amber)', 'var(--signal-cyan)', 'var(--layer-neutral)']

export default function AisTab({ investigation, selectedMmsi, onSelectVessel, onUpdateInvestigation, onPersistenceError }) {
  const [radius, setRadius] = useState(investigation.ais_summary.search_radius_km)
  const [window, setWindowH] = useState(investigation.ais_summary.time_window_hours)
  const [live, setLive] = useState(null) // { vessel_count, candidates, search_radius_km, time_window_hours }
  const [loading, setLoading] = useState(false)
  const [filterError, setFilterError] = useState(null)

  const data = live || {
    candidates: investigation.candidates,
    vessel_count: investigation.ais_summary.unique_vessels_in_window,
    excluded_vessels: investigation.ais_summary.excluded_vessels,
  }
  const ais = investigation.ais_summary
  // The server deletes the ship file of an uploaded image after the check, so it cannot compare again.
  const fixedFilters = investigation.mode === 'real_satellite'
  const excludedVessels = data.excluded_vessels || []

  async function applyFilters() {
    setLoading(true)
    setFilterError(null)
    try {
      const result = await api.reanalyzeAis(investigation.id, { searchRadiusKm: radius, timeWindowHours: window })
      setLive(result)
      if (onUpdateInvestigation) {
        onUpdateInvestigation(prev => prev && prev.id === investigation.id ? {
          ...prev,
          candidates: result.candidates ?? prev.candidates,
          persisted: result.persisted ?? prev.persisted,
          persistence_mode: result.persistence_mode ?? prev.persistence_mode,
          persistence_status: result.persistence_status ?? prev.persistence_status,
          persistence_warning: result.persistence_warning ?? null,
          cache_reconciliation_incomplete: result.cache_reconciliation_incomplete ?? false,
          ais_summary: {
            ...prev.ais_summary,
            search_radius_km: result.search_radius_km ?? radius,
            time_window_hours: result.time_window_hours ?? window,
            within_spatial_filter: result.within_spatial_filter ?? prev.ais_summary.within_spatial_filter,
            unique_vessels_in_window: result.vessel_count ?? prev.ais_summary.unique_vessels_in_window,
            excluded_vessels: result.excluded_vessels ?? prev.ais_summary.excluded_vessels,
          },
        } : prev)
      }
    } catch (e) {
      console.error(e)
      const detail = e?.response?.data?.detail || 'Could not re-analyze AIS traffic with the selected filters.'
      setFilterError(detail)
      onPersistenceError?.(detail)
    } finally {
      setLoading(false)
    }
  }

  // build a shim investigation object for the map so it reflects live filter results
  const mapInvestigation = {
    ...investigation,
    candidates: data.candidates,
    ais_summary: { ...investigation.ais_summary, search_radius_km: radius },
  }

  return (
    <div>
      <div className="section-head">
        <div>
          <span className="eyebrow">Stage 9–11 · AIS reconstruction</span>
          <h1 className="page-title">AIS traffic & candidate filtering</h1>
        </div>
        <p>Source: {ais.ais_source}</p>
      </div>

      <div className="panel" style={{ marginBottom: 'var(--sp-5)' }}>
        {fixedFilters ? (
          <p className="caveat-note" style={{ marginTop: 0 }}>
            Search radius {radius} km, from {window} h before the oldest traced point up to the image. These cannot be changed for an uploaded image,
            because a ship file is deleted after the check.
          </p>
        ) : <div className="filter-row">
          <div className="filter-field">
            <label htmlFor="ais-radius-slider">Search radius <b>{radius} km</b></label>
            <input id="ais-radius-slider" type="range" min="10" max="150" step="5" value={radius} onChange={e => setRadius(+e.target.value)} />
          </div>
          <div className="filter-field">
            <label htmlFor="ais-window-slider">Hours before the oldest traced point <b>{window} h</b></label>
            <input id="ais-window-slider" type="range" min="2" max="30" step="1" value={window} onChange={e => setWindowH(+e.target.value)} />
          </div>
          <button className="btn-secondary" onClick={applyFilters} disabled={loading}>
            {loading ? 'Re-analyzing…' : 'Apply filters'}
          </button>
        </div>}
        {filterError && (
          <p className="caveat-note" style={{ borderLeftColor: 'var(--signal-coral)', marginTop: 'var(--sp-3)', marginBottom: 0 }}>
            {filterError}
          </p>
        )}
        {!filterError && ((live?.persisted === false && live?.persistence_mode === 'memory_only') || live?.persistence_warning || investigation?.persistence_warning) && (
          <p className="caveat-note" data-testid="ais-memory-only-warning" style={{ borderLeftColor: 'var(--signal-amber)', marginTop: 'var(--sp-3)', marginBottom: 0 }}>
            {live?.persistence_warning || investigation?.persistence_warning || 'Persistence is disabled (DATABASE_ENABLED=false); updated AIS filters are stored in memory only.'}
          </p>
        )}

        <div className="ais-funnel">
          <div className="ais-funnel__step"><div className="n">{live ? live.total_raw_records : ais.total_raw_records}</div><div className="l">Raw pings</div></div>
          <div className="ais-funnel__arrow">→</div>
          <div className="ais-funnel__step"><div className="n">{live ? live.cleaned_records : ais.cleaned_records}</div><div className="l">Cleaned</div></div>
          <div className="ais-funnel__arrow">→</div>
          <div className="ais-funnel__step"><div className="n">{live ? live.within_spatial_filter : ais.within_spatial_filter}</div><div className="l">Near the slick</div></div>
          <div className="ais-funnel__arrow">→</div>
          <div className="ais-funnel__step"><div className="n">{data.vessel_count}</div><div className="l">Candidate vessels</div></div>
        </div>
      </div>

      <div className="two-col">
        <InteractiveMap
          investigation={mapInvestigation}
          height={440}
          defaultLayers={{ hindcast: false, forecast: false, satellite: false }}
          legendHeadingTag="h2"
          selectedMmsi={selectedMmsi}
          onSelectVessel={onSelectVessel}
        />
        <div className="panel">
          <h2 style={{ marginTop: 0, fontFamily: 'var(--font-display)', fontSize: 15 }}>Candidate vessels</h2>
          {data.candidates.map((c, i) => (
            <div
              className="vessel-mini-row"
              key={c.mmsi}
              onClick={() => onSelectVessel(c.mmsi)}
              onKeyDown={e => {
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault()
                  onSelectVessel(c.mmsi)
                }
              }}
              tabIndex={0}
              role="button"
              aria-label={`View evidence breakdown for ${c.vessel_name || `vessel ${c.mmsi}`}, score ${c.final_score}`}
            >
              <span>
                <span className="rank-dot" style={{ background: RANK_COLORS[Math.min(i, 3)] }} />
                {c.vessel_name || c.mmsi}
              </span>
              <span className="score">{c.final_score}</span>
            </div>
          ))}
          {data.candidates.length === 0 && <p style={{ color: 'var(--text-muted)', fontSize: 13 }}>{ais.ais_source === 'NOT_RUN' ? 'No AIS traffic was evaluated for this scene.' : 'No vessels within the current filters.'}</p>}
        </div>
      </div>

      <div className="panel" style={{ marginTop: 'var(--sp-5)' }}>
        <h2 style={{ marginTop: 0, fontFamily: 'var(--font-display)', fontSize: 15 }}>
          Nearby vessels ruled out
        </h2>
        <p className="caveat-note" style={{ marginTop: 0 }}>
          Not every vessel in the raw AIS traffic becomes a candidate. These are the closest
          vessels the spatial/temporal filters actually excluded, and why — not just an aggregate
          count.
        </p>
        {excludedVessels.length > 0 ? (
          <ul className="excluded-vessel-list">
            {excludedVessels.map(v => (
              <li key={v.mmsi} className="excluded-vessel-row">
                <span className="excluded-vessel-row__name">{v.vessel_name || v.mmsi}</span>
                <span className="excluded-vessel-row__reason">
                  {v.vessel_name ? `MMSI ${v.mmsi} ` : ''}{v.reason}
                </span>
              </li>
            ))}
          </ul>
        ) : (
          <p style={{ color: 'var(--text-muted)', fontSize: 13 }}>
            {ais.ais_source === 'NOT_RUN'
              ? 'No AIS traffic was evaluated for this scene.'
              : fixedFilters
              ? 'Ships in your file that were outside the search radius or the time window are not listed.'
              : 'No nearby vessels were excluded — every vessel that appeared in the raw AIS traffic near this spill either became a candidate or was never near the origin at all.'}
          </p>
        )}
      </div>
    </div>
  )
}
