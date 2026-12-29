import './TimelineTab.css'
import { isTimeUnknown, TIME_UNKNOWN_TEXT } from '../../lib/imageTime'
import { isLocationUnknown, LOCATION_UNKNOWN_TEXT } from '../../lib/location'

const RANK_COLORS = ['var(--signal-coral)', 'var(--signal-amber)', 'var(--signal-cyan)', 'var(--layer-neutral)', 'var(--layer-neutral)']

export default function TimelineTab({ investigation, onSelectVessel }) {
  const drift = investigation.drift

  if (!drift.probable_origin) {
    const isMetoceanUnavailable = drift.drift_status === 'UNAVAILABLE' || drift.environment_source === 'UNAVAILABLE'
    return (
      <div>
        <div className="section-head">
          <div>
            <h1 className="page-title">Drift reconstruction and ship timing</h1>
          </div>
        </div>
        <div className="panel">
          <p style={{ color: 'var(--text-secondary)', fontSize: 14 }}>
            {isLocationUnknown(investigation) ? LOCATION_UNKNOWN_TEXT : isTimeUnknown(investigation) ? TIME_UNKNOWN_TEXT : isMetoceanUnavailable
              ? 'Drift reconstruction unavailable: real wind and ocean current data could not be retrieved. Simulated drift is never used for a real satellite image.'
              : 'No slick was detected in this scene, so there is no drift trajectory or oldest traced point to build a timeline from.'}
          </p>
        </div>
      </div>
    )
  }

  const nodes = [
    ...drift.backward_track.map(p => ({ ...p, kind: 'past' })),
    { ...drift.probable_origin, kind: 'origin', label: 'Oldest traced point' },
    { ...drift.observed, kind: 'observed', label: 'Satellite image' },
    ...drift.forward_track.map(p => ({ ...p, kind: 'future' })),
  ]

  // dedupe origin (it's also the first backward point) — keep the explicit origin card, drop the duplicate
  const seen = new Set()
  const cleanNodes = nodes.filter(n => {
    const key = `${n.t_offset_hours}`
    if (n.kind === 'past' && n.t_offset_hours === drift.probable_origin.t_offset_hours) return false
    if (seen.has(key) && n.kind !== 'origin' && n.kind !== 'observed') return false
    seen.add(key)
    return true
  })
  // Bug fix: the array was built as
  // [...backward_track, origin, observed, ...forward_track] and the dedupe
  // above only removes the duplicate backward_track entry - it doesn't
  // reorder anything. Since `probable_origin` shares its t_offset_hours
  // with the *earliest* backward_track point (both are the same -24h
  // moment, just labelled differently), it was left sitting in its
  // original array position (right after the remaining, LATER backward
  // points), so the timeline visually read T-18h, T-12h, T-6h, PROBABLE
  // ORIGIN — with "origin" appearing to happen *after* T-6h even though
  // its own timestamp is chronologically earliest. A left-to-right
  // timeline with a timestamp on every node needs to actually be sorted by
  // that timestamp, not by insertion order.
  cleanNodes.sort((a, b) => a.t_offset_hours - b.t_offset_hours)

  const maxDelta = Math.max(1, ...investigation.candidates.map(c => Math.abs(c.time_delta_hours) || 0))

  return (
    <div>
      <div className="section-head">
        <div>
          <h1 className="page-title">Drift reconstruction and ship timing</h1>
        </div>
      </div>

      <div className="panel">
        <h2 style={{ marginTop: 0, fontFamily: 'var(--font-display)', fontSize: 15 }}>Slick drift stages</h2>
        <div className="timeline-track" tabIndex={0} role="group" aria-label="Slick drift stages">
          {cleanNodes.map((n, i) => (
            <div className="timeline-node" key={i}>
              <div className={`timeline-node__dot ${n.kind}`} />
              <div className="timeline-node__label">{n.label || (n.t_offset_hours > 0 ? `T+${n.t_offset_hours}h` : `T${n.t_offset_hours}h`)}</div>
              <div className="timeline-node__time">{n.timestamp.slice(0, 16).replace('T', ' ')}</div>
              {n.uncertainty_km !== undefined && (n.kind !== 'observed' || drift.ensemble) && <div className="timeline-node__unc">{n.kind === 'observed' ? 'slick radius ' : '±'}{n.uncertainty_km} km</div>}
            </div>
          ))}
        </div>
      </div>

      <div className="panel" style={{ marginTop: 'var(--sp-4)' }}>
        <h2 style={{ marginTop: 0, fontFamily: 'var(--font-display)', fontSize: 15 }}>
          How far each ship's closest position is outside the traced drift period
        </h2>
        <p className="card-note" style={{ marginTop: 0 }}>
          0 h means the ship was closest to the slick while its drift could be traced. Select a ship to see its evidence.
        </p>
        <div className="time-rows">
          {investigation.candidates.map((c, i) => (
            <button type="button" key={c.mmsi} className="time-row" onClick={() => onSelectVessel(c.mmsi)}>
              <span>{c.vessel_name || `Vessel ${c.mmsi}`}</span>
              <span className="time-row__track" aria-hidden="true">
                <span style={{ width: `${(Math.abs(c.time_delta_hours) / maxDelta) * 100}%`, background: RANK_COLORS[Math.min(i, 4)] }} />
              </span>
              <span>{c.time_delta_hours} h</span>
            </button>
          ))}
        </div>
      </div>
    </div>
  )
}
