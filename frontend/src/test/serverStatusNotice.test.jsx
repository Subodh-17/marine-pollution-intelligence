import { act, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import api from '../api'
import ServerStatusNotice from '../components/ServerStatusNotice'
import { WAKE_BACKOFF_SCHEDULE_MS } from '../components/serverStatusConstants'

beforeEach(() => vi.useFakeTimers())
afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
})

const settle = (ms = 0) => act(() => vi.advanceTimersByTimeAsync(ms))
const asleep = () => Promise.reject(Object.assign(new Error('Network Error'), { code: 'ERR_NETWORK' }))

it('shows nothing when health and readiness succeed, or when a non-wake HTTP error is returned', async () => {
  const health = vi.spyOn(api, 'health').mockResolvedValue({ status: 'ok' })
  const ready = vi.spyOn(api, 'ready').mockResolvedValue({ status: 'ready' })
  const { container, rerender } = render(<ServerStatusNotice recheckOn="a" />)
  await settle()
  expect(container).toBeEmptyDOMElement()
  expect(ready).toHaveBeenCalledTimes(1)

  health.mockRejectedValue({ response: { status: 500 } })
  rerender(<ServerStatusNotice recheckOn="b" />)
  await settle()
  expect(health).toHaveBeenCalledTimes(2)
  expect(container).toBeEmptyDOMElement()
})

it('automatically retries a sleeping server with bounded backoff and calls onReady when recovered', async () => {
  const health = vi.spyOn(api, 'health').mockImplementationOnce(asleep).mockResolvedValueOnce({ status: 'ok' })
  const ready = vi.spyOn(api, 'ready').mockResolvedValue({ status: 'ready' })
  const onReady = vi.fn()

  render(<ServerStatusNotice onReady={onReady} />)
  await settle()

  expect(screen.getByRole('status')).toHaveTextContent(/waking up \(attempt 1\//i)
  expect(screen.getByRole('link', { name: 'Open health page' })).toHaveAttribute('href', api.healthUrl)

  await settle(WAKE_BACKOFF_SCHEDULE_MS[0] + 100)
  expect(health).toHaveBeenCalledTimes(2)
  expect(ready).toHaveBeenCalledTimes(1)
  expect(onReady).toHaveBeenCalledTimes(1)
  expect(screen.queryByRole('status')).not.toBeInTheDocument()
  expect(screen.queryByRole('alert')).not.toBeInTheDocument()
})

it('keeps trying longer than the slowest measured start (105 s), but not for ever', () => {
  const total = WAKE_BACKOFF_SCHEDULE_MS.reduce((a, b) => a + b, 0)
  expect(total).toBeGreaterThanOrEqual(150000)
  expect(total).toBeLessThanOrEqual(240000)
})

it('stops retrying after bounded attempts and provides manual retry and wake link', async () => {
  const health = vi.spyOn(api, 'health').mockImplementation(asleep)
  vi.spyOn(api, 'ready').mockResolvedValue({ status: 'ready' })

  render(<ServerStatusNotice />)
  for (let i = 0; i < WAKE_BACKOFF_SCHEDULE_MS.length + 1; i++) {
    await settle(20000)
  }

  expect(health).toHaveBeenCalledTimes(WAKE_BACKOFF_SCHEDULE_MS.length + 1)
  expect(screen.getByRole('alert')).toHaveTextContent(/temporarily unavailable/i)
  expect(screen.getByRole('link', { name: 'Wake the server' })).toHaveAttribute('href', api.healthUrl)
  expect(api.healthUrl).toMatch(/\/health$/)

  fireEvent.click(screen.getByRole('button', { name: 'Retry connection' }))
  await settle()
  expect(screen.getByRole('status')).toHaveTextContent(/waking up/i)

  health.mockResolvedValue({ status: 'ok' })
  fireEvent.focus(window)
  await settle(20000)
  expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  expect(screen.queryByRole('status')).not.toBeInTheDocument()
})

it('reports degraded readiness honestly when /ready returns 503', async () => {
  vi.spyOn(api, 'health').mockResolvedValue({ status: 'ok' })
  vi.spyOn(api, 'ready').mockRejectedValue({ response: { status: 503 } })

  render(<ServerStatusNotice />)
  await settle()

  expect(screen.getByRole('alert')).toHaveTextContent(/readiness checks are currently unavailable/i)
  expect(screen.getByRole('button', { name: 'Check again' })).toBeInTheDocument()
})

it('says the server is starting while the first answer is slow', async () => {
  let answer
  vi.spyOn(api, 'health').mockReturnValue(new Promise(resolve => { answer = resolve }))
  vi.spyOn(api, 'ready').mockResolvedValue({ status: 'ready' })

  render(<ServerStatusNotice />)
  await settle(3000)
  expect(screen.queryByRole('status')).not.toBeInTheDocument()
  await settle(1500)
  expect(screen.getByRole('status')).toHaveTextContent('starting')
  answer({ status: 'ok' })
  await settle()
  expect(screen.queryByRole('status')).not.toBeInTheDocument()
})
