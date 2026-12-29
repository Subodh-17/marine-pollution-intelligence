import { plainStatus } from '../lib/formatters'
import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen, waitFor, fireEvent, cleanup } from '@testing-library/react'
import DashboardTab from '../components/tabs/DashboardTab'
import api from '../api'
import fixture from './fixtures/investigation.json'

// CP-00.2 (F1/F2): the dashboard must never present made-up or degraded
// counts as healthy global totals.

const inv = {
  ...fixture,
  id: 'cp002-inv',
  satellite: { ...fixture.satellite, attribution_status: 'ATTRIBUTION_PERMITTED' },
}

const INCIDENTS = { total_investigations: 7, confirmed_oil: 3, lookalike_count: 2, no_oil_count: 1, review_required: 1 }

function payload(persistence, extra = {}) {
  return {
    incidents: INCIDENTS,
    status_breakdown: { ATTRIBUTION_PERMITTED: 3 },
    model_readiness: { runtime: 'onnxruntime_cpu', honest_metrics: {} },
    jobs: { active: 0, completed: 0, failed: 0, recent: [], source: 'in_memory_process', durable: false },
    data_sources: persistence ? { persistence } : {},
    recent_acquisitions: [],
    ...extra,
  }
}

const OPERATIONAL = { backend: 'SQLite Local', status: 'OPERATIONAL', summary_source: 'database', durable: true, complete: true, is_fallback: false }
const DISABLED = { backend: 'In-Memory', status: 'DISABLED', summary_source: 'in_memory', durable: false, complete: false, is_fallback: false }
const fallback = (status, category, reason) => ({
  backend: 'SQLite Local', status, summary_source: 'in_memory_fallback', durable: false, complete: false,
  is_fallback: true, failure_category: category, fallback_reason: reason,
})

function cardValue(label) {
  const el = screen.getByText(label)
  return el.parentElement.textContent.replace(label, '').trim()
}

function httpError(status, detail) {
  return Object.assign(new Error(`Request failed with status code ${status}`), {
    response: { status, data: { detail } },
  })
}

afterEach(() => { cleanup(); vi.restoreAllMocks() })

describe('DashboardTab command-center failure handling (F1)', () => {
  it('HTTP 503 shows an explicit unavailable state and no made-up global totals', async () => {
    vi.spyOn(api, 'getCommandCenter').mockRejectedValue(
      httpError(503, 'Mandatory database persistence is currently unavailable.'),
    )
    render(<DashboardTab investigation={inv} />)

    const alert = await screen.findByTestId('command-center-error')
    expect(alert.textContent).toContain('The totals could not be loaded')
    expect(alert.textContent).toContain('HTTP 503')
    expect(alert.textContent).toContain('Mandatory database persistence is currently unavailable.')

    for (const label of ['Scenes analyzed', 'Model says oil, not reviewed', 'Look-alikes', 'Need review']) {
      expect(cardValue(label)).toBe('—')
    }
    expect(screen.queryByText('Up to date')).toBeNull()
    expect(screen.getByTestId('persistence-row').textContent).toContain('HTTP 503')
    expect(screen.getByText(/The list of investigations could not be loaded/)).toBeInTheDocument()
    expect(screen.queryByText(/No saved investigations yet/)).toBeNull()
  })

  it('keeps investigation-specific information, labelled separately from global totals', async () => {
    vi.spyOn(api, 'getCommandCenter').mockRejectedValue(httpError(503, 'down'))
    render(<DashboardTab investigation={inv} />)
    await screen.findByTestId('command-center-error')
    const cur = screen.getByTestId('current-investigation-status')
    expect(cur.textContent).toContain('This investigation')
    expect(cur.textContent).toContain('not included as a global total')
    expect(cur.textContent).toContain('Ships ranked')
  })

  it('a network error with no HTTP status is also reported as unavailable', async () => {
    vi.spyOn(api, 'getCommandCenter').mockRejectedValue(new Error('Network Error'))
    render(<DashboardTab investigation={inv} />)
    const alert = await screen.findByTestId('command-center-error')
    expect(alert.textContent).not.toContain('HTTP')
    expect(cardValue('Scenes analyzed')).toBe('—')
    expect(screen.getByTestId('persistence-row').textContent).toContain('Unreachable')
  })

  it('Retry refetches and shows healthy data once the backend recovers', async () => {
    const spy = vi.spyOn(api, 'getCommandCenter')
      .mockRejectedValueOnce(httpError(503, 'Mandatory database persistence is currently unavailable.'))
      .mockResolvedValueOnce(payload(OPERATIONAL))
    render(<DashboardTab investigation={inv} />)
    await screen.findByTestId('command-center-error')
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await waitFor(() => expect(cardValue('Scenes analyzed')).toBe('7'))
    expect(spy).toHaveBeenCalledTimes(2)
    expect(screen.queryByTestId('command-center-error')).toBeNull()
    expect(screen.getByText('Up to date')).toBeInTheDocument()
  })

  it('while loading, shows no counts and no Up to date claim', () => {
    vi.spyOn(api, 'getCommandCenter').mockReturnValue(new Promise(() => {}))
    render(<DashboardTab investigation={inv} />)
    expect(cardValue('Scenes analyzed')).toBe('—')
    expect(screen.queryByText('Up to date')).toBeNull()
    expect(screen.getByTestId('persistence-row').textContent).toContain('Checking')
  })
})

describe('DashboardTab persistence health (F2)', () => {
  it('OPERATIONAL: healthy behaviour preserved (counts, Up to date, no degraded notice)', async () => {
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue(payload(OPERATIONAL))
    render(<DashboardTab investigation={inv} />)
    await waitFor(() => expect(cardValue('Scenes analyzed')).toBe('7'))
    expect(cardValue('Model says oil, not reviewed')).toBe('3')
    expect(screen.getByText('Up to date')).toBeInTheDocument()
    expect(screen.queryByTestId('persistence-notice')).toBeNull()
    expect(screen.queryByTestId('command-center-error')).toBeNull()
    expect(screen.getByTestId('persistence-row').textContent).toContain('Operational')
  })

  it.each([
    ['UNAVAILABLE_IN_MEMORY_FALLBACK', 'database_unavailable', 'Database unavailable; showing incomplete in-memory session counts only (not durable).'],
    ['DEGRADED_QUERY_FAILED', 'database_query_failed', 'Database summary query failed; showing incomplete in-memory session counts only (not durable).'],
    ['DEGRADED_MALFORMED_RECORD', 'malformed_legacy_json', 'Stored legacy record JSON is malformed; showing incomplete in-memory session counts only (not durable).'],
  ])('%s fallback is labelled degraded, not durable and incomplete', async (status, category, reason) => {
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue(payload(fallback(status, category, reason)))
    render(<DashboardTab investigation={inv} />)
    const notice = await screen.findByTestId('persistence-notice')
    expect(notice.textContent).toContain(`Storage: ${plainStatus(status)}`)
    expect(notice.textContent).toContain(reason)
    expect(notice.textContent).toContain('Lost on restart')
    expect(notice.textContent).toContain('May be incomplete')
    expect(screen.queryByText('Up to date')).toBeNull()
    expect(screen.getAllByText(plainStatus(status)).length).toBeGreaterThan(0) // badge shows the backend status
    expect(screen.getByTestId('incident-log-source-note').textContent).toContain('in-memory fallback')
  })

  it('DISABLED is distinguishable from healthy persistence', async () => {
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue(payload(DISABLED))
    render(<DashboardTab investigation={inv} />)
    const notice = await screen.findByTestId('persistence-notice')
    expect(notice.textContent).toContain('Storage: Disabled')
    expect(notice.textContent).toContain('this server process only')
    expect(notice.textContent).toContain('Lost on restart')
    expect(screen.queryByText('Up to date')).toBeNull()
    expect(screen.getByTestId('persistence-row').textContent).toContain('Disabled')
    expect(cardValue('Scenes analyzed')).toBe('7')
  })
})
