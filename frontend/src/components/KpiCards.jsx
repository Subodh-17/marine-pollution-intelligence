import { DETECTOR_PROVENANCE, getConfidencePresentation } from '../lib/detectorProvenance'
import { isTimeUnknown } from '../lib/imageTime'
import { isLocationUnknown } from '../lib/location'

function Card({ label, value, unit, sub, accent }) {
  return (
    <div className="kpi-card" style={{ '--kpi-accent': accent }}>
      <div className="kpi-card__label">{label}</div>
      <div className={`kpi-card__value${String(value).length > 8 ? ' kpi-card__value--text' : ''}`}>{value}{unit && <small>{unit}</small>}</div>
      {sub && <div className="kpi-card__sub">{sub}</div>}
    </div>
  )
}

export default function KpiCards({ investigation }) {
  const geo = investigation.satellite.geometry
  const age = investigation.satellite.age_estimate
  const origin = investigation.drift.probable_origin
  const top = investigation.candidates.find((c) => c.final_score > 0) // sorted by score
  const provenanceInfo = getConfidencePresentation(investigation.satellite)
  const areaNote = investigation.satellite.detector_provenance === DETECTOR_PROVENANCE.ML_REAL ? ' · usually an underestimate' : ''
  const locationUnknown = isLocationUnknown(investigation)
  const unknown = locationUnknown ? 'Location unknown' : isTimeUnknown(investigation) ? 'Image time unknown' : null

  const ageLabel = age && age.confidence !== 'unavailable'
    ? `~${age.hours}` : 'N/A'
  const ageUnit = age && age.confidence !== 'unavailable' ? 'h' : ''
  const ageSub = age
    ? (age.confidence === 'unavailable' ? 'Unavailable / low confidence' : `Confidence: ${age.confidence}`)
    : unknown || (geo ? 'Weather data unavailable' : 'No slick detected')

  const isDriftUnavailable = investigation.drift?.drift_status === 'UNAVAILABLE' || investigation.drift?.environment_source === 'UNAVAILABLE'
  const originSub = origin
    ? `Latitude, longitude. ${investigation.drift.origin_confidence} confidence`
    : unknown || (isDriftUnavailable ? 'Drift unavailable (no weather data)' : (geo ? 'Drift unavailable' : 'No slick detected'))

  return (
    <div className="kpi-grid">
      <Card
        label={provenanceInfo.kpiLabel}
        value={`${(investigation.satellite.confidence * 100).toFixed(1)}`}
        unit="%"
        sub={provenanceInfo.kpiSub}
        accent={provenanceInfo.kpiAccent}
      />
      <Card
        label="Spill area"
        value={geo && !locationUnknown ? geo.area_km2 : '—'}
        unit={locationUnknown ? '' : 'km²'}
        sub={locationUnknown ? 'Location unknown' : geo ? `${geo.length_km} × ${geo.width_km} km${areaNote}` : ''}
        accent="var(--signal-cyan)"
      />
      <Card
        label="Estimated age"
        value={ageLabel}
        unit={ageUnit}
        sub={ageSub}
        accent="var(--signal-amber)"
      />
      <Card
        label="Oldest traced point"
        value={origin ? `${origin.lat.toFixed(3)}°, ${origin.lon.toFixed(3)}°` : 'N/A'}
        sub={originSub}
        accent="var(--signal-violet)"
      />
      <Card
        label="Candidate ships"
        value={investigation.candidates.length}
        sub={`from ${investigation.ais_summary.total_raw_records} AIS position reports`}
        accent="var(--signal-cyan)"
      />
      <Card
        label="Top candidate"
        value={top ? (top.vessel_name || top.mmsi) : '—'}
        sub={top ? `Attribution score ${top.final_score}/100` : investigation.candidates.length ? 'No ship came close enough to score' : 'No candidates'}
        accent="var(--signal-coral)"
      />
    </div>
  )
}
