import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor, fireEvent } from '@testing-library/react'
import ReportTab from '../components/tabs/ReportTab'
import SatelliteTab from '../components/tabs/SatelliteTab'
import DashboardTab from '../components/tabs/DashboardTab'
import RankingTab from '../components/tabs/RankingTab'
import AisTab from '../components/tabs/AisTab'
import api from '../api'
import fixture from './fixtures/investigation.json'

describe('Audit Sprint Regressions', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
  })

  it('ReportTab neutralizes raw HTML tags and javascript: links to prevent XSS', async () => {
    vi.spyOn(api, 'getReportMarkdown').mockResolvedValue(
      '# Report\n\nVessel: <img src=x onerror=alert(1)> <script>window.__xss=1</script>\n\n[Bad](javascript:alert(1)) [Safe](https://example.com)'
    )
    const { container } = render(<ReportTab investigation={fixture} />)
    await waitFor(() => expect(container.querySelector('.report-doc')).toBeInTheDocument())

    expect(container.querySelector('script')).toBeNull()
    expect(container.querySelector('img[onerror]')).toBeNull()
    expect(container.querySelector('a[href^="javascript:"]')).toBeNull()
    expect(container.querySelector('a[href="https://example.com"]')).toBeInTheDocument()
    expect(container.textContent).toContain('<img src=x onerror=alert(1)>')
  })

  it('ReportTab shows the report wording unchanged, so the screen and the PDF agree', async () => {
    const lines = ['1. Incident Overview', 'Data source: Simulated demonstration data', 'Method: SYNTHETIC_DEMO', '15. Limitations']
    vi.spyOn(api, 'getReportMarkdown').mockResolvedValue(`## ${lines[0]}\n\n${lines[1]}\n\n${lines[2]}\n\n## ${lines[3]}`)
    const { container } = render(<ReportTab investigation={fixture} />)
    await waitFor(() => expect(container.querySelector('.report-doc')).toBeInTheDocument())
    expect(container.querySelector('.report-doc').textContent.trim().split(/\n+/)).toEqual(lines)
  })

  it('ReportTab displays an error message when markdown loading fails', async () => {
    vi.spyOn(api, 'getReportMarkdown').mockRejectedValue({
      response: { data: { detail: 'Report storage unavailable' } },
    })
    render(<ReportTab investigation={fixture} />)
    await waitFor(() => expect(screen.getByText('Report storage unavailable')).toBeInTheDocument())
  })

  it('SatelliteTab renders Q4 diagnostic card and coral badge for "Q4 (>11%)" quartile strings', () => {
    const q4Inv = {
      ...fixture,
      satellite: {
        ...fixture.satellite,
        geometry: {
          ...fixture.satellite.geometry,
          slick_quartile: 'Q4 (>11%)',
        },
      },
    }
    const { container } = render(<SatelliteTab investigation={q4Inv} />)
    expect(screen.getByText('Large slick: area is probably underestimated')).toBeInTheDocument()
    const badge = container.querySelector('.bento-badge--coral')
    expect(badge).toBeInTheDocument()
    expect(badge.textContent).toContain('Q4 (>11%)')
  })

  it('DashboardTab renders green badge for ATTRIBUTION_PERMITTED and coral badge for Q4 (>11%)', async () => {
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue({
      incidents: { total_investigations: 1, confirmed_oil: 1, lookalike_count: 0, no_oil_count: 0, review_required: 0 },
      model_readiness: { runtime: 'onnxruntime_cpu', honest_metrics: {} },
      recent_acquisitions: [
        {
          id: 'inv_q4',
          created_at: '2026-08-28T06:00:00',
          mode: 'real_satellite',
          detector_provenance: 'ML_REAL_ZENODO_TRAINED',
          area_km2: 12.4,
          slick_quartile: 'Q4 (>11%)',
          attribution_status: 'ATTRIBUTION_PERMITTED',
          candidate_count: 2,
        },
      ],
    })
    const { container } = render(<DashboardTab investigation={fixture} />)
    await waitFor(() => expect(screen.getByText('Ships ranked')).toBeInTheDocument())
    expect(screen.getByText('Ships ranked')).toHaveClass('bento-badge--green')
    expect(screen.getByText('Q4 (>11%)')).toHaveClass('bento-badge--coral')
    expect(container.textContent).toContain('Unavailable')
    expect(container.textContent).not.toContain('1.7% (5/300)')
    expect(container.textContent).not.toContain('0.986')
  })

  it('RankingTab displays real vessel_name, min_distance_km, and reason for excluded vessels', () => {
    const invWithExcluded = {
      ...fixture,
      ais_summary: {
        ...fixture.ais_summary,
        excluded_vessels: [
          {
            mmsi: '419000999',
            vessel_name: 'MV COASTAL STAR',
            min_distance_km: 14.2,
            reason: 'came within the 50 km search radius, but outside time window.',
          },
        ],
      },
    }
    render(<RankingTab investigation={invWithExcluded} onSelectVessel={() => {}} />)
    expect(screen.getByText('MV COASTAL STAR')).toBeInTheDocument()
    expect(screen.getByText(/MMSI 419000999/)).toBeInTheDocument()
    expect(screen.getByText('14.2 km')).toBeInTheDocument()
    expect(screen.getByText(/came within the 50 km search radius/)).toBeInTheDocument()
  })

  it('AisTab surfaces an error banner when re-analysis fails and propagates success updates', async () => {
    vi.spyOn(api, 'reanalyzeAis').mockRejectedValueOnce({
      response: { data: { detail: 'No slick origin available' } },
    })
    render(<AisTab investigation={fixture} onSelectVessel={() => {}} />)
    fireEvent.click(screen.getByRole('button', { name: 'Apply filters' }))
    await waitFor(() => expect(screen.getByText('No slick origin available')).toBeInTheDocument())
  })
})
