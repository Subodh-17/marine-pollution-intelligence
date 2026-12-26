import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import ReportTab from '../components/tabs/ReportTab'
import TimelineTab from '../components/tabs/TimelineTab'

describe('Antigravity verification UI wording fixes', () => {
  it('ReportTab shows "Unknown" instead of "Evaluated" when attribution_status is missing', () => {
    const inv = {
      id: 'test-1',
      mode: 'real_satellite',
      satellite: {
        scene_classification: { label: 'Uncertain' },
        geometry: null,
        characterization: null,
        notes: [],
      },
      drift: { probable_origin: null, notes: [] },
      ais_summary: {},
      candidates: [],
      investigation_log: [],
    }
    render(<ReportTab investigation={inv} />)
    expect(screen.getByText(/Unknown/)).toBeInTheDocument()
    expect(screen.queryByText(/Evaluated/)).not.toBeInTheDocument()
  })

  it('TimelineTab empty state says "oldest traced point" instead of "probable origin"', () => {
    const inv = {
      id: 'test-2',
      satellite: { location_known: true, observed_time: '2026-01-01T00:00:00Z' },
      drift: { probable_origin: null, drift_status: 'UNAVAILABLE_NO_SLICK' },
      candidates: [],
    }
    render(<TimelineTab investigation={inv} onSelectVessel={() => {}} />)
    expect(screen.getByText(/oldest traced point/i)).toBeInTheDocument()
    expect(screen.queryByText(/probable origin/i)).not.toBeInTheDocument()
  })
})
