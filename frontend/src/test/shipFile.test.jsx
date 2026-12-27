import { afterEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import './mockLeaflet'
import AisSourceNotice from '../components/AisSourceNotice'
import UploadSatelliteModal from '../components/UploadSatelliteModal'
import AisTab from '../components/tabs/AisTab'
import RankingTab from '../components/tabs/RankingTab'
import { api, apiClient } from '../api'
import fixture from './fixtures/investigation.json'

vi.mock('../components/InteractiveMap', () => ({ default: () => null }))
afterEach(() => vi.restoreAllMocks())

function ownFile() {
  const inv = structuredClone(fixture)
  inv.mode = 'real_satellite'
  Object.assign(inv.ais_summary, { ais_source: 'USER_UPLOADED_CSV', excluded_vessels: [] })
  return inv
}
const sized = (name, megabytes) => Object.defineProperty(new File(['x'], name), 'size', { value: megabytes * 1024 * 1024 })

describe('ships from the user\'s own file', () => {
  it('are marked as theirs and as a lead, not proof', () => {
    render(<AisSourceNotice investigation={ownFile()} />)
    expect(screen.getByRole('note')).toHaveTextContent(/ships from your file/i)
    expect(screen.getByRole('note')).toHaveTextContent(/a lead, not proof/i)
  })

  it('are sent with the image they belong to', async () => {
    const onSubmit = vi.fn(() => Promise.resolve())
    render(<UploadSatelliteModal onClose={() => {}} onSubmit={onSubmit} />)
    const ships = new File(['MMSI'], 'ships.csv')
    const image = new File(['x'], 'scene.tif')
    fireEvent.change(screen.getByLabelText(/upload sar/i), { target: { files: [image] } })
    fireEvent.change(screen.getByLabelText(/ship positions/i), { target: { files: [ships] } })
    fireEvent.click(screen.getByLabelText(/this is a sentinel-1 radar image/i))
    fireEvent.click(screen.getByText('Upload & run'))
    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith(image, expect.objectContaining({ aisFile: ships })))

    vi.spyOn(apiClient, 'get').mockResolvedValue({ data: { max_upload_size_mb: 50 } })
    const post = vi.spyOn(apiClient, 'post').mockResolvedValue({ data: {} })
    await api.uploadSatelliteImage(image, { aisFile: ships })
    await api.uploadSatelliteImage(image)
    expect(post.mock.calls.map(([, form]) => form.has('ais_file'))).toEqual([true, false])
  })

  it('count towards the upload limit together with the image', async () => {
    vi.spyOn(apiClient, 'get').mockResolvedValue({ data: { max_upload_size_mb: 50 } })
    const post = vi.spyOn(apiClient, 'post').mockResolvedValue({ data: {} })
    await expect(api.uploadSatelliteImage(sized('a.tif', 30), { aisFile: sized('s.csv', 30) }))
      .rejects.toMatchObject({ response: { data: { detail: expect.stringContaining('60 MB together') } } })
    expect(post).not.toHaveBeenCalled()
  })

  it('offer no filter that the server would refuse', () => {
    render(<AisTab investigation={ownFile()} onSelectVessel={() => {}} />)
    expect(screen.queryByRole('button', { name: /apply filters/i })).toBeNull()
    expect(screen.getByText(/a ship file is deleted after the check/i)).toBeInTheDocument()
    expect(screen.queryByText(/every vessel that appeared/i)).toBeNull()
  })

  it('get no invented ship type', () => {
    const inv = ownFile()
    inv.candidates[0].vessel_type = null
    render(<RankingTab investigation={inv} onSelectVessel={() => {}} />)
    expect(screen.getByText('Type not given')).toBeInTheDocument()
    expect(screen.queryByText('Commercial Vessel')).toBeNull()
  })
})
