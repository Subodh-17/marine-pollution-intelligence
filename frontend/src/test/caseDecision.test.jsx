import { useState } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import './mockLeaflet'
import DashboardTab from '../components/tabs/DashboardTab'
import ReportTab from '../components/tabs/ReportTab'
import { api } from '../api'
import { clearAuthSession, setAuthSession } from '../lib/auth'
import fixture from './fixtures/investigation.json'

vi.mock('../components/InteractiveMap', () => ({ default: () => null }))
afterEach(() => { clearAuthSession(); vi.restoreAllMocks() })

const ASHA = { decision: 'NOT_OIL', name: '<b>Asha</b>', name_verified: false, note: '<img src=x onerror=alert(1)>', at: '2026-12-25T14:03:00Z' }

function Case({ start }) {
  const [inv, setInv] = useState(start)
  return <ReportTab investigation={inv} onUpdateInvestigation={setInv} />
}
function open(decisions = []) {
  const report = vi.spyOn(api, 'getReportMarkdown').mockResolvedValue('# Report')
  render(<Case start={{ ...structuredClone(fixture), decisions }} />)
  return report
}
function fill() {
  fireEvent.change(screen.getByLabelText('Decision'), { target: { value: 'NOT_OIL' } })
  fireEvent.change(screen.getByLabelText('Your name'), { target: { value: 'Asha' } })
  fireEvent.click(screen.getByRole('button', { name: 'Save decision' }))
}

describe('a person\'s decision on a case', () => {
  it('is sent, shown as plain text, marked "not verified", and reloads the report', async () => {
    const save = vi.spyOn(api, 'saveDecision').mockResolvedValue({ decisions: [ASHA], persisted: true })
    const report = open()
    expect(screen.getByText(/nobody checks your name, and everyone who opens this case can see/i)).toBeInTheDocument()
    fill()
    expect(await screen.findByRole('status')).toHaveTextContent('saved with this case')
    expect(save).toHaveBeenCalledWith(fixture.id, { decision: 'NOT_OIL', name: 'Asha', note: '' })
    expect(screen.getByRole('listitem')).toHaveTextContent('Not an oil spill, <b>Asha</b> (name not verified)')
    expect(screen.getByRole('listitem')).toHaveTextContent('<img src=x onerror=alert(1)>')
    expect(document.querySelector('.case-decision img')).toBeNull()
    await waitFor(() => expect(report).toHaveBeenCalledTimes(2))
  })

  it('says when it was not saved, and keeps what was typed', async () => {
    vi.spyOn(api, 'saveDecision').mockRejectedValue({ response: { data: { detail: 'Database is away.' } } })
    open()
    fill()
    expect(await screen.findByRole('alert')).toHaveTextContent('Your decision was not saved. Database is away.')
    expect(screen.getByLabelText('Your name')).toHaveValue('Asha')
    expect(screen.getByLabelText('Decision')).toHaveValue('NOT_OIL')
  })

  it('says when the server cannot keep it', async () => {
    vi.spyOn(api, 'saveDecision').mockResolvedValue({ decisions: [ASHA], persisted: false })
    open()
    fill()
    expect(await screen.findByRole('status')).toHaveTextContent('only until the server restarts')
  })

  it('uses the account name of someone who is signed in', () => {
    setAuthSession('token', 'asha')
    open()
    expect(screen.queryByLabelText('Your name')).toBeNull()
    expect(screen.getByText('asha')).toBeInTheDocument()
  })

  it('still shows the name input when backend auth is off even if a stale token is stored', async () => {
    setAuthSession('stale-token', 'old-user')
    vi.spyOn(api, 'getConfig').mockResolvedValue({ auth_enabled: false })
    open()
    expect(await screen.findByLabelText('Your name')).toBeInTheDocument()
    expect(screen.queryByText('old-user')).toBeNull()
  })

  it('formats created_at with explicit UTC or numeric offsets without Invalid Date', async () => {
    const base = { mode: 'demo', detector_provenance: 'X', area_km2: 1, attribution_status: 'Y', candidate_count: 0, latest_decision: null }
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue({
      incidents: { total_investigations: 3, confirmed_oil: 0, lookalike_count: 0, review_required: 0 },
      recent_acquisitions: [
        { ...base, id: 'tz-plus', created_at: '2026-12-25T10:00:00+00:00' },
        { ...base, id: 'tz-minus', created_at: '2026-12-25T10:00:00-05:30' },
        { ...base, id: 'tz-naive', created_at: '2026-12-25T10:00:00' },
      ],
    })
    render(<DashboardTab investigation={null} />)
    await screen.findByText('#tz-plus')
    for (const id of ['tz-plus', 'tz-minus', 'tz-naive']) {
      const analysedCell = within(screen.getByText(`#${id}`).closest('tr')).getAllByRole('cell')[1]
      expect(analysedCell.textContent).not.toMatch(/Invalid Date/i)
      expect(analysedCell.textContent).toMatch(/2026/)
    }
  })

  it('is not offered when the server is too old to save it', () => {
    vi.spyOn(api, 'getReportMarkdown').mockResolvedValue('# Report')
    render(<ReportTab investigation={fixture} />)
    expect(screen.queryByText('Your decision on this case')).toBeNull()
  })

  it('appears in the list of cases', async () => {
    const row = { created_at: '2026-12-25T10:00:00', mode: 'demo', detector_provenance: 'X', area_km2: 1, attribution_status: 'Y', candidate_count: 0 }
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue({
      incidents: { total_investigations: 3, confirmed_oil: 0, lookalike_count: 0, review_required: 0 },
      recent_acquisitions: [{ ...row, id: 'a', latest_decision: ASHA }, { ...row, id: 'b', latest_decision: null }, { ...row, id: 'c' }],
    })
    render(<DashboardTab investigation={null} />)
    const cells = (id) => within(screen.getByText(`#${id}`).closest('tr')).getAllByRole('cell').at(-1)
    await screen.findByText('#a')
    expect(cells('a')).toHaveTextContent('Not an oil spill<b>Asha</b> (name not verified)')
    expect(cells('b')).toHaveTextContent('None yet')
    expect(cells('c')).toHaveTextContent('—')
  })
})
