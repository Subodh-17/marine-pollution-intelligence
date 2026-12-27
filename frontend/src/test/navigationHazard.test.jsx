import React from 'react'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import './mockLeaflet'
import RoutePlannerTab from '../components/tabs/RoutePlannerTab'
import { navigationHazardBasis, HAZARD_CONFIRMED_OIL, HAZARD_DEMO, HAZARD_PRECAUTIONARY } from '../lib/navigationHazard'
import api from '../api'

vi.mock('../api', () => ({
  default: {
    getRoutePorts: vi.fn(),
    getVesselProfiles: vi.fn(),
    getRouteSpills: vi.fn(),
    planRoute: vi.fn(),
  },
}))

const POLY = [[19.0, 71.1], [19.0, 71.3], [19.1, 71.3], [19.1, 71.1]]

function inv(status, oilStatus) {
  return {
    id: 'abcdef1234',
    mode: 'real_satellite',
    satellite: {
      detector_provenance: 'ML_REAL_ZENODO_TRAINED',
      attribution_gating: status ? { status } : undefined,
      scene_classification: oilStatus ? { oil_status: oilStatus } : undefined,
      geometry: { polygon_latlon: POLY, centroid_lat: 19.05, centroid_lon: 71.2, area_km2: 4.2 },
    },
  }
}

describe('navigationHazardBasis (BUG-02 hazard allow-list)', () => {
  it.each([
    ['ATTRIBUTION_PERMITTED', HAZARD_CONFIRMED_OIL],
    ['CONFIRMED_OIL_ATTRIBUTION', HAZARD_CONFIRMED_OIL],
    ['ABSTAINED_INVALID_TIMESTAMP', HAZARD_CONFIRMED_OIL],
    ['ABSTAINED_STALE_AIS', HAZARD_CONFIRMED_OIL],
    ['ABSTAINED_NO_AIS_DATA', HAZARD_CONFIRMED_OIL],
    ['REVIEW_REQUIRED_UNCERTAIN', HAZARD_PRECAUTIONARY],
    ['ABSTAINED_BELOW_MIN_AREA', HAZARD_PRECAUTIONARY],
    ['ABSTAINED_LOOKALIKE', null],
    ['ABSTAINED_NO_OIL', null],
    ['ABSTAINED_EMPTY_MASK', null],
    ['NOT_RUN', null],
    ['SOMETHING_NEW', null],
    [undefined, null],
  ])('status %s -> %s', (status, expected) => {
    expect(navigationHazardBasis(inv(status))).toBe(expected)
  })

  it('a LOOKALIKE/NO_OIL scene class vetoes even a permitted status', () => {
    expect(navigationHazardBasis(inv('ATTRIBUTION_PERMITTED', 'LOOKALIKE'))).toBeNull()
    expect(navigationHazardBasis(inv('ATTRIBUTION_PERMITTED', 'NO_OIL'))).toBeNull()
  })

  it('falls back to satellite.attribution_status when gating is absent', () => {
    const { satellite, ...rest } = inv(undefined)
    expect(navigationHazardBasis({ ...rest, satellite: { ...satellite, attribution_status: 'ATTRIBUTION_PERMITTED' } })).toBe(HAZARD_CONFIRMED_OIL)
  })

  it('only the trained model on an uploaded image confirms oil', () => {
    const classical = inv('ABSTAINED_NO_AIS_DATA', 'LIKELY_OIL')
    classical.satellite.detector_provenance = 'CLASSICAL_DARK_SPOT'
    expect(navigationHazardBasis(classical)).toBe(HAZARD_PRECAUTIONARY)
    for (const status of ['ATTRIBUTION_PERMITTED', 'ABSTAINED_DEMO_SCENE']) {
      expect(navigationHazardBasis({ ...inv(status, 'LIKELY_OIL'), mode: 'demo' })).toBe(HAZARD_DEMO)
    }
  })
})

describe('RoutePlannerTab never draws a non-oil scene as a hazard', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.getRoutePorts.mockResolvedValue([])
    api.getVesselProfiles.mockResolvedValue([])
    api.getRouteSpills.mockResolvedValue([])
    api.planRoute.mockReturnValue(new Promise(() => {}))
  })

  it('omits a lookalike investigation polygon', async () => {
    render(<RoutePlannerTab investigation={inv('ABSTAINED_LOOKALIKE', 'LOOKALIKE')} />)
    await waitFor(() => expect(api.getRouteSpills).toHaveBeenCalled())
    expect(screen.queryByText(/Active SAR Slick/)).toBeNull()
  })

  it('draws a confirmed-oil investigation polygon', async () => {
    render(<RoutePlannerTab investigation={inv('ATTRIBUTION_PERMITTED', 'OIL')} />)
    expect(await screen.findByText('Active SAR Slick (abcdef12)')).toBeInTheDocument()
  })

  it('says the demo slick is not real', async () => {
    render(<RoutePlannerTab investigation={{ ...inv('ATTRIBUTION_PERMITTED', 'LIKELY_OIL'), mode: 'demo' }} />)
    expect(await screen.findByText('Demo slick, not real (abcdef12)')).toBeInTheDocument()
  })

  it('draws every patch of the slick, and none twice once the server has answered', async () => {
    const slick = inv('ATTRIBUTION_PERMITTED', 'OIL')
    const small = POLY.map(([lat, lon]) => [lat - 1, lon])
    slick.satellite.geometry.polygons_latlon = [POLY, small]
    const { unmount } = render(<RoutePlannerTab investigation={slick} />)
    for (const n of [1, 2]) expect(await screen.findByText(`Active SAR Slick (abcdef12), patch ${n} of 2`)).toBeInTheDocument()
    unmount()
    api.getRouteSpills.mockResolvedValue([POLY, small].map((polygon_latlon, i) => ({ id: `inv_abcdef1234${i ? '_patch2' : ''}`, name: `Server patch ${i + 1}`, polygon_latlon })))
    render(<RoutePlannerTab investigation={slick} />)
    expect(await screen.findByText('Server patch 2')).toBeInTheDocument()
    expect(screen.queryByText(/Active SAR Slick/)).toBeNull()
  })

  it('labels a precautionary (uncertain) polygon as unconfirmed', async () => {
    render(<RoutePlannerTab investigation={inv('REVIEW_REQUIRED_UNCERTAIN', 'OIL')} />)
    expect(await screen.findByText(/precautionary, oil not confirmed/)).toBeInTheDocument()
  })
})
