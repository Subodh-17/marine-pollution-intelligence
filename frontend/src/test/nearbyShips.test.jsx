import { afterEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import NearbyShips from '../components/NearbyShips'
import { api } from '../api'
import fixture from './fixtures/investigation.json'

afterEach(() => vi.restoreAllMocks())

function confirmedOil(change = () => {}) {
  const inv = structuredClone(fixture)
  inv.mode = 'real_satellite'
  Object.assign(inv.satellite, {
    detector_provenance: 'ML_REAL_ZENODO_TRAINED', attribution_status: 'ABSTAINED_NO_AIS_DATA', observed_time: '2019-01-01T05:12:00',
    geolocation_is_assumed: false, scene_classification: { oil_status: 'LIKELY_OIL' },
  })
  delete inv.satellite.attribution_gating
  change(inv)
  return inv
}
const answer = (ships) => ({ ships, window_start: '2018-12-31T05:12:00', window_end: '2019-01-01T05:12:00' })
const SHIP = { name: 'BRAVO', mmsi: '419000111', flag: 'IND', type: 'TANKER', hours: 2, first_hour: '2018-12-31T07:00:00', last_hour: '2019-01-01T05:00:00' }

function show(investigation, { enabled = true } = {}) {
  vi.spyOn(api, 'getConfig').mockResolvedValue({ nearby_ships_enabled: enabled })
  return render(<NearbyShips investigation={investigation} />)
}
const open = async () => fireEvent.click(await screen.findByRole('button', { name: /show ships in the area/i }))

describe('real ships in the area', () => {
  it('are fetched only on request, with the credit and without calling anyone a suspect', async () => {
    const get = vi.spyOn(api, 'getNearbyShips').mockResolvedValue(answer([SHIP, { ...SHIP, name: null, type: null, flag: null, mmsi: null }]))
    show(confirmedOil())
    expect(await screen.findByText(/ships in the area, not suspects/i)).toBeInTheDocument()
    expect(get).not.toHaveBeenCalled()
    await open()
    expect(await screen.findByRole('cell', { name: 'BRAVO' })).toBeInTheDocument()
    expect(screen.getByRole('cell', { name: 'Tanker' })).toBeInTheDocument()
    expect(screen.getByRole('cell', { name: 'Name not sent' })).toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent('2 ships, in order of name. 2018-12-31 05:12 to 2019-01-01 05:12 UTC.')
    expect(screen.getByRole('link', { name: 'Powered by Global Fishing Watch.' })).toHaveAttribute('href', 'https://globalfishingwatch.org')
  })

  it('an empty list is not presented as an empty sea', async () => {
    vi.spyOn(api, 'getNearbyShips').mockResolvedValue(answer([]))
    show(confirmedOil())
    await open()
    expect(await screen.findByRole('status')).toHaveTextContent(/does not mean no ship was there/i)
    expect(screen.queryByRole('table')).toBeNull()
  })

  it('a failure shows the reason and can be retried', async () => {
    vi.spyOn(api, 'getNearbyShips').mockRejectedValueOnce({ response: { data: { detail: 'Try again after 2027-01-05.' } } }).mockResolvedValue(answer([SHIP]))
    show(confirmedOil())
    await open()
    expect(await screen.findByRole('alert')).toHaveTextContent('Try again after 2027-01-05.')
    await open()
    expect(await screen.findByRole('cell', { name: 'BRAVO' })).toBeInTheDocument()
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it.each([
    ['a demo case', inv => { inv.mode = 'demo' }],
    ['an unknown place', inv => { inv.satellite.geolocation_is_assumed = true }],
    ['an unknown time', inv => { inv.satellite.observed_time = null }],
    ['a look-alike', inv => { inv.satellite.scene_classification.oil_status = 'LOOKALIKE' }],
    ['oil that the trained model did not confirm', inv => { inv.satellite.detector_provenance = 'CLASSICAL_DARK_SPOT' }],
  ])('are not offered for %s', async (_, change) => {
    const { container } = show(confirmedOil(change))
    await Promise.resolve()
    expect(container).toBeEmptyDOMElement()
    expect(api.getConfig).not.toHaveBeenCalled()
  })

  it('are not offered while the server has no key', async () => {
    const { container } = show(confirmedOil(), { enabled: false })
    await vi.waitFor(() => expect(api.getConfig).toHaveBeenCalled())
    expect(container).toBeEmptyDOMElement()
  })
})
