import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen, waitFor, cleanup, act } from '@testing-library/react'
import DashboardTab from '../components/tabs/DashboardTab'
import api from '../api'
import fixture from './fixtures/investigation.json'

// CP-00.3: guards for stale-response handling (previously untested) and for
// responses that do not report persistence health or incident totals.

const invA = { ...fixture, id: 'inv-A' }
const invB = { ...fixture, id: 'inv-B' }
const OPERATIONAL = { backend: 'SQLite Local', status: 'OPERATIONAL', summary_source: 'database', durable: true, complete: true, is_fallback: false }

function body(total, persistence = OPERATIONAL) {
  return {
    incidents: { total_investigations: total, confirmed_oil: 0, lookalike_count: 0, no_oil_count: 0, review_required: 0 },
    model_readiness: { honest_metrics: {} },
    recent_acquisitions: [],
    data_sources: persistence ? { persistence } : {},
  }
}

function deferred() {
  let resolve
  let reject
  const promise = new Promise((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
}

const cardValue = (label) => screen.getByText(label).parentElement.textContent.replace(label, '').trim()

afterEach(() => { cleanup(); vi.restoreAllMocks() })

describe('DashboardTab stale responses', () => {
  it('a late response for the previous investigation never replaces the current one', async () => {
    const a = deferred()
    const b = deferred()
    vi.spyOn(api, 'getCommandCenter').mockReturnValueOnce(a.promise).mockReturnValueOnce(b.promise)
    const { rerender } = render(<DashboardTab investigation={invA} />)
    rerender(<DashboardTab investigation={invB} />)
    await act(async () => { b.resolve(body(22)) })
    await waitFor(() => expect(cardValue('Scenes analyzed')).toBe('22'))
    await act(async () => { a.resolve(body(11)) })
    expect(cardValue('Scenes analyzed')).toBe('22')
  })

  it('a late failure for the previous investigation does not show an error over current data', async () => {
    const a = deferred()
    const b = deferred()
    vi.spyOn(api, 'getCommandCenter').mockReturnValueOnce(a.promise).mockReturnValueOnce(b.promise)
    const { rerender } = render(<DashboardTab investigation={invA} />)
    rerender(<DashboardTab investigation={invB} />)
    await act(async () => { b.resolve(body(5)) })
    await act(async () => { a.reject(Object.assign(new Error('503'), { response: { status: 503, data: { detail: 'down' } } })) })
    expect(cardValue('Scenes analyzed')).toBe('5')
    expect(screen.queryByTestId('command-center-error')).toBeNull()
  })

  it('previous counts are not shown while the next request is loading', async () => {
    const b = deferred()
    vi.spyOn(api, 'getCommandCenter').mockResolvedValueOnce(body(9)).mockReturnValueOnce(b.promise)
    const { rerender } = render(<DashboardTab investigation={invA} />)
    await waitFor(() => expect(cardValue('Scenes analyzed')).toBe('9'))
    rerender(<DashboardTab investigation={invB} />)
    expect(cardValue('Scenes analyzed')).toBe('—')
    expect(screen.queryByText('Up to date')).toBeNull()
  })
})

describe('DashboardTab unknown health and incomplete responses', () => {
  it('without persistence metadata it shows UNKNOWN, never Up to date', async () => {
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue(body(3, null))
    render(<DashboardTab investigation={invA} />)
    await waitFor(() => expect(cardValue('Scenes analyzed')).toBe('3'))
    expect(screen.queryByText('Up to date')).toBeNull()
    expect(screen.getByTestId('persistence-unknown-notice').textContent).toContain('Storage status not reported')
    expect(screen.getByTestId('persistence-row').textContent).toContain('Unknown')
  })

  it.each([
    ['an empty body', {}],
    ['a body without incident totals', { data_sources: { persistence: OPERATIONAL } }],
    ['a non-object body', 'oops'],
  ])('a 200 with %s is reported as an invalid response', async (_label, payload) => {
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue(payload)
    render(<DashboardTab investigation={invA} />)
    const alert = await screen.findByTestId('command-center-error')
    expect(alert.textContent).toContain('incomplete')
    expect(cardValue('Scenes analyzed')).toBe('—')
    expect(screen.queryByText('Up to date')).toBeNull()
    expect(screen.getByTestId('persistence-row').textContent).toContain('Invalid response')
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument()
  })
})

describe('DashboardTab accuracy card', () => {
  const show = (full_pipeline) => {
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue({ ...body(1), model_readiness: { honest_metrics: { full_pipeline } } })
    render(<DashboardTab investigation={invA} />)
    return screen.findByText(/is what an upload gets/)
  }
  const measured = { num_scenes: 369, false_alarm_rate: 0.0421, oil_pixel_recall: 0.3993 }

  it('says that the refused scenes count as wrong and were not checked for overlap', async () => {
    const text = await show({ ...measured, scenes_not_readable: 32 })
    await waitFor(() => expect(text).toHaveTextContent('refused to judge 32 of them (more than half empty); they count as wrong and were not checked for overlap'))
    expect(text).not.toHaveTextContent('no known overlap')
  })

  it('mentions no refused scenes when there are none', async () => {
    const text = await show({ ...measured, scenes_not_readable: 0 })
    await waitFor(() => expect(text).toHaveTextContent('369 test scenes'))
    expect(text).not.toHaveTextContent(/refused/)
  })
})
