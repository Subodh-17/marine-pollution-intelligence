import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import AisSourceNotice from '../components/AisSourceNotice'
import VesselDetailDrawer from '../components/VesselDetailDrawer'
import AisTab from '../components/tabs/AisTab'
import DashboardTab from '../components/tabs/DashboardTab'
import RankingTab from '../components/tabs/RankingTab'
import fixture from './fixtures/investigation.json'

vi.mock('../components/InteractiveMap', () => ({ default: () => null }))
vi.mock('../api', () => ({ default: { getCommandCenter: () => new Promise(() => {}) } }))
afterEach(cleanup)

const NO_AIS = 'No real AIS data is available for this satellite scene, so no vessels were evaluated.'

function inv(aisSource, mode = 'demo') {
  const copy = structuredClone(fixture)
  copy.mode = mode
  copy.ais_summary.ais_source = aisSource
  return copy
}

function realSceneWithoutAis() {
  const copy = inv('NOT_RUN', 'real_satellite')
  copy.candidates = []
  copy.ais_summary.reference_dataset = NO_AIS
  copy.ais_summary.excluded_vessels = []
  copy.satellite.source = 'USER_UPLOADED_REAL_IMAGE'
  copy.satellite.attribution_gating = { gated: true, status: 'ABSTAINED_NO_AIS_DATA', reason: NO_AIS }
  return copy
}

describe('the console always says where vessel data came from', () => {
  it.each(['SYNTHETIC_DEMO', 'LIVE_AIS_UNAVAILABLE_FALLBACK_SYNTHETIC'])('%s is labelled as simulated', (source) => {
    render(<AisSourceNotice investigation={inv(source)} />)
    expect(screen.getByRole('note')).toHaveTextContent(/simulated vessels/i)
  })

  it.each(['USER_UPLOADED_CSV', 'LIVE_AIS'])('%s carries no simulated label', (source) => {
    render(<AisSourceNotice investigation={inv(source)} />)
    expect(screen.queryByRole('note')).toBeNull()
  })

  it('says why no vessels were evaluated', () => {
    render(<AisSourceNotice investigation={realSceneWithoutAis()} />)
    expect(screen.getByRole('note')).toHaveTextContent(NO_AIS)
  })

  it.each([
    ['SYNTHETIC_DEMO', 'DEMO SCENARIO'],
    ['USER_UPLOADED_REAL_IMAGE', 'INVESTIGATION'],
  ])('the dashboard map badge for a %s scene says %s, never a live incident', (source, label) => {
    const copy = inv('SYNTHETIC_DEMO')
    copy.satellite.source = source
    render(<DashboardTab investigation={copy} />)
    expect(screen.getByText(`${label} #${copy.id}`)).toBeInTheDocument()
    expect(screen.queryByText(/live incident/i)).toBeNull()
  })

  it('labels a simulated vessel inside its detail drawer', () => {
    const demo = inv('SYNTHETIC_DEMO')
    render(<VesselDetailDrawer investigation={demo} mmsi={demo.candidates[0].mmsi} rank={0} onClose={() => {}} />)
    expect(screen.getByRole('note')).toHaveTextContent(/simulated vessels/i)
  })

  it('ranking gives the gate reason, not a claim that the oil evidence was weak', () => {
    render(<RankingTab investigation={realSceneWithoutAis()} onSelectVessel={() => {}} />)
    expect(screen.queryByText(/did not meet the positive oil classification threshold/i)).toBeNull()
    expect(screen.getAllByText(NO_AIS).length).toBeGreaterThan(0)
  })

  it('ranking never defaults missing gating metadata to CONFIRMED', () => {
    const missingGating = {
      ...inv('SYNTHETIC_DEMO'),
      satellite: { ...inv('SYNTHETIC_DEMO').satellite, attribution_gating: undefined },
      ais_summary: { ...inv('SYNTHETIC_DEMO').ais_summary, attribution_status: undefined },
    }
    render(<RankingTab investigation={missingGating} onSelectVessel={() => {}} />)
    expect(screen.getByText('POLICY: UNREVIEWED')).toBeInTheDocument()
    expect(screen.queryByText(/CONFIRMED/i)).toBeNull()
  })

  it('AIS tab does not claim traffic was checked when it was not', () => {
    render(<AisTab investigation={realSceneWithoutAis()} onSelectVessel={() => {}} />)
    expect(screen.queryByText(/every vessel that appeared in the raw AIS traffic/i)).toBeNull()
    expect(screen.getAllByText(/no AIS traffic was evaluated/i).length).toBeGreaterThan(0)
  })

  it.each([
    [inv('SYNTHETIC_DEMO'), 'DEMO SIM', 'DEMO SIM'],
    [realSceneWithoutAis(), 'UPLOADED', 'NO DATA'],
    [inv('USER_UPLOADED_CSV'), 'DEMO SIM', 'UPLOADED'],
    [inv('LIVE_AIS'), 'DEMO SIM', 'LIVE'],
    [null, 'NO DATA', 'NO DATA'],
  ])('dashboard pipeline rows follow the open investigation (%#)', (investigation, sar, ais) => {
    render(<DashboardTab investigation={investigation} onSelectVessel={() => {}} />)
    expect(screen.getByTestId('sar-source-row')).toHaveTextContent(sar)
    expect(screen.getByTestId('ais-source-row')).toHaveTextContent(ais)
  })
})
