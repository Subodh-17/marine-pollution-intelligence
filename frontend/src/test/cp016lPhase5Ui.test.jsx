import React from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import App from '../App'
import { ThemeProvider } from '../lib/theme.jsx'
import api from '../api'
import KpiCards from '../components/KpiCards'
import SatelliteTab from '../components/tabs/SatelliteTab'
import ReportTab from '../components/tabs/ReportTab'
import { DETECTOR_PROVENANCE } from '../lib/detectorProvenance'

function makeInvestigation(id, overrides = {}) {
  const { satellite: satOverrides, ...restOverrides } = overrides
  return {
    id,
    mode: 'real_satellite',
    created_at: '2026-12-12T00:00:00Z',
    persisted: true,
    satellite: {
      source: 'Uploaded Sentinel-1 Dual-Pol GeoTIFF',
      method: 'ml_real_zenodo_onnx_cpu',
      detector_used: 'ml_onnx_cpu',
      detector_provenance: DETECTOR_PROVENANCE.ML_REAL,
      confidence_kind: 'calibrated_probability',
      confidence: 0.91,
      geolocation_source: 'Embedded GeoTIFF',
      geolocation_is_assumed: false,
      detector_version: 'v2',
      detection_notes: ['ONNX inference completed'],
      geometry: {
        area_km2: 2.1,
        area_px: 800,
        perimeter_km: 8.5,
        length_km: 3.2,
        width_km: 0.7,
        aspect_ratio: 4.5,
        orientation_deg: 42,
        centroid_lat: 19.05,
        centroid_lon: 71.2,
      },
      age_estimate: { hours: 5, hours_low: 3, hours_high: 7, confidence: 'medium', caveat: 'Estimated' },
      scene_classification: {
        label: 'Oil',
        confidence: 0.91,
        oil_status: 'LIKELY_OIL',
        score_type: 'calibrated_probability',
        probabilities: { Oil: 0.91, 'No-Oil': 0.05, Lookalike: 0.04 },
      },
      attribution_gating: { gated: false, status: 'ATTRIBUTION_PERMITTED', reason: 'Verified Oil' },
      ...(satOverrides || {}),
    },
    drift: {
      probable_origin: { lat: 19.01, lon: 71.15 },
      origin_confidence: 'medium',
      drift_status: 'OK',
      hindcast_points: [],
      forecast_points: [],
      timeline_nodes: [],
    },
    ais_summary: {
      total_raw_records: 50,
      candidate_vessels: 1,
      attribution_status: 'ATTRIBUTION_PERMITTED',
      search_radius_km: 50,
      time_window_hours: 12,
      excluded_vessels: [],
    },
    candidates: [
      {
        mmsi: '419000111',
        vessel_name: 'MV TESTER',
        final_score: 78,
        track: [],
        closest_approach_km: 1.4,
      },
    ],
    environmental: { wind_speed_mps: 6.2, wind_dir_deg: 210, current_speed_mps: 0.4, current_dir_deg: 180 },
    data_sources: { detection_method: 'ml_onnx_cpu', provenance_summary: 'ONNX Runtime CPU' },
    progress_log: [],
    ...restOverrides,
  }
}

describe('CP-01.6L Phase 5 & Phase 6 UI guarantees', () => {
  beforeEach(() => {
    window.sessionStorage.clear()
    vi.restoreAllMocks()
    vi.spyOn(api, 'health').mockResolvedValue({ status: 'ok' })
    vi.spyOn(api, 'getInvestigations').mockResolvedValue([])
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue({
      summary: { total_investigations: 2, attributed_investigations: 1, recent_investigations: [] },
      data_sources: { persistence: { status: 'OPERATIONAL', persistent: true } },
    })
  })

  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  it('uses verdict-aware confidence wording on No-Oil and ONNX provenance in KpiCards & SatelliteTab', () => {
    const noOilInv = makeInvestigation('inv-no-oil', {
      satellite: {
        detector_used: 'ml_onnx_cpu',
        detector_provenance: DETECTOR_PROVENANCE.ML_REAL,
        confidence_kind: 'calibrated_probability',
        confidence: 0.94,
        canonical_verdict: 'No-Oil',
        scene_classification: {
          label: 'No Oil',
          confidence: 0.94,
          oil_status: 'NO_OIL',
          score_type: 'calibrated_probability',
          probabilities: { Oil: 0.03, 'No Oil': 0.94, Lookalike: 0.03 },
        },
        attribution_gating: { gated: true, status: 'ATTRIBUTION_WITHHELD_NO_OIL', reason: 'Clean water' },
      },
      candidates: [],
    })

    render(
      <>
        <KpiCards investigation={noOilInv} />
        <SatelliteTab investigation={noOilInv} />
      </>,
    )

    expect(screen.getByText('Scene verdict: No-Oil')).toBeInTheDocument()
    expect(screen.getByText('No-Oil class probability')).toBeInTheDocument()
    expect(screen.getByText(/Verdict confidence \(No-Oil\)/i)).toBeInTheDocument()
    expect(screen.getAllByText(/not oil spill probability/i).length).toBeGreaterThan(0)
    expect(screen.getByText(/ONNX Runtime CPU inference produced this result/i)).toBeInTheDocument()
  })

  it('shifts markdown h1 headings inside ReportTab so page has only one h1', async () => {
    const inv = makeInvestigation('inv-rep')
    vi.spyOn(api, 'getReportMarkdown').mockResolvedValue('# Report Document Title\n\n## Section Alpha\n\nBody text')

    const { container } = render(<ReportTab investigation={inv} />)
    await waitFor(() => expect(container.querySelector('.report-doc h2')).toBeTruthy())

    const h1s = container.querySelectorAll('h1')
    expect(h1s.length).toBe(1)
    expect(h1s[0]).toHaveTextContent('Marine Pollution Intelligence Investigation Report')
    expect(container.querySelector('.report-doc h2')).toHaveTextContent('Report Document Title')
    expect(container.querySelector('.report-doc h3')).toHaveTextContent('Section Alpha')
  })

  it('scopes persistence warnings & dismissals per investigation and preserves Idempotency-Key across retry and 202 polling', async () => {
    const invA = makeInvestigation('inv-a', { cache_reconciliation_incomplete: true, persisted: true })
    const invB = makeInvestigation('inv-b', { cache_reconciliation_incomplete: false, persisted: true })
    const sentKeys = []

    vi.spyOn(api, 'getInvestigations').mockResolvedValue([
      { id: invA.id, mode: 'real_satellite', created_at: invA.created_at, attribution_status: 'ATTRIBUTION_PERMITTED' },
      { id: invB.id, mode: 'real_satellite', created_at: invB.created_at, attribution_status: 'ATTRIBUTION_PERMITTED' },
    ])
    vi.spyOn(api, 'getInvestigation').mockImplementation(async (id) => {
      if (id === 'inv-a') return { ...invA, cache_reconciliation_incomplete: false }
      return invB
    })

    // First click to Run Analysis hits transient 504; Retry reuses SAME Idempotency-Key -> backend returns 202 committing -> polls op -> loads invB!
    const runSpy = vi.spyOn(api, 'runInvestigation').mockImplementation(async ({ idempotencyKey }) => {
      sentKeys.push(idempotencyKey)
      if (sentKeys.length === 1) {
        const err = new Error('timeout')
        err.response = { status: 504, data: { detail: 'Transient timeout' } }
        throw err
      }
      return {
        operation_id: 'op-committing-1',
        id: 'op-committing-1',
        operation_type: 'spill_detect',
        status: 'committing',
        status_url: '/api/operations/op-committing-1',
      }
    })
    vi.spyOn(api, 'getOperationStatus').mockResolvedValue({
      operation_id: 'op-committing-1',
      id: 'op-committing-1',
      status: 'completed_after_deadline',
      result_investigation_id: 'inv-a',
      progress_stage: 'completed_after_deadline',
    })

    window.sessionStorage.setItem('mpi_active_investigation_id', 'inv-b')
    render(
      <ThemeProvider>
        <App />
      </ThemeProvider>,
    )

    await waitFor(() => expect(screen.getByText(/Saved cleanly/i)).toBeInTheDocument())
    // Dismiss Saved banner on inv-b
    fireEvent.click(screen.getByRole('button', { name: /Dismiss status notice/i }))
    expect(screen.queryByTestId('persistence-banner')).not.toBeInTheDocument()

    // Trigger Run Analysis -> attempt 1 fails 504 -> Retry reuses same Idempotency-Key -> resolves 202 committing -> polls /operations/op-committing-1 -> loads inv-a (clears inv-b's dismissal!)
    fireEvent.click(screen.getAllByRole('button', { name: /RUN ANALYSIS/i })[0])
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Transient timeout'))
    fireEvent.click(screen.getByRole('button', { name: '↻ Retry' }))

    await waitFor(() => expect(screen.getByText(/Investigation #inv-a is committed/i)).toBeInTheDocument())
    expect(runSpy).toHaveBeenCalledTimes(2)
    expect(sentKeys[0]).toBeTruthy()
    expect(sentKeys[1]).toBe(sentKeys[0])
  })
})
