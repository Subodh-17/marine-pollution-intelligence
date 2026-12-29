import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, waitFor, cleanup, fireEvent } from '@testing-library/react'
import React from 'react'
import fixture from './fixtures/investigation.json'
import SatelliteTab from '../components/tabs/SatelliteTab'
import { clearAuthSession, getAuthToken, setAuthSession, subscribeAuthRequired } from '../lib/auth'

vi.mock('react-leaflet', () => {
  const Stub = ({ children }) => React.createElement('div', { 'data-testid': 'leaflet-stub' }, children)
  const ImageOverlay = ({ url, bounds, opacity }) =>
    React.createElement('div', {
      'data-testid': 'leaflet-image-overlay',
      'data-url': url,
      'data-bounds': JSON.stringify(bounds),
      'data-opacity': opacity,
    })
  return {
    MapContainer: Stub,
    TileLayer: Stub,
    ImageOverlay,
    Polygon: Stub,
    Polyline: Stub,
    Circle: Stub,
    CircleMarker: Stub,
    Marker: Stub,
    Popup: Stub,
    useMap: () => ({ fitBounds: vi.fn() }),
  }
})
vi.mock('leaflet', () => ({ default: { divIcon: vi.fn(() => ({})) } }))

import InteractiveMap from '../components/InteractiveMap'

const urlInvestigation = {
  ...fixture,
  id: 'cp012-auth-inv',
  satellite: {
    ...fixture.satellite,
    original_image: '/api/spill/cp012-auth-inv/imagery/original',
    processed_image: '/api/spill/cp012-auth-inv/imagery/processed',
    detection_overlay: '/api/spill/cp012-auth-inv/imagery/overlay',
  },
}

describe('CP-01.2 Phase C — Authenticated SAR Imagery Delivery', () => {
  let blobSeq = 0
  let origCreateObjectURL
  let origRevokeObjectURL

  beforeEach(() => {
    blobSeq = 0
    clearAuthSession()
    origCreateObjectURL = URL.createObjectURL
    origRevokeObjectURL = URL.revokeObjectURL
    URL.createObjectURL = vi.fn(() => `blob:sar-${++blobSeq}`)
    URL.revokeObjectURL = vi.fn()
  })

  afterEach(() => {
    cleanup()
    clearAuthSession()
    URL.createObjectURL = origCreateObjectURL
    URL.revokeObjectURL = origRevokeObjectURL
    vi.restoreAllMocks()
  })

  it('fetches decoupled imagery with Authorization Bearer header (never in URL/query) and renders blob URLs in SatelliteTab', async () => {
    setAuthSession('secret_bearer_token_abc', 'alice')
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(() =>
      Promise.resolve({
        ok: true,
        status: 200,
        blob: () => Promise.resolve(new Blob(['png'], { type: 'image/png' })),
      }),
    )

    const { unmount } = render(<SatelliteTab investigation={urlInvestigation} />)

    await waitFor(() => {
      expect(screen.getByAltText('Original SAR scene').getAttribute('src')).toMatch(/^blob:sar-/)
      expect(screen.getByAltText('Despeckled, normalized SAR scene').getAttribute('src')).toMatch(/^blob:sar-/)
      expect(screen.getByAltText('Detected slick overlay').getAttribute('src')).toMatch(/^blob:sar-/)
    })

    expect(fetchMock).toHaveBeenCalledTimes(3)
    for (const [calledUrl, init] of fetchMock.mock.calls) {
      expect(calledUrl).toMatch(/^\/api\/spill\/cp012-auth-inv\/imagery\/(original|processed|overlay)$/)
      expect(calledUrl).not.toContain('token')
      expect(calledUrl).not.toContain('secret_bearer_token_abc')
      expect(init.headers.Authorization).toBe('Bearer secret_bearer_token_abc')
    }

    // Adjustable opacity overlay mode also renders authenticated blob URLs
    fireEvent.click(screen.getByText('Overlay with adjustable opacity'))
    expect(screen.getByAltText('Base SAR scene').getAttribute('src')).toMatch(/^blob:sar-/)
    expect(screen.getByAltText('Overlay mask').getAttribute('src')).toMatch(/^blob:sar-/)

    unmount()
    expect(URL.revokeObjectURL).toHaveBeenCalled()
  })

  it('renders authenticated blob URL inside InteractiveMap ImageOverlay cleanly', async () => {
    setAuthSession('map_bearer_token_xyz', 'alice')
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      status: 200,
      blob: () => Promise.resolve(new Blob(['png'], { type: 'image/png' })),
    })

    render(
      <InteractiveMap
        investigation={urlInvestigation}
        defaultLayers={{ satellite: true }}
      />,
    )

    await waitFor(() => {
      const overlay = screen.getByTestId('leaflet-image-overlay')
      expect(overlay.getAttribute('data-url')).toMatch(/^blob:sar-/)
    })

    const [calledUrl, init] = fetchMock.mock.calls[0]
    expect(calledUrl).toBe('/api/spill/cp012-auth-inv/imagery/original')
    expect(init.headers.Authorization).toBe('Bearer map_bearer_token_xyz')
  })

  it('handles expired session (401) by clearing token, notifying auth flow, and showing auth fallback', async () => {
    setAuthSession('expired_token', 'alice')
    const onAuthExpired = vi.fn()
    const unsub = subscribeAuthRequired(onAuthExpired)

    vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: false,
      status: 401,
    })

    render(<SatelliteTab investigation={urlInvestigation} />)

    await waitFor(() => {
      expect(screen.getByTestId('sar-image-fallback-original').textContent).toContain('requires authentication')
    })
    expect(onAuthExpired).toHaveBeenCalled()
    expect(getAuthToken()).toBeNull()
    unsub()
  })

  it('handles unauthorized/evicted investigation imagery (404) cleanly without triggering auth expiry', async () => {
    setAuthSession('valid_token', 'bob')
    const onAuthExpired = vi.fn()
    const unsub = subscribeAuthRequired(onAuthExpired)

    vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: false,
      status: 404,
    })

    render(<SatelliteTab investigation={urlInvestigation} />)

    await waitFor(() => {
      expect(screen.getByTestId('sar-image-fallback-original').textContent).toContain('unavailable')
    })
    expect(onAuthExpired).not.toHaveBeenCalled()
    expect(getAuthToken()).toBe('valid_token')
    unsub()
  })
})
