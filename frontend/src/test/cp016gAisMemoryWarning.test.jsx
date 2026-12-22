import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import React from 'react'
import AisTab from '../components/tabs/AisTab'
import api from '../api'
import investigationFixture from './fixtures/investigation.json'

vi.mock('../components/InteractiveMap', () => ({
  default: () => React.createElement('div', { 'data-testid': 'map-stub' }),
}))

vi.mock('../api', () => ({
  default: {
    reanalyzeAis: vi.fn(),
  },
}))

describe('CP-01.6G AisTab memory-only persistence warning', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('displays explicit memory-only caveat when backend returns persisted=false memory_only', async () => {
    api.reanalyzeAis.mockResolvedValue({
      search_radius_km: 80,
      time_window_hours: 16,
      total_raw_records: 100,
      cleaned_records: 95,
      within_spatial_filter: 20,
      vessel_count: 1,
      candidates: investigationFixture.candidates,
      excluded_vessels: [],
      persisted: false,
      persistence_mode: 'memory_only',
      persistence_status: 'DISABLED',
      persistence_warning: 'Persistence is disabled (DATABASE_ENABLED=false); changes are stored in memory only.',
    })

    const onUpdate = vi.fn()
    render(
      <AisTab
        investigation={investigationFixture}
        selectedMmsi={null}
        onSelectVessel={() => {}}
        onUpdateInvestigation={onUpdate}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: /Apply filters/i }))

    await waitFor(() => {
      expect(screen.getByTestId('ais-memory-only-warning')).toBeTruthy()
    })
    expect(screen.getByTestId('ais-memory-only-warning').textContent).toContain('memory only')
    expect(onUpdate).toHaveBeenCalledTimes(1)
  })
})
