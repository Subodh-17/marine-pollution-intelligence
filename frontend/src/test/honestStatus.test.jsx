import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, within } from '@testing-library/react'
import DashboardTab from '../components/tabs/DashboardTab'
import MlTrainingTab from '../components/tabs/MlTrainingTab'
import api from '../api'
import fixture from './fixtures/investigation.json'

vi.mock('../components/InteractiveMap', () => ({ default: () => null }))
afterEach(() => { cleanup(); vi.restoreAllMocks() })

describe('Dashboard weather sources follow the open investigation', () => {
  const ENV = { source: 'REAL_OPEN_METEO', wind_provider: 'OPEN_METEO_NOAA_GFS_ECMWF' }

  it.each([
    ['Open-Meteo', { ...ENV, current_provider: 'OPEN_METEO_COPERNICUS_CMEMS' }, 'Available', 'Available'],
    ['MET Norway', { ...ENV, current_provider: 'COPERNICUS_CMEMS' }, 'Available', 'Available'],
    ['wind only', { ...ENV, source: 'PARTIAL_REAL', current_provider: 'UNAVAILABLE', current_speed_ms: null }, 'Unavailable', 'Available'],
    ['simulated', { source: 'SYNTHETIC_DEMO', wind_provider: 'SYNTHETIC_TRIGONOMETRIC_DEMO', current_provider: 'SYNTHETIC_TRIGONOMETRIC_DEMO' }, 'Simulated', 'Simulated'],
    ['an older case', { source: 'REAL' }, 'Not recorded', 'Not recorded'],
    ['no weather lookup', null, 'Not checked', 'Not checked'],
  ])('%s', (_, environment, current, wind) => {
    vi.spyOn(api, 'getCommandCenter').mockReturnValue(new Promise(() => {}))
    render(<DashboardTab investigation={{ ...fixture, environment }} />)
    expect(screen.getByTestId('current-source-row').textContent).toMatch(new RegExp(`${current}$`))
    expect(screen.getByTestId('wind-source-row').textContent).toMatch(new RegExp(`${wind}$`))
  })
})

it('the case list shows when a case was analysed, in local time, and does not call it the acquisition time', async () => {
  vi.spyOn(api, 'getCommandCenter').mockResolvedValue({
    incidents: { total_investigations: 1, confirmed_oil: 1, lookalike_count: 0, review_required: 0 },
    data_sources: {},
    recent_acquisitions: [{ id: 'case1', created_at: '2026-08-30T04:12:36.404394', mode: 'demo' }],
  })
  render(<DashboardTab investigation={fixture} />)
  const row = (await screen.findByText('#case1')).closest('tr')
  expect(within(row).getByText(new Date('2026-08-30T04:12:36.404Z').toLocaleString())).toBeInTheDocument()
  expect(screen.getByRole('columnheader', { name: 'Analysed' })).toBeInTheDocument()
  expect(screen.queryByText(/Acquisition Time/)).toBeNull()
  expect(screen.getByText('Model says oil, not reviewed')).toBeInTheDocument()
})

it.each([
  [false, 'Not mitigated: the multiscale pass is off on this server'],
  [true, 'Multiscale pass for large slicks: on (experimental)'],
  [undefined, 'Multiscale setting not reported'],
])('the model page shows the multiscale setting the server reports (%s)', async (multiscale_enabled, text) => {
  vi.spyOn(api, 'getMlStatus').mockResolvedValue({ available: true, model_info: { multiscale_enabled } })
  vi.spyOn(api, 'getMlTrainingHistory').mockResolvedValue({ available: false })
  vi.spyOn(api, 'getMlDatasetStatus').mockResolvedValue({})
  vi.spyOn(api, 'getMlMetrics').mockResolvedValue({
    metrics_available: true,
    slick_size_quartiles: { Q4_largest: { frame_coverage: '>11%', share_of_oil_pixels: 0.7, mean_pixel_recall: 0.3 } },
  })
  render(<MlTrainingTab />)
  expect(await screen.findByText(text)).toBeInTheDocument()
})
