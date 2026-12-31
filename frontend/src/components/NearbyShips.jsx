import { useEffect, useState } from 'react'
import api from '../api'
import { plainStatus } from '../lib/formatters'
import { HAZARD_CONFIRMED_OIL, navigationHazardBasis } from '../lib/navigationHazard'

const hour = (iso) => iso.slice(0, 16).replace('T', ' ')

// Real ships, so only next to confirmed oil in an uploaded image whose place and time are known, never next to a demo
// slick. The server applies the same rule. Sorted by name: any other order would look like a ranking.
export default function NearbyShips({ investigation }) {
  const allowed = navigationHazardBasis(investigation) === HAZARD_CONFIRMED_OIL && Boolean(investigation.satellite.observed_time)
  const [offered, setOffered] = useState(false)
  const [result, setResult] = useState(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(null)

  useEffect(() => {
    if (!allowed) return
    let cancelled = false
    Promise.resolve(api.getConfig?.())
      .then(cfg => { if (!cancelled) setOffered(Boolean(cfg?.nearby_ships_enabled)) })
      .catch(() => { /* the list is an extra: without the setting it is not offered */ })
    return () => { cancelled = true }
  }, [allowed])

  if (!allowed || !offered) return null

  async function load() {
    setLoading(true)
    setError(null)
    try {
      setResult(await api.getNearbyShips(investigation.id))
    } catch (e) {
      setError(e?.response?.data?.detail || 'The ship list could not be loaded. Please try again.')
    } finally {
      setLoading(false)
    }
  }

  return (
    <section className="panel" style={{ marginTop: 'var(--sp-5)' }} aria-labelledby="nearby-ships-title">
      <h2 id="nearby-ships-title" style={{ marginTop: 0, fontFamily: 'var(--font-display)', fontSize: 16 }}>Real ships in the area</h2>
      <p className="caveat-note" style={{ marginTop: 0 }}>
        <strong>Ships in the area, not suspects.</strong> This lists ships that sent an AIS signal inside a 50 km square around the slick in the
        24 hours before the image. It does not say where in the square a ship was, so it cannot show which ship, if any, caused the slick.
        Ships with AIS switched off or not received are missing.
      </p>
      {!result && (
        <button className="btn-secondary" onClick={load} disabled={loading}>
          {loading ? 'Loading ships (can take a minute)…' : 'Show ships in the area'}
        </button>
      )}
      {error && <p className="caveat-note" role="alert" style={{ borderLeftColor: 'var(--signal-coral)', marginBottom: 0 }}>{error}</p>}
      {result && (
        <>
          <p role="status" style={{ fontSize: 14 }}>
            {result.ships.length === 0
              ? 'The provider has no ship signals for this area and time. That does not mean no ship was there.'
              : `${result.ships.length} ${result.ships.length === 1 ? 'ship' : 'ships'}, in order of name.`}
            {' '}{hour(result.window_start)} to {hour(result.window_end)} UTC.
          </p>
          {result.ships.length > 0 && (
            <div className="table-scroll-wrap nearby-ships" tabIndex={0} role="group" aria-label="Real ships in the area">
              <table>
                <thead><tr><th>Ship</th><th>Type</th><th>Flag</th><th>MMSI</th><th>First hour</th><th>Last hour</th><th>Hours seen</th></tr></thead>
                <tbody>
                  {result.ships.map((s, i) => (
                    <tr key={i}>
                      <td>{s.name || 'Name not sent'}</td>
                      <td>{plainStatus(s.type) || 'Unknown'}</td>
                      <td>{s.flag || 'Unknown'}</td>
                      <td>{s.mmsi || 'Unknown'}</td>
                      <td>{hour(s.first_hour)}</td>
                      <td>{hour(s.last_hour)}</td>
                      <td>{s.hours}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <p style={{ color: 'var(--text-muted)', fontSize: 12.5, marginBottom: 0 }}>
            <a href="https://globalfishingwatch.org" target="_blank" rel="noreferrer">Powered by Global Fishing Watch.</a>{' '}
            Vessel presence data, for non-commercial use (CC BY-NC 4.0). Not saved with this case or its report.
          </p>
        </>
      )}
    </section>
  )
}
