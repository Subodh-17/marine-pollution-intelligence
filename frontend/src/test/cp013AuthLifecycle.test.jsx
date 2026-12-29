import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, waitFor, cleanup, fireEvent, act } from '@testing-library/react'
import React from 'react'
import fixture from './fixtures/investigation.json'
import SatelliteTab from '../components/tabs/SatelliteTab'
import ReportTab from '../components/tabs/ReportTab'
import api, { apiClient } from '../api'
import { ThemeProvider } from '../lib/theme'
import { clearAuthSession, getAuthToken, notifyAuthRequired, setAuthSession, subscribeAuthRequired } from '../lib/auth'

vi.mock('react-leaflet', () => {
  const Stub = ({ children }) => React.createElement('div', { 'data-testid': 'leaflet-stub' }, children)
  const ImageOverlay = ({ url, bounds }) =>
    React.createElement('div', {
      'data-testid': 'leaflet-image-overlay',
      'data-url': url,
      'data-bounds': JSON.stringify(bounds),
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
import App from '../App'

const urlInvestigation = {
  ...fixture,
  id: 'cp013-lifecycle-inv',
  satellite: {
    ...fixture.satellite,
    original_image: '/api/spill/cp013-lifecycle-inv/imagery/original',
    processed_image: '/api/spill/cp013-lifecycle-inv/imagery/processed',
    detection_overlay: '/api/spill/cp013-lifecycle-inv/imagery/overlay',
  },
}

describe('CP-01.3 Phase C — Full Authenticated Lifecycle, Recovery, Downloads & Interceptors', () => {
  let blobSeq = 0
  let origCreateObjectURL
  let origRevokeObjectURL

  beforeEach(() => {
    blobSeq = 0
    window.localStorage.clear()
    window.sessionStorage.clear()
    clearAuthSession()
    origCreateObjectURL = URL.createObjectURL
    origRevokeObjectURL = URL.revokeObjectURL
    URL.createObjectURL = vi.fn(() => `blob:cp013-${++blobSeq}`)
    URL.revokeObjectURL = vi.fn()
  })

  afterEach(() => {
    cleanup()
    clearAuthSession()
    window.localStorage.clear()
    window.sessionStorage.clear()
    URL.createObjectURL = origCreateObjectURL
    URL.revokeObjectURL = origRevokeObjectURL
    vi.restoreAllMocks()
  })

  it('IR-07: mixed 401 locks ALL mounted images to authError prompt and auto-recovers on re-login without remount', async () => {
    setAuthSession('tok_initial_1', 'alice')
    let mode = 'ok'
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(() => {
      if (mode === 'expired') {
        return Promise.resolve({ ok: false, status: 401 })
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        blob: () => Promise.resolve(new Blob(['png'], { type: 'image/png' })),
      })
    })

    render(
      <>
        <SatelliteTab investigation={urlInvestigation} />
        <InteractiveMap investigation={urlInvestigation} defaultLayers={{ satellite: true }} />
      </>,
    )

    await waitFor(() => {
      expect(screen.getByAltText('Original SAR scene').getAttribute('src')).toMatch(/^blob:cp013-/)
      expect(screen.getByTestId('leaflet-image-overlay').getAttribute('data-url')).toMatch(/^blob:cp013-/)
    })

    // Trigger global session expiry (simulating another API request returning 401 while gallery is mounted)
    mode = 'expired'
    act(() => {
      notifyAuthRequired('session_expired')
    })

    // ALL mounted images MUST show auth prompt (NEVER bare <img> reversion or "missing or evicted")
    await waitFor(() => {
      expect(screen.getByTestId('sar-image-fallback-original').textContent).toContain('requires authentication')
      expect(screen.getByTestId('sar-image-fallback-processed').textContent).toContain('requires authentication')
      expect(screen.getByTestId('sar-image-fallback-overlay').textContent).toContain('requires authentication')
      expect(screen.getByTestId('map-sar-raster-unavailable').textContent).toContain('requires authentication')
    })

    // Re-authenticate WITHOUT remounting or switching tabs -> all mounted views recover automatically!
    mode = 'ok'
    act(() => {
      setAuthSession('tok_recovered_2', 'alice')
    })

    await waitFor(() => {
      expect(screen.getByAltText('Original SAR scene').getAttribute('src')).toMatch(/^blob:cp013-/)
      expect(screen.getByAltText('Despeckled, normalized SAR scene').getAttribute('src')).toMatch(/^blob:cp013-/)
      expect(screen.getByAltText('Detected slick overlay').getAttribute('src')).toMatch(/^blob:cp013-/)
      expect(screen.getByTestId('leaflet-image-overlay').getAttribute('data-url')).toMatch(/^blob:cp013-/)
    })

    // Assert credentials: 'same-origin' (kills FA12) and no URL tokens
    for (const [u, init] of fetchMock.mock.calls) {
      expect(u).not.toContain('token')
      expect(init.credentials).toBe('same-origin')
    }
  })

  it('IR-10: never sends Bearer token to third-party external URLs', () => {
    setAuthSession('secret_tok_ext', 'alice')
    const fetchMock = vi.spyOn(globalThis, 'fetch')
    const extInv = {
      ...urlInvestigation,
      satellite: {
        ...urlInvestigation.satellite,
        original_image: 'https://cdn.example.com/public-preview.png',
      },
    }
    render(<SatelliteTab investigation={extInv} />)
    const img = screen.getByAltText('Original SAR scene')
    expect(img.getAttribute('src')).toBe('https://cdn.example.com/public-preview.png')
    expect(img.getAttribute('referrerpolicy')).toBe('no-referrer')
    // Only processed & overlay (/api/) trigger authenticated fetch
    expect(fetchMock).toHaveBeenCalledTimes(2)
    for (const [u] of fetchMock.mock.calls) {
      expect(u).not.toContain('cdn.example.com')
    }
  })

  it('IR-08: PDF and CSV report downloads use Bearer-authenticated blob requests (never <a href>)', async () => {
    setAuthSession('report_tok_99', 'alice')
    const pdfSpy = vi.spyOn(api, 'downloadReportPdf').mockResolvedValue(new Blob(['%PDF'], { type: 'application/pdf' }))
    const csvSpy = vi.spyOn(api, 'downloadVesselsCsv').mockResolvedValue(new Blob(['mmsi\n123'], { type: 'text/csv' }))
    vi.spyOn(api, 'getReportMarkdown').mockResolvedValue('# Report')

    render(<ReportTab investigation={urlInvestigation} />)

    const pdfBtn = screen.getByRole('button', { name: 'Download PDF' })
    const csvBtn = screen.getByRole('button', { name: 'Download vessel ranking (CSV)' })
    fireEvent.click(pdfBtn)
    fireEvent.click(csvBtn)

    await waitFor(() => {
      expect(pdfSpy).toHaveBeenCalledWith('cp013-lifecycle-inv')
      expect(csvSpy).toHaveBeenCalledWith('cp013-lifecycle-inv')
    })
    expect(URL.createObjectURL).toHaveBeenCalledTimes(2)
    expect(URL.revokeObjectURL).toHaveBeenCalledTimes(2)
  })

  it('FA6 / FA7 / FA8: real Axios interceptors attach Bearer, handle 401, and never write localStorage', async () => {
    setAuthSession('axios_tok_777', 'alice')
    expect(window.localStorage.length).toBe(0)
    expect(window.sessionStorage.getItem('mpi_auth_token')).toBe('axios_tok_777')

    const seenHeaders = []
    const origAdapter = apiClient.defaults.adapter
    let fail401 = false
    apiClient.defaults.adapter = async (config) => {
      seenHeaders.push(config.headers?.Authorization || config.headers?.authorization || null)
      if (fail401) {
        const err = new Error('Unauthorized')
        err.config = config
        err.response = { status: 401, data: { detail: 'Expired' }, config }
        throw err
      }
      return {
        data: { status: 'ok' },
        status: 200,
        statusText: 'OK',
        headers: {},
        config,
      }
    }

    try {
      await api.me()
      expect(seenHeaders[0]).toBe('Bearer axios_tok_777')

      const expiredFired = vi.fn()
      const unsub = subscribeAuthRequired(expiredFired)
      fail401 = true
      await expect(api.getInvestigation('x1')).rejects.toThrow()
      expect(expiredFired).toHaveBeenCalled()
      expect(getAuthToken()).toBeNull()
      unsub()
    } finally {
      apiClient.defaults.adapter = origAdapter
    }
  })

  it('IR-09: Logout button clears session, investigation state, and protected storage', async () => {
    setAuthSession('logout_tok_555', 'alice')
    window.sessionStorage.setItem('mpi_active_investigation_id', 'cp013-lifecycle-inv')
    vi.spyOn(api, 'getInvestigation').mockResolvedValue(urlInvestigation)
    const logoutSpy = vi.spyOn(api, 'logout')

    render(
      <ThemeProvider>
        <App />
      </ThemeProvider>,
    )

    await waitFor(() => {
      expect(screen.getByTestId('logout-btn')).toBeInTheDocument()
      expect(screen.getByText(/^Investigation #cp013-lifecycle-inv$/)).toBeInTheDocument()
    })

    fireEvent.click(screen.getByTestId('logout-btn'))

    await waitFor(() => {
      expect(logoutSpy).toHaveBeenCalled()
      expect(getAuthToken()).toBeNull()
      expect(window.sessionStorage.getItem('mpi_active_investigation_id')).toBeNull()
      expect(window.localStorage.length).toBe(0)
      expect(screen.getByRole('dialog')).toBeInTheDocument()
    })
  })
})
