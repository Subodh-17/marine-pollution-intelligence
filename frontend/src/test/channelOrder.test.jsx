import { describe, it, expect, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import UploadSatelliteModal from '../components/UploadSatelliteModal'
import api, { apiClient } from '../api'

const file = (name) => new File(['x'], name, { type: 'image/tiff' })

function choose(name) {
  fireEvent.change(screen.getByLabelText(/upload sar/i), { target: { files: [file(name)] } })
  fireEvent.click(screen.getByLabelText(/this is a sentinel-1 radar image/i))
}

describe('channel order of a two-channel file', () => {
  it('sends the chosen order, and nothing when it is read from the file', async () => {
    const post = vi.spyOn(apiClient, 'post').mockResolvedValue({ data: {} })
    await api.uploadSatelliteImage(file('a.tif'), { channelOrder: 'VH,VV' })
    await api.uploadSatelliteImage(file('a.tif'))
    expect(post.mock.calls[0][2].params.channel_order).toBe('VH,VV')
    expect(post.mock.calls[1][2].params).not.toHaveProperty('channel_order')
    post.mockRestore()
  })

  it('passes the choice on, and forgets it when another file is picked', async () => {
    const onSubmit = vi.fn(() => Promise.resolve())
    render(<UploadSatelliteModal onClose={() => {}} onSubmit={onSubmit} />)
    const order = screen.getByLabelText(/channel order/i)
    choose('a.tif')
    fireEvent.change(order, { target: { value: 'VV,VH' } })
    fireEvent.click(screen.getByText('Upload & run'))
    await waitFor(() => expect(onSubmit.mock.calls[0][1].channelOrder).toBe('VV,VH'))
    await waitFor(() => expect(screen.getByText('Upload & run')).toBeEnabled())
    choose('b.tif')
    expect(order).toHaveValue('')
  })
})
