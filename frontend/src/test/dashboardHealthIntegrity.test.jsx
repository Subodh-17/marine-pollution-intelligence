import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen, waitFor, cleanup } from '@testing-library/react'
import DashboardTab from '../components/tabs/DashboardTab'
import api from '../api'
import fixture from './fixtures/investigation.json'

const inv = { ...fixture, id: 'cp004-inv' }
const OPERATIONAL_DURABLE = {
  backend: 'SQLite Local',
  status: 'OPERATIONAL',
  summary_source: 'database',
  durable: true,
  complete: true,
  is_fallback: false,
}

const cardValue = (label) => screen.getByText(label).parentElement.textContent.replace(label, '').trim()

afterEach(() => { cleanup(); vi.restoreAllMocks() })

describe('CP-00.4 DashboardTab health & shape integrity', () => {
  it.each([
    ['OPERATIONAL with durable=false', { backend: 'SQLite Local', status: 'OPERATIONAL', summary_source: 'database', durable: false, complete: false, is_fallback: false }],
    ['OPERATIONAL omitting durable', { backend: 'SQLite Local', status: 'OPERATIONAL', summary_source: 'database' }],
    ['OPERATIONAL with is_fallback=true', { backend: 'SQLite Local', status: 'OPERATIONAL', summary_source: 'in_memory_fallback', durable: true, complete: false, is_fallback: true }],
  ])('never displays Up to date for contradictory persistence metadata: %s', async (_label, persistence) => {
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue({
      incidents: { total_investigations: 5, confirmed_oil: 2, lookalike_count: 1, no_oil_count: 1, review_required: 1 },
      model_readiness: { honest_metrics: {} },
      recent_acquisitions: [],
      data_sources: { persistence },
    })
    render(<DashboardTab investigation={inv} />)
    await waitFor(() => expect(cardValue('Scenes analyzed')).toBe('5'))
    expect(screen.queryByText('Up to date')).toBeNull()
    expect(screen.getByTestId('persistence-notice')).toBeInTheDocument()
  })

  it('displays Up to date only when OPERATIONAL, durable=true, and is_fallback=false', async () => {
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue({
      incidents: { total_investigations: 0, confirmed_oil: 0, lookalike_count: 0, no_oil_count: 0, review_required: 0 },
      model_readiness: { honest_metrics: {} },
      recent_acquisitions: [],
      data_sources: { persistence: OPERATIONAL_DURABLE },
    })
    render(<DashboardTab investigation={inv} />)
    await waitFor(() => expect(cardValue('Scenes analyzed')).toBe('0'))
    expect(screen.getByText('Up to date')).toBeInTheDocument()
    expect(screen.queryByTestId('persistence-notice')).toBeNull()
  })

  it.each([
    ['incidents is an array', { incidents: [], data_sources: { persistence: OPERATIONAL_DURABLE } }],
    ['incidents is an empty object', { incidents: {}, data_sources: { persistence: OPERATIONAL_DURABLE } }],
    ['incidents total_investigations is non-numeric', { incidents: { total_investigations: '5' }, data_sources: { persistence: OPERATIONAL_DURABLE } }],
  ])('rejects malformed incidents shape as INVALID RESPONSE: %s', async (_label, payload) => {
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue(payload)
    render(<DashboardTab investigation={inv} />)
    const alert = await screen.findByTestId('command-center-error')
    expect(alert.textContent).toContain('incomplete')
    expect(screen.queryByText('Up to date')).toBeNull()
    expect(cardValue('Scenes analyzed')).toBe('—')
    expect(screen.getByTestId('persistence-row').textContent).toContain('Invalid response')
  })
})
