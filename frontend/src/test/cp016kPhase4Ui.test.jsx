import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react'
import React from 'react'
import investigationFixture from './fixtures/investigation.json'

const markerPropsLog = []
vi.mock('react-leaflet', () => {
  const Stub = ({ children, ...props }) => {
    const skip = new Set(['eventHandlers', 'pathOptions', 'scrollWheelZoom', 'positions', 'center', 'bounds', 'attribution', 'url', 'radius', 'zoom', 'zoomControl', 'icon'])
    const domProps = Object.fromEntries(Object.entries(props).filter(([k]) => !skip.has(k)))
    return React.createElement('div', { 'data-testid': 'leaflet-stub', ...domProps }, children)
  }
  const Marker = ({ children, ...props }) => {
    markerPropsLog.push(props)
    return React.createElement('div', { 'data-testid': 'leaflet-marker-stub', 'data-alt': props.alt, title: props.title }, children)
  }
  return {
    MapContainer: Stub, TileLayer: Stub, ImageOverlay: Stub, Polygon: Stub,
    Polyline: Stub, Circle: Stub, CircleMarker: Stub, Marker, Popup: Stub,
    useMap: () => ({ fitBounds: vi.fn() }),
    useMapEvents: vi.fn(() => null),
  }
})
vi.mock('leaflet', () => ({ default: { divIcon: vi.fn(() => ({})) } }))

const mocks = vi.hoisted(() => ({
  runInvestigation: vi.fn(),
  getInvestigation: vi.fn(),
  uploadSatelliteImage: vi.fn(),
  runSampleSatellite: vi.fn(),
  getJobStatus: vi.fn(),
  reanalyzeAis: vi.fn(),
  getMlStatus: vi.fn(),
  getMlTrainingHistory: vi.fn(),
  getMlMetrics: vi.fn(),
  getMlDatasetStatus: vi.fn(),
  getCommandCenter: vi.fn(),
  getRoutePorts: vi.fn(),
  getVesselProfiles: vi.fn(),
  getRouteSpills: vi.fn(),
}))

vi.mock('../api', () => ({
  default: {
    runInvestigation: (...a) => mocks.runInvestigation(...a),
    getInvestigation: (...a) => mocks.getInvestigation(...a),
    uploadAis: vi.fn(() => Promise.resolve({ status: 'uploaded' })),
    uploadSatelliteImage: (...a) => mocks.uploadSatelliteImage(...a),
    runSampleSatellite: (...a) => mocks.runSampleSatellite(...a),
    getJobStatus: (...a) => mocks.getJobStatus(...a),
    reanalyzeAis: (...a) => mocks.reanalyzeAis(...a),
    getReportMarkdown: vi.fn(() => Promise.resolve('# Report\n\nBody')),
    downloadReportPdf: vi.fn(),
    downloadVesselsCsv: vi.fn(),
    getSpillPolygonGeojson: vi.fn(),
    getVesselTracksGeojson: vi.fn(),
    getMlStatus: (...a) => mocks.getMlStatus(...a),
    getMlTrainingHistory: (...a) => mocks.getMlTrainingHistory(...a),
    getMlMetrics: (...a) => mocks.getMlMetrics(...a),
    getMlDatasetStatus: (...a) => mocks.getMlDatasetStatus(...a),
    getCommandCenter: (...a) => mocks.getCommandCenter(...a),
    getRoutePorts: (...a) => mocks.getRoutePorts(...a),
    getVesselProfiles: (...a) => mocks.getVesselProfiles(...a),
    getRouteSpills: (...a) => mocks.getRouteSpills(...a),
    planRoute: vi.fn(() => new Promise(() => {})),
    getAuthStatus: vi.fn(() => Promise.resolve({ auth_enabled: false, authenticated: false })),
  },
}))

import App from '../App'
import { ThemeProvider } from '../lib/theme.jsx'
import PersistenceBanner from '../components/PersistenceBanner'
import MlTrainingTab from '../components/tabs/MlTrainingTab'
import DashboardTab from '../components/tabs/DashboardTab'
import SatelliteTab from '../components/tabs/SatelliteTab'
import AisTab from '../components/tabs/AisTab'
import RankingTab from '../components/tabs/RankingTab'
import RoutePlannerTab from '../components/tabs/RoutePlannerTab'

function renderWithTheme(ui) {
  return render(<ThemeProvider>{ui}</ThemeProvider>)
}

describe('CP-01.6K Phase 4 UI, Persistence, ML Strictness & Accessibility', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    markerPropsLog.length = 0
    window.sessionStorage.clear()
    mocks.getCommandCenter.mockResolvedValue({
      incidents: { total_investigations: 0, confirmed_oil: 0, lookalike_count: 0, no_oil_count: 0, review_required: 0 },
      model_readiness: { runtime: 'onnxruntime_cpu', honest_metrics: {} },
      recent_acquisitions: [],
    })
    mocks.getMlStatus.mockResolvedValue({
      torch_available: false,
      classifier_loaded: true,
      segmenter_loaded: true,
      onnx_runtime_available: true,
      load_errors: [],
      provenance: 'ML_REAL_ZENODO_TRAINED',
      genuine_evaluation_metrics_available: true,
      model_info: { model_name: 'SpillUNet', architecture: 'SpillUNet' },
    })
    mocks.getMlTrainingHistory.mockResolvedValue({
      available: false,
      epochs: [],
      reason: 'Unavailable',
    })
    mocks.getMlMetrics.mockResolvedValue({
      metrics_available: true,
      provenance: 'ML_REAL_ZENODO_TRAINED',
      precision: 0.71,
      recall: 0.62,
      f1: 0.65,
      iou: 0.58,
    })
    mocks.getMlDatasetStatus.mockResolvedValue({
      status: 'not_configured',
      parts: {},
      category_counts: {},
      issues: [],
    })
    mocks.getRoutePorts.mockResolvedValue([
      { id: 'mumbai', name: 'Mumbai Port', country: 'India', lat: 18.94, lon: 72.84 },
      { id: 'kandla', name: 'Kandla Port', country: 'India', lat: 23.03, lon: 70.22 },
    ])
    mocks.getVesselProfiles.mockResolvedValue([
      { vessel_type: 'TANKER', name: 'Aframax Tanker', service_speed_knots: 14.5, fuel_tank_capacity_mt: 2800 },
    ])
    mocks.getRouteSpills.mockResolvedValue([])
  })

  it('PersistenceBanner renders all states and triggers Refresh from database', () => {
    const onRetry = vi.fn()
    const { rerender } = render(
      <PersistenceBanner
        persistenceState={{
          kind: 'warning',
          title: 'Saved in database — refresh recommended',
          message: 'Cache sync incomplete',
          investigationId: 'inv_1',
          canRefreshFromDb: true,
        }}
        onRetrySync={onRetry}
      />,
    )
    expect(screen.getByTestId('persistence-banner')).toHaveTextContent('Saved in database')
    fireEvent.click(screen.getByTestId('persistence-refresh-btn'))
    expect(onRetry).toHaveBeenCalledWith('inv_1')

    rerender(
      <PersistenceBanner
        persistenceState={{
          kind: 'warning',
          title: 'Session-only result (not persisted)',
          message: 'Read-only DB',
        }}
      />,
    )
    expect(screen.getByTestId('persistence-banner')).toHaveTextContent('Session-only result')
  })

  it('App shows cache_reconciliation_incomplete banner and recovers via Refresh from database', async () => {
    mocks.runInvestigation.mockResolvedValue({
      ...investigationFixture,
      persisted: true,
      cache_reconciliation_incomplete: true,
      persistence_warning: 'Saved to SQLite; cache refresh pending.',
    })
    mocks.getInvestigation.mockResolvedValue({
      ...investigationFixture,
      persisted: true,
      cache_reconciliation_incomplete: false,
      persistence_warning: null,
    })

    renderWithTheme(<App />)
    fireEvent.click(screen.getAllByRole('button', { name: /RUN ANALYSIS/i })[0])

    await waitFor(() => expect(screen.getByTestId('persistence-refresh-btn')).toBeInTheDocument(), { timeout: 8000 })
    fireEvent.click(screen.getByTestId('persistence-refresh-btn'))

    await waitFor(() => expect(screen.getByTestId('persistence-banner')).toHaveTextContent('Saved cleanly'))
  })

  it('App surfaces HTTP 429 retry hints and job timed_out status cleanly', async () => {
    mocks.runInvestigation.mockRejectedValue({
      response: {
        status: 429,
        headers: { 'retry-after': '5' },
        data: { detail: 'Too many concurrent requests' },
      },
    })
    renderWithTheme(<App />)
    fireEvent.click(screen.getAllByRole('button', { name: /RUN ANALYSIS/i })[0])
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Retry after 5s'))

    mocks.runSampleSatellite.mockResolvedValue({ id: 'job_to', job_type: 'satellite', status: 'queued' })
    mocks.getJobStatus.mockResolvedValue({ id: 'job_to', status: 'timed_out', error: 'Stage budget exceeded' })
    fireEvent.click(screen.getByText('ANALYZE SATELLITE IMAGE'))
    fireEvent.click(screen.getByRole('button', { name: /Oil Scene \(Synthetic\)/i }))
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Stage budget exceeded'), { timeout: 8000 })
  })

  it('UploadSatelliteModal passes allowFallback: false in strict ML mode and labels synthetic scenes honestly', async () => {
    mocks.runSampleSatellite.mockResolvedValue(investigationFixture)
    renderWithTheme(<App />)
    fireEvent.click(screen.getByText('ANALYZE SATELLITE IMAGE'))

    expect(screen.queryByText(/Oil Benchmark Scene/i)).not.toBeInTheDocument()
    fireEvent.click(screen.getByLabelText(/Real ML/i))
    fireEvent.click(screen.getByRole('button', { name: /Clean Water/i }))

    await waitFor(() => expect(mocks.runSampleSatellite).toHaveBeenCalledTimes(1))
    expect(mocks.runSampleSatellite.mock.calls[0][0]).toMatchObject({
      detector: 'ml',
      sampleName: 'demo_no_oil_scene_01.tif',
      allowFallback: false,
    })
  })

  it('MlTrainingTab and DashboardTab show Unavailable rather than hardcoded metric fallbacks', async () => {
    const { container: mlContainer } = render(<MlTrainingTab />)
    await waitFor(() => expect(mlContainer.textContent).toContain('Unavailable'))
    expect(mlContainer.textContent).not.toContain('79.33%')
    expect(mlContainer.textContent).not.toContain('39.49%')
    expect(mlContainer.textContent).not.toContain('68.86%')
    expect(mlContainer.textContent).not.toContain('0.986')
    expect(mlContainer.textContent).not.toContain('0.0866')

    const { container: dashContainer } = render(<DashboardTab investigation={investigationFixture} />)
    await waitFor(() => expect(dashContainer.textContent).toContain('Unavailable'))
    expect(dashContainer.textContent).not.toContain('0.986')
    expect(dashContainer.textContent).not.toContain('1.7% (5/300)')
    expect(dashContainer.textContent).not.toContain('39.5%')
    expect(dashContainer.textContent).not.toContain('68.9%')
  })

  it('Shell and tabs meet accessibility semantics (skip link, aria-current, labeled controls, Marker alt)', async () => {
    renderWithTheme(<App />)
    expect(screen.getByRole('link', { name: 'Skip to main content' })).toHaveAttribute('href', '#main-content')
    expect(screen.getByRole('button', { name: 'Overview' })).toHaveAttribute('aria-current', 'page')
    cleanup()

    // SatelliteTab overlay slider label
    render(<SatelliteTab investigation={investigationFixture} />)
    fireEvent.click(screen.getByRole('button', { name: /Adjustable Opacity Overlay/i }))
    expect(screen.getByLabelText(/MASK OPACITY/i)).toBeInTheDocument()
    cleanup()

    // AisTab labeled sliders & persistence error propagation
    const onPersistErr = vi.fn()
    mocks.reanalyzeAis.mockRejectedValue({ response: { data: { detail: 'Read-only DB write rejected' } } })
    render(<AisTab investigation={investigationFixture} onSelectVessel={() => {}} onUpdateInvestigation={() => {}} onPersistenceError={onPersistErr} />)
    expect(screen.getByLabelText(/^Search radius \d+ km$/i)).toBeInTheDocument()
    expect(screen.getByLabelText(/Hours before the oldest traced point/i)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /Apply filters/i }))
    await waitFor(() => expect(onPersistErr).toHaveBeenCalledWith('Read-only DB write rejected'))
    cleanup()

    // RoutePlannerTab labeled form inputs and Marker alt/title
    render(<RoutePlannerTab investigation={investigationFixture} />)
    await waitFor(() => expect(screen.getByLabelText('Origin Port / Waypoint')).toBeInTheDocument())
    expect(screen.getByLabelText('Destination Port / Waypoint')).toBeInTheDocument()
    expect(screen.getByLabelText('Vessel Category')).toBeInTheDocument()
    expect(screen.getByLabelText('Speed (Knots)')).toBeInTheDocument()
    expect(screen.getByLabelText('Fuel on Board (MT)')).toBeInTheDocument()
    expect(screen.getByLabelText('Environmental Safety Buffer')).toBeInTheDocument()
    expect(markerPropsLog.some(m => typeof m.alt === 'string' && m.alt.includes('Departure port'))).toBe(true)
  })

  it('RankingTab supports filtering, sorting, compare toggle, and pagination', () => {
    const manyCandidates = Array.from({ length: 24 }, (_, idx) => ({
      mmsi: `419000${String(idx + 1).padStart(3, '0')}`,
      vessel_name: `VESSEL ${idx + 1}`,
      vessel_type: 'Cargo',
      min_distance_km: Number((30 - idx).toFixed(1)),
      time_delta_hours: Number((idx * 0.5).toFixed(1)),
      final_score: 95 - idx,
      behavior_flags: [],
      evidence_summary: [`Evidence row ${idx + 1}`],
    }))
    render(<RankingTab investigation={{ ...investigationFixture, candidates: manyCandidates }} onSelectVessel={() => {}} />)

    expect(screen.getByRole('heading', { level: 1, name: /Candidate Vessel Ranking/i })).toBeInTheDocument()
    expect(screen.getByText('Showing 20 of 24 candidates')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Show more candidates' }))
    expect(screen.getByText('Showing 24 of 24 candidates')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Compare top 2' }))
    expect(screen.getByTestId('ranking-compare-panel')).toHaveTextContent('VESSEL 1')

    fireEvent.change(screen.getByLabelText('Search vessel or MMSI'), { target: { value: 'VESSEL 24' } })
    expect(screen.getByText('VESSEL 24')).toBeInTheDocument()
    expect(screen.queryByText('VESSEL 1')).not.toBeInTheDocument()
  })
})
