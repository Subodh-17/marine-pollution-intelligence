import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import './mockLeaflet'
import KpiCards from '../components/KpiCards'
import InteractiveMap from '../components/InteractiveMap'
import UploadSatelliteModal from '../components/UploadSatelliteModal'
import DashboardTab from '../components/tabs/DashboardTab'
import RoutePlannerTab from '../components/tabs/RoutePlannerTab'
import SatelliteTab from '../components/tabs/SatelliteTab'
import TimelineTab from '../components/tabs/TimelineTab'
import { LOCATION_UNKNOWN_TEXT } from '../lib/location'
import { navigationHazardBasis } from '../lib/navigationHazard'
import fixture from './fixtures/investigation.json'

vi.mock('../api', () => ({
  default: {
    getRoutePorts: vi.fn(() => Promise.resolve([])),
    getVesselProfiles: vi.fn(() => Promise.resolve([])),
    getRouteSpills: vi.fn(() => Promise.resolve([])),
    planRoute: vi.fn(() => Promise.resolve(null)),
    getCommandCenter: vi.fn(() => Promise.resolve(null)),
  },
}))

// What the backend returns for a slick in a file without a usable map position.
function unlocated() {
  const inv = structuredClone(fixture)
  Object.assign(inv.satellite, { geolocation_is_assumed: true, scene_bounds: null, age_estimate: null })
  Object.assign(inv.satellite.geometry, {
    area_px: 12517, area_km2: null, perimeter_km: null, length_km: null, width_km: null, orientation_deg: null,
    centroid_lat: null, centroid_lon: null, bbox_latlon: [], polygon_latlon: [],
  })
  Object.assign(inv.drift, {
    drift_status: 'LOCATION_UNKNOWN', observed: null, probable_origin: null, backward_track: [], forward_track: [],
    origin_confidence: null, environment_source: null,
  })
  inv.environment = null
  inv.candidates = []
  return inv
}

describe('a slick in a scene with an unknown location', () => {
  it.each([
    ['KpiCards', KpiCards], ['InteractiveMap', InteractiveMap], ['DashboardTab', DashboardTab],
    ['SatelliteTab', SatelliteTab], ['TimelineTab', TimelineTab], ['RoutePlannerTab', RoutePlannerTab],
  ])('%s says the location is unknown instead of showing blanks or another reason', (_, Component) => {
    const { container } = render(<Component investigation={unlocated()} />)
    expect(screen.getAllByText(/location (is )?unknown/i).length).toBeGreaterThan(0)
    expect(container.textContent).not.toMatch(/null|undefined|NaN/)
    expect(container.textContent).not.toMatch(/no slick (was )?detected|metocean (data )?(unavailable|unreachable)|wind data could not/i)
    expect(container.textContent.replaceAll(LOCATION_UNKNOWN_TEXT, '')).not.toMatch(/—\s*km/)
  })

  it.each([['DashboardTab', DashboardTab], ['SatelliteTab', SatelliteTab]])('%s still shows the size in pixels', (_, Component) => {
    const { container } = render(<Component investigation={unlocated()} />)
    expect(container.textContent).toMatch(/12517 pixels/)
  })

  it('is never drawn as a route hazard, including results saved earlier', () => {
    const inv = structuredClone(fixture)
    inv.mode = 'real_satellite'
    inv.satellite.detector_provenance = 'ML_REAL_ZENODO_TRAINED'
    inv.satellite.attribution_status = 'ABSTAINED_NO_AIS_DATA'
    delete inv.satellite.attribution_gating
    inv.satellite.geolocation_is_assumed = false
    expect(navigationHazardBasis(inv)).toBe('CONFIRMED_OIL')
    inv.satellite.geolocation_is_assumed = true
    expect(navigationHazardBasis(inv)).toBeNull()
  })

  it('the upload window does not ask for coordinates that would not be used', () => {
    render(<UploadSatelliteModal onClose={() => {}} onSubmit={() => {}} />)
    expect(screen.queryByLabelText(/center l/i)).toBeNull()
    expect(screen.getByText(/latitude\/longitude/i)).toBeInTheDocument()
  })
})
