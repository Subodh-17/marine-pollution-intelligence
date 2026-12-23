import { act, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import api from '../api'
import ServerStatusNotice from '../components/ServerStatusNotice'

beforeEach(() => vi.useFakeTimers())
afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
})
const settle = (ms = 0) => act(() => vi.advanceTimersByTimeAsync(ms))
const asleep = () => Promise.reject(Object.assign(new Error('Network Error'), { code: 'ERR_NETWORK' }))

it('shows nothing when the server answers, even with an error status', async () => {
  const health = vi.spyOn(api, 'health').mockResolvedValue({ status: 'ok' })
  const { container, rerender } = render(<ServerStatusNotice recheckOn="a" />)
  await settle()
  expect(container).toBeEmptyDOMElement()
  health.mockRejectedValue({ response: { status: 503 } })
  rerender(<ServerStatusNotice recheckOn="b" />)
  await settle()
  expect(health).toHaveBeenCalledTimes(2)
  expect(container).toBeEmptyDOMElement()
})

it('offers a link that wakes a sleeping server, and clears once it answers', async () => {
  const health = vi.spyOn(api, 'health').mockImplementation(asleep)
  render(<ServerStatusNotice />)
  await settle()
  const link = screen.getByRole('link', { name: 'Wake the server' })
  expect(link).toHaveAttribute('href', api.healthUrl)
  expect(api.healthUrl).toMatch(/\/health$/)

  fireEvent.click(screen.getByRole('button', { name: 'Check again' }))
  await settle()
  expect(screen.getByRole('status')).toHaveTextContent('not answering')

  health.mockResolvedValue({ status: 'ok' })
  fireEvent.focus(window) // back from the other tab
  await settle()
  expect(screen.queryByRole('status')).not.toBeInTheDocument()
})

it('says the server is starting while the first answer is slow', async () => {
  let answer
  vi.spyOn(api, 'health').mockReturnValue(new Promise(resolve => { answer = resolve }))
  render(<ServerStatusNotice />)
  await settle(3000)
  expect(screen.queryByRole('status')).not.toBeInTheDocument()
  await settle(1500)
  expect(screen.getByRole('status')).toHaveTextContent('starting')
  answer({ status: 'ok' })
  await settle()
  expect(screen.queryByRole('status')).not.toBeInTheDocument()
})
