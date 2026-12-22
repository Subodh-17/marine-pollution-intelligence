import React from 'react'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import './mockLeaflet'
import RoutePlannerTab from '../components/tabs/RoutePlannerTab'
import { navigationHazardBasis, HAZARD_CONFIRMED_OIL, HAZARD_PRECAUTIONARY } from '../lib/navigationHazard'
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
    satellite: {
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
    expect(navigationHazardBasis({ satellite: { attribution_status: 'ATTRIBUTION_PERMITTED' } })).toBe(HAZARD_CONFIRMED_OIL)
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

  it('labels a precautionary (uncertain) polygon as unconfirmed', async () => {
    render(<RoutePlannerTab investigation={inv('REVIEW_REQUIRED_UNCERTAIN', 'OIL')} />)
    expect(await screen.findByText(/precautionary, oil not confirmed/)).toBeInTheDocument()
  })
})
