import React from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import App from '../App'
import { ThemeProvider } from '../lib/theme.jsx'
import api from '../api'

function makePersistedInvestigation(id) {
  return {
    id,
    mode: 'demo',
    created_at: '2026-12-12T00:00:00Z',
    persisted: true,
    satellite: {
      source: 'Synthetic Demo',
      method: 'classical',
      detector_used: 'classical',
      detector_provenance: 'CLASSICAL_DARK_SPOT',
      confidence_kind: 'heuristic_score',
      confidence: 0.78,
      geolocation_source: 'Synthetic',
      geolocation_is_assumed: true,
      detector_version: 'v1',
      detection_notes: [],
      geometry: {
        area_km2: 1.8,
        area_px: 400,
        perimeter_km: 5.2,
        length_km: 2.1,
        width_km: 0.9,
        aspect_ratio: 2.3,
        orientation_deg: 15,
        centroid_lat: 19.05,
        centroid_lon: 71.2,
      },
      age_estimate: { hours: 4, hours_low: 2, hours_high: 6, confidence: 'medium', caveat: 'Estimated' },
      scene_classification: {
        label: 'Oil',
        confidence: 0.78,
        oil_status: 'LIKELY_OIL',
        score_type: 'heuristic_score',
        probabilities: { Oil: 0.78, 'No-Oil': 0.12, Lookalike: 0.1 },
      },
      attribution_gating: { gated: false, status: 'ATTRIBUTION_PERMITTED', reason: 'Confirmed' },
    },
    drift: {
      probable_origin: { lat: 19.02, lon: 71.18 },
      origin_confidence: 'medium',
      drift_status: 'OK',
      hindcast_points: [],
      forecast_points: [],
      timeline_nodes: [],
    },
    ais_summary: {
      total_raw_records: 40,
      candidate_vessels: 1,
      attribution_status: 'ATTRIBUTION_PERMITTED',
      search_radius_km: 50,
      time_window_hours: 12,
      excluded_vessels: [],
    },
    candidates: [
      { mmsi: '419000999', vessel_name: 'MV RECOVERY', final_score: 81, track: [], closest_approach_km: 0.9 },
    ],
    environmental: { wind_speed_mps: 5.0, wind_dir_deg: 200, current_speed_mps: 0.3, current_dir_deg: 170 },
    data_sources: { detection_method: 'classical' },
    progress_log: [],
  }
}

describe('CP-01.6M Phase 9 frontend operation identity & recovery', () => {
  beforeEach(() => {
    window.sessionStorage.clear()
    vi.restoreAllMocks()
    vi.spyOn(api, 'health').mockResolvedValue({ status: 'ok' })
    vi.spyOn(api, 'getInvestigations').mockResolvedValue([])
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue({
      incidents: { total_investigations: 1, attributed_investigations: 1, recent: [] },
      summary: { total_investigations: 1, attributed_investigations: 1, recent_investigations: [] },
      data_sources: { persistence: { status: 'OPERATIONAL', persistent: true, durable: true } },
    })
  })

  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  it('resumes in-flight operation polling across page refresh without storing operation_id as investigation_id', async () => {
    const recoveredInv = makePersistedInvestigation('inv-resumed-after-refresh')
    window.sessionStorage.setItem('mpi_active_operation_id', 'op-in-flight-1')

    let pollCount = 0
    vi.spyOn(api, 'getOperationStatus').mockImplementation(async (opId) => {
      pollCount += 1
      expect(opId).toBe('op-in-flight-1')
      if (pollCount === 1) {
        return {
          operation_id: 'op-in-flight-1',
          id: 'op-in-flight-1',
          status: 'committing',
          progress_stage: 'committing',
        }
      }
      return {
        operation_id: 'op-in-flight-1',
        id: 'op-in-flight-1',
        status: 'completed',
        progress_stage: 'completed',
        result_investigation_id: recoveredInv.id,
      }
    })
    const invSpy = vi.spyOn(api, 'getInvestigation').mockResolvedValue(recoveredInv)

    render(
      <ThemeProvider>
        <App />
      </ThemeProvider>,
    )

    await waitFor(() => expect(screen.getByText(/Investigation #inv-resumed-after-refresh is committed/i)).toBeInTheDocument(), {
      timeout: 5000,
    })
    expect(invSpy).toHaveBeenCalledWith('inv-resumed-after-refresh')
    expect(window.sessionStorage.getItem('mpi_active_investigation_id')).toBe('inv-resumed-after-refresh')
    expect(window.sessionStorage.getItem('mpi_active_operation_id')).toBeNull()
    expect(screen.queryByText(/Session-only result/i)).not.toBeInTheDocument()
  })

  it('recovers committed result even if operation status reports interrupted with result_investigation_id', async () => {
    const lateInv = makePersistedInvestigation('inv-late-commit-99')
    window.sessionStorage.setItem('mpi_active_operation_id', 'op-interrupted-with-result')

    vi.spyOn(api, 'getOperationStatus').mockResolvedValue({
      operation_id: 'op-interrupted-with-result',
      id: 'op-interrupted-with-result',
      status: 'interrupted',
      result_investigation_id: lateInv.id,
    })
    vi.spyOn(api, 'getInvestigation').mockResolvedValue(lateInv)

    render(
      <ThemeProvider>
        <App />
      </ThemeProvider>,
    )

    await waitFor(() => expect(screen.getByText(/Investigation #inv-late-commit-99 is committed/i)).toBeInTheDocument())
    expect(window.sessionStorage.getItem('mpi_active_investigation_id')).toBe('inv-late-commit-99')
    expect(window.sessionStorage.getItem('mpi_active_operation_id')).toBeNull()
    expect(screen.queryByText(/interrupted/i)).not.toBeInTheDocument()
  })

  it('clears operation storage and surfaces interrupted error cleanly when no investigation committed', async () => {
    window.sessionStorage.setItem('mpi_active_operation_id', 'op-uncommitted-crash')
    vi.spyOn(api, 'getOperationStatus').mockResolvedValue({
      operation_id: 'op-uncommitted-crash',
      id: 'op-uncommitted-crash',
      status: 'interrupted',
      result_investigation_id: null,
      error: 'Background job was interrupted by a server restart before completing.',
    })

    render(
      <ThemeProvider>
        <App />
      </ThemeProvider>,
    )

    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent(/interrupted/i))
    expect(window.sessionStorage.getItem('mpi_active_operation_id')).toBeNull()
    expect(window.sessionStorage.getItem('mpi_active_investigation_id')).toBeNull()
  })
})
