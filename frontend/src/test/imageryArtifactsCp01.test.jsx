import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen, fireEvent, cleanup } from '@testing-library/react'
import React from 'react'
import fixture from './fixtures/investigation.json'
import { resolveImageryUrl } from '../lib/mediaUrl'
import SatelliteTab from '../components/tabs/SatelliteTab'

vi.mock('react-leaflet', () => {
  const Stub = ({ children }) => React.createElement('div', { 'data-testid': 'leaflet-stub' }, children)
  const ImageOverlay = ({ url, bounds, opacity, eventHandlers }) =>
    React.createElement('div', {
      'data-testid': 'leaflet-image-overlay',
      'data-url': url,
      'data-bounds': JSON.stringify(bounds),
      'data-opacity': opacity,
      onClick: () => eventHandlers?.error?.(),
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

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('CP-01 SAR Imagery Decoupling & Fallback', () => {
  it('resolveImageryUrl handles legacy data URIs, /api relative paths, cross-origin VITE_API_BASE_URL, and invalid inputs', () => {
    const legacy = 'data:image/png;base64,iVBORw0KGgo='
    expect(resolveImageryUrl(legacy, '/api')).toBe(legacy)
    expect(resolveImageryUrl(legacy, 'https://api.example.com/api')).toBe(legacy)
    expect(resolveImageryUrl('https://cdn.example.com/x.png', '/api')).toBe('https://cdn.example.com/x.png')

    expect(resolveImageryUrl('/api/spill/inv1/imagery/original', '/api')).toBe('/api/spill/inv1/imagery/original')
    expect(resolveImageryUrl('/api/spill/inv1/imagery/original', 'https://api.example.com/api')).toBe(
      'https://api.example.com/api/spill/inv1/imagery/original',
    )
    expect(resolveImageryUrl('/api/spill/inv1/imagery/overlay', 'https://api.example.com/api/')).toBe(
      'https://api.example.com/api/spill/inv1/imagery/overlay',
    )

    expect(resolveImageryUrl(null)).toBeNull()
    expect(resolveImageryUrl('')).toBeNull()
    expect(resolveImageryUrl({ nested: 'object' })).toBeNull()
  })

  it('SatelliteTab renders new /api/spill/{id}/imagery/{kind} URLs identically and falls back gracefully on 404/evicted images', () => {
    const decoupledInv = {
      ...fixture,
      id: 'cp01-url-inv',
      satellite: {
        ...fixture.satellite,
        original_image: '/api/spill/cp01-url-inv/imagery/original',
        processed_image: '/api/spill/cp01-url-inv/imagery/processed',
        detection_overlay: '/api/spill/cp01-url-inv/imagery/overlay',
      },
    }
    render(<SatelliteTab investigation={decoupledInv} />)

    const origImg = screen.getByAltText('Original SAR scene')
    const procImg = screen.getByAltText('Despeckled, normalized SAR scene')
    const ovlImg = screen.getByAltText('Detected slick overlay')
    expect(origImg.getAttribute('src')).toBe('/api/spill/cp01-url-inv/imagery/original')
    expect(procImg.getAttribute('src')).toBe('/api/spill/cp01-url-inv/imagery/processed')
    expect(ovlImg.getAttribute('src')).toBe('/api/spill/cp01-url-inv/imagery/overlay')

    // Simulate evicted/404 artifact load error on original image
    fireEvent.error(origImg)
    expect(screen.getByTestId('sar-image-fallback-original')).toBeInTheDocument()
    expect(screen.getByTestId('sar-image-fallback-original').textContent).toContain('unavailable')

    // Overlay view also falls back cleanly if processed image fails
    fireEvent.click(screen.getByText('Overlay with adjustable opacity'))
    const baseImg = screen.getByAltText('Base SAR scene')
    fireEvent.error(baseImg)
    expect(screen.getByTestId('sar-image-fallback-overlay-compare')).toBeInTheDocument()
  })

  it('SatelliteTab still renders legacy data:image/png URIs and handles missing/malformed image fields without crashing', () => {
    render(<SatelliteTab investigation={fixture} />)
    expect(screen.getByAltText('Original SAR scene').getAttribute('src')).toMatch(/^data:image\/png;base64,/)

    cleanup()
    const malformedInv = {
      ...fixture,
      id: 'cp01-malformed',
      satellite: {
        ...fixture.satellite,
        original_image: { unexpected: true },
        processed_image: null,
        detection_overlay: '',
      },
    }
    render(<SatelliteTab investigation={malformedInv} />)
    expect(screen.getByTestId('sar-image-fallback-original')).toBeInTheDocument()
    expect(screen.getByTestId('sar-image-fallback-processed')).toBeInTheDocument()
    expect(screen.getByTestId('sar-image-fallback-overlay')).toBeInTheDocument()
  })

  it('InteractiveMap renders decoupled ImageOverlay URL when SAR layer enabled and degrades gracefully on raster error', () => {
    const decoupledInv = {
      ...fixture,
      id: 'cp01-map-inv',
      satellite: {
        ...fixture.satellite,
        original_image: '/api/spill/cp01-map-inv/imagery/original',
      },
    }
    render(<InteractiveMap investigation={decoupledInv} defaultLayers={{ satellite: true }} />)
    const overlay = screen.getByTestId('leaflet-image-overlay')
    expect(overlay.getAttribute('data-url')).toBe('/api/spill/cp01-map-inv/imagery/original')

    // Simulate Leaflet ImageOverlay load error (evicted 404 artifact)
    fireEvent.click(overlay)
    expect(screen.getByTestId('map-sar-raster-unavailable')).toBeInTheDocument()
    expect(screen.queryByTestId('leaflet-image-overlay')).toBeNull()
  })
})
