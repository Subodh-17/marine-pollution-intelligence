import { afterEach, describe, expect, it, vi } from 'vitest'
import { api, apiClient } from '../api'

const file = (megabytes) => Object.defineProperty(new File(['x'], 'scene.tif'), 'size', { value: megabytes * 1024 * 1024 })

describe('upload size limit', () => {
  afterEach(() => vi.restoreAllMocks())

  it.each(['uploadSatelliteImage', 'uploadAis'])('%s says the limit instead of sending a file that is too large', async (upload) => {
    vi.spyOn(apiClient, 'get').mockResolvedValue({ data: { max_upload_size_mb: 50 } })
    const post = vi.spyOn(apiClient, 'post').mockResolvedValue({ data: {} })
    await expect(api[upload](file(60))).rejects.toMatchObject({ response: { status: 413, data: { detail: expect.stringContaining('50 MB') } } })
    expect(post).not.toHaveBeenCalled()
    await api[upload](file(50))
    expect(post).toHaveBeenCalledTimes(1)
  })

  it('still sends the file when the limit cannot be looked up', async () => {
    vi.spyOn(apiClient, 'get').mockRejectedValue(new Error('offline'))
    const post = vi.spyOn(apiClient, 'post').mockResolvedValue({ data: {} })
    await api.uploadAis(file(60))
    expect(post).toHaveBeenCalledTimes(1)
  })
})
