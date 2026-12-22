import { describe, it, expect, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import './mockLeaflet'
import KpiCards from '../components/KpiCards'
import InteractiveMap from '../components/InteractiveMap'
import UploadSatelliteModal from '../components/UploadSatelliteModal'
import SatelliteTab from '../components/tabs/SatelliteTab'
import TimelineTab from '../components/tabs/TimelineTab'
import api, { apiClient } from '../api'
import fixture from './fixtures/investigation.json'

// What the backend returns for a slick in a file that does not say when it was taken.
function untimed() {
  const inv = structuredClone(fixture)
  Object.assign(inv.satellite, { observed_time: null, observed_time_source: null, age_estimate: null })
  Object.assign(inv.drift, {
    drift_status: 'TIME_UNKNOWN', probable_origin: null, backward_track: [], forward_track: [],
    origin_confidence: null, environment_source: null,
  })
  inv.drift.observed.timestamp = null
  inv.environment = null
  inv.candidates = []
  return inv
}

function openUpload(time, valid = true) {
  const onSubmit = vi.fn(() => Promise.resolve())
  render(<UploadSatelliteModal onClose={() => {}} onSubmit={onSubmit} />)
  const file = new File(['x'], 'scene.tif', { type: 'image/tiff' })
  fireEvent.change(screen.getByLabelText(/upload sar/i), { target: { files: [file] } })
  fireEvent.click(screen.getByLabelText(/this is a sentinel-1 radar image/i))
  const input = screen.getByLabelText(/image taken at \(utc\)/i)
  if (time) fireEvent.change(input, { target: { value: time } })
  if (!valid) input.setCustomValidity('incomplete')
  fireEvent.click(screen.getByText('Upload & run'))
  return { onSubmit, file }
}

describe('when the image was taken', () => {
  it.each([['KpiCards', KpiCards], ['SatelliteTab', SatelliteTab], ['TimelineTab', TimelineTab]])(
    '%s says the time is unknown instead of blaming the weather service', (_, Component) => {
      const { container } = render(<Component investigation={untimed()} />)
      expect(screen.getAllByText(/image time unknown/i).length).toBeGreaterThan(0)
      expect(container.textContent).not.toMatch(/no slick (was )?detected|metocean (data )?(unavailable|unreachable)|wind data could not/i)
    })

  it('keeps the area and the map, which do not depend on the time', () => {
    const kpi = render(<KpiCards investigation={untimed()} />)
    expect(kpi.container.textContent).toContain(`${fixture.satellite.geometry.area_km2}`)
    kpi.unmount()
    const map = render(<InteractiveMap investigation={untimed()} />)
    expect(map.container.textContent).toMatch(/time unknown/i)
    expect(map.container.textContent).not.toMatch(/no slick was detected/i)
  })

  it('shows the time that was used and where it came from', () => {
    const inv = structuredClone(fixture)
    Object.assign(inv.satellite, { observed_time: '2019-03-04T10:20:00', observed_time_source: 'entered_by_user' })
    render(<SatelliteTab investigation={inv} />)
    expect(screen.getByText('2019-03-04 10:20:00 UTC (entered by you)')).toBeInTheDocument()
  })

  it('does not claim a time for results saved before it was recorded', () => {
    const inv = structuredClone(fixture)
    delete inv.satellite.observed_time
    render(<SatelliteTab investigation={inv} />)
    expect(screen.getByText('Not recorded')).toBeInTheDocument()
  })

  it('sends the entered time as UTC', async () => {
    const { onSubmit, file } = openUpload('2019-03-04T10:20')
    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith(file, expect.objectContaining({ observedTime: '2019-03-04T10:20' })))
    const post = vi.spyOn(apiClient, 'post').mockResolvedValue({ data: {} })
    await api.uploadSatelliteImage(file, { observedTime: '2019-03-04T10:20' })
    expect(post.mock.calls[0][2].params.observed_time).toBe('2019-03-04T10:20Z')
    await api.uploadSatelliteImage(file, {})
    expect(post.mock.calls[1][2].params).not.toHaveProperty('observed_time')
  })

  it('can be left empty, but a half-filled or future time is not silently dropped', async () => {
    const empty = openUpload()
    await waitFor(() => expect(empty.onSubmit).toHaveBeenCalledTimes(1))
    document.body.innerHTML = ''
    expect(openUpload('2999-01-01T00:00').onSubmit).not.toHaveBeenCalled()
    document.body.innerHTML = ''
    expect(openUpload(null, false).onSubmit).not.toHaveBeenCalled()
  })
})
