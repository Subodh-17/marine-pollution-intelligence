import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen, waitFor, cleanup } from '@testing-library/react'
import DashboardTab from '../components/tabs/DashboardTab'
import api from '../api'
import fixture from './fixtures/investigation.json'

const inv = { ...fixture, id: 'cp005-inv' }
const VALID_PERSISTENCE = {
  backend: 'SQLite Local',
  status: 'OPERATIONAL',
  summary_source: 'database',
  durable: true,
  complete: true,
  is_fallback: false,
}
const VALID_INCIDENTS = {
  total_investigations: 5,
  confirmed_oil: 2,
  lookalike_count: 1,
  no_oil_count: 1,
  review_required: 1,
}

const cardValue = (label) => screen.getByText(label).parentElement.textContent.replace(label, '').trim()

afterEach(() => { cleanup(); vi.restoreAllMocks() })

describe('CP-00.5 DashboardTab health-contract and payload integrity', () => {
  it('rejects JSON-parsed 1e400 (Infinity) as INVALID RESPONSE without showing Up to date (kills Y3)', async () => {
    const raw = JSON.parse(
      '{"incidents":{"total_investigations":1e400,"confirmed_oil":0,"lookalike_count":0,"no_oil_count":0,"review_required":0},"data_sources":{"persistence":{"status":"OPERATIONAL","durable":true,"complete":true,"is_fallback":false}},"recent_acquisitions":[]}',
    )
    expect(raw.incidents.total_investigations).toBe(Infinity)
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue(raw)

    render(<DashboardTab investigation={inv} />)
    const alert = await screen.findByTestId('command-center-error')
    expect(alert.textContent).toContain('incomplete')
    expect(screen.queryByText('Up to date')).toBeNull()
    expect(screen.getByTestId('persistence-row').textContent).toContain('Invalid response')
    expect(cardValue('Scenes analyzed')).toBe('—')
  })

  it.each([
    ['negative total', { ...VALID_INCIDENTS, total_investigations: -3 }],
    ['negative confirmed_oil', { ...VALID_INCIDENTS, confirmed_oil: -1 }],
    ['fractional confirmed_oil', { ...VALID_INCIDENTS, confirmed_oil: 2.5 }],
    ['string "NaN" in lookalike_count', { ...VALID_INCIDENTS, lookalike_count: 'NaN' }],
    ['string "lots" in review_required', { ...VALID_INCIDENTS, review_required: 'lots' }],
    ['NaN in total_investigations', { ...VALID_INCIDENTS, total_investigations: Number.NaN }],
    ['nested object in confirmed_oil (must not crash React)', { ...VALID_INCIDENTS, confirmed_oil: { a: 1 } }],
    ['array in lookalike_count', { ...VALID_INCIDENTS, lookalike_count: [1, 2] }],
    ['inconsistent sub-total exceeding total_investigations', { total_investigations: 0, confirmed_oil: 5, lookalike_count: 0, no_oil_count: 0, review_required: 0 }],
    ['missing sub-card counts (only total_investigations: 0)', { total_investigations: 0 }],
    ['invalid no_oil_count string', { ...VALID_INCIDENTS, no_oil_count: 'none' }],
  ])('rejects malformed incidents shape cleanly: %s', async (_label, incidents) => {
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue({
      incidents,
      data_sources: { persistence: VALID_PERSISTENCE },
      recent_acquisitions: [],
    })
    render(<DashboardTab investigation={inv} />)
    const alert = await screen.findByTestId('command-center-error')
    expect(alert.textContent).toContain('incomplete')
    expect(screen.queryByText('Up to date')).toBeNull()
    expect(cardValue('Scenes analyzed')).toBe('—')
    expect(screen.getByTestId('persistence-row').textContent).toContain('Invalid response')
  })

  it('rejects malformed nested recent_acquisitions or data_sources structures cleanly', async () => {
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue({
      incidents: VALID_INCIDENTS,
      data_sources: { persistence: VALID_PERSISTENCE },
      recent_acquisitions: [{ id: { bad: 1 } }],
    })
    render(<DashboardTab investigation={inv} />)
    await screen.findByTestId('command-center-error')
    expect(screen.getByTestId('persistence-row').textContent).toContain('Invalid response')
  })

  it('never shows Up to date when complete is false and warns MAY BE INCOMPLETE', async () => {
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue({
      incidents: VALID_INCIDENTS,
      data_sources: { persistence: { ...VALID_PERSISTENCE, complete: false } },
      recent_acquisitions: [],
    })
    render(<DashboardTab investigation={inv} />)
    await waitFor(() => expect(cardValue('Scenes analyzed')).toBe('5'))
    expect(screen.queryByText('Up to date')).toBeNull()
    const notice = screen.getByTestId('persistence-notice')
    expect(notice.textContent).toContain('May be incomplete')
    expect(notice.textContent).not.toContain('Lost on restart')
    expect(screen.getByTestId('persistence-row').textContent).toContain('Degraded')
  })

  it.each([
    ['omits complete', { backend: 'SQLite Local', status: 'OPERATIONAL', summary_source: 'database', durable: true, is_fallback: false }],
    ['complete is string "true"', { backend: 'SQLite Local', status: 'OPERATIONAL', summary_source: 'database', durable: true, complete: 'true', is_fallback: false }],
    ['omits durable', { backend: 'SQLite Local', status: 'OPERATIONAL', summary_source: 'database', complete: true, is_fallback: false }],
    ['durable is string "true"', { backend: 'SQLite Local', status: 'OPERATIONAL', summary_source: 'database', durable: 'true', complete: true, is_fallback: false }],
  ])('aligns badge and row to UNKNOWN without claiming NON-DURABLE when OPERATIONAL %s', async (_label, persistence) => {
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue({
      incidents: VALID_INCIDENTS,
      data_sources: { persistence },
      recent_acquisitions: [],
    })
    render(<DashboardTab investigation={inv} />)
    await waitFor(() => expect(cardValue('Scenes analyzed')).toBe('5'))
    expect(screen.queryByText('Up to date')).toBeNull()
    expect(screen.getByTestId('persistence-row').textContent).toContain('Unknown')
    expect(screen.getByTestId('persistence-row').textContent).not.toContain('NON-DURABLE')
    expect(screen.getByTestId('persistence-notice')).toBeInTheDocument()
  })

  it('preserves valid zero counts and empty recent_acquisitions with Up to date when OPERATIONAL, durable=true, complete=true', async () => {
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue({
      incidents: { total_investigations: 0, confirmed_oil: 0, lookalike_count: 0, no_oil_count: 0, review_required: 0 },
      model_readiness: { honest_metrics: {} },
      data_sources: { persistence: VALID_PERSISTENCE },
      recent_acquisitions: [],
    })
    render(<DashboardTab investigation={inv} />)
    await waitFor(() => expect(cardValue('Scenes analyzed')).toBe('0'))
    for (const label of ['Scenes analyzed', 'Model says oil, not reviewed', 'Look-alikes', 'Need review']) {
      expect(cardValue(label)).toBe('0')
    }
    expect(screen.getByText('Up to date')).toBeInTheDocument()
    expect(screen.queryByTestId('persistence-notice')).toBeNull()
    expect(screen.getByTestId('persistence-row').textContent).toContain('Operational')
  })
})
