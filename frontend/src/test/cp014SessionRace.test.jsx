import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, waitFor, cleanup, fireEvent } from '@testing-library/react'
import React from 'react'
import fixture from './fixtures/investigation.json'
import SatelliteTab from '../components/tabs/SatelliteTab'
import ReportTab from '../components/tabs/ReportTab'
import api, { apiClient } from '../api'
import { ThemeProvider } from '../lib/theme'
import { clearAuthSession, getAuthGeneration, getAuthToken, setAuthSession, subscribeAuthRequired } from '../lib/auth'
import App from '../App'

const urlInvestigation = {
  ...fixture,
  id: 'cp014-stale-401-inv',
  satellite: {
    ...fixture.satellite,
    original_image: '/api/spill/cp014-stale-401-inv/imagery/original',
    processed_image: '/api/spill/cp014-stale-401-inv/imagery/processed',
    detection_overlay: '/api/spill/cp014-stale-401-inv/imagery/overlay',
  },
}

describe('CP-01.4 Phase 5 — Stale Session 401 Protection & In-Flight Logout Guards', () => {
  let blobSeq = 0
  let origCreateObjectURL
  let origRevokeObjectURL

  beforeEach(() => {
    blobSeq = 0
    window.localStorage.clear()
    window.sessionStorage.clear()
    clearAuthSession()
    origCreateObjectURL = URL.createObjectURL
    origRevokeObjectURL = URL.revokeObjectURL
    URL.createObjectURL = vi.fn(() => `blob:cp014-${++blobSeq}`)
    URL.revokeObjectURL = vi.fn()
  })

  afterEach(() => {
    cleanup()
    clearAuthSession()
    window.localStorage.clear()
    window.sessionStorage.clear()
    URL.createObjectURL = origCreateObjectURL
    URL.revokeObjectURL = origRevokeObjectURL
    vi.restoreAllMocks()
  })

  it('F-07: late 401 from token-A request NEVER invalidates newly logged-in token-B session (Axios)', async () => {
    setAuthSession('token-A', 'alice')
    const expiredEvents = vi.fn()
    const unsub = subscribeAuthRequired(expiredEvents)
    const origAdapter = apiClient.defaults.adapter

    let releaseOldRequest
    let markOldRequestInFlight
    const oldRequestGate = new Promise((resolve) => {
      releaseOldRequest = resolve
    })
    const oldRequestInFlight = new Promise((resolve) => {
      markOldRequestInFlight = resolve
    })

    apiClient.defaults.adapter = async (config) => {
      if (config.url === '/spill/slow-old-A') {
        expect(config.headers?.Authorization).toBe('Bearer token-A')
        markOldRequestInFlight()
        await oldRequestGate
        const err = new Error('Stale 401 from token-A')
        err.config = config
        err.response = { status: 401, data: { detail: 'Expired token-A' }, config }
        throw err
      }
      if (config.url === '/spill/fail-token-B') {
        expect(config.headers?.Authorization).toBe('Bearer token-B')
        const err = new Error('Genuine 401 for token-B')
        err.config = config
        err.response = { status: 401, data: { detail: 'Revoked token-B' }, config }
        throw err
      }
      return { data: { status: 'ok' }, status: 200, statusText: 'OK', headers: {}, config }
    }

    try {
      // 1. Start slow request while signed in with token-A and wait until it is actually dispatched with token-A
      const stalePromise = api.getInvestigation('slow-old-A')
      await oldRequestInFlight

      // 2. Log out and sign in with token-B BEFORE stalePromise rejects
      clearAuthSession({ requireAuth: false })
      setAuthSession('token-B', 'alice')
      const genB = getAuthGeneration()

      // 3. Delayed 401 arrives for old token-A request
      releaseOldRequest()
      await expect(stalePromise).rejects.toThrow()

      // Token-B session and generation MUST remain intact; zero auth-required firing!
      expect(getAuthToken()).toBe('token-B')
      expect(getAuthGeneration()).toBe(genB)
      expect(expiredEvents).not.toHaveBeenCalled()

      // 4. Genuine 401 for current token-B still clears session and triggers login prompt
      await expect(api.getInvestigation('fail-token-B')).rejects.toThrow()
      expect(getAuthToken()).toBeNull()
      expect(expiredEvents).toHaveBeenCalledTimes(1)
    } finally {
      unsub()
      apiClient.defaults.adapter = origAdapter
    }
  })

  it('F-07: late 401 from token-A in useAuthenticatedMedia does not wipe newer token-B imagery', async () => {
    setAuthSession('token-A-media', 'alice')
    const expiredEvents = vi.fn()
    const unsub = subscribeAuthRequired(expiredEvents)

    let resolveTokenAFetch
    const tokenAFetchPromise = new Promise((resolve) => {
      resolveTokenAFetch = resolve
    })

    vi.spyOn(globalThis, 'fetch').mockImplementation((_url, init) => {
      const authHdr = init?.headers?.Authorization || ''
      if (authHdr === 'Bearer token-A-media') {
        return tokenAFetchPromise
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        blob: () => Promise.resolve(new Blob(['png'], { type: 'image/png' })),
      })
    })

    render(<SatelliteTab investigation={urlInvestigation} />)
    // Switch to token-B while token-A fetch is still pending
    clearAuthSession({ requireAuth: false })
    setAuthSession('token-B-media', 'alice')

    // Now delayed 401 resolves for old token-A fetch
    resolveTokenAFetch({ ok: false, status: 401 })

    await waitFor(() => {
      expect(screen.getByAltText('Original SAR scene').getAttribute('src')).toMatch(/^blob:cp014-/)
      expect(screen.getByAltText('Despeckled, normalized SAR scene').getAttribute('src')).toMatch(/^blob:cp014-/)
      expect(screen.getByAltText('Detected slick overlay').getAttribute('src')).toMatch(/^blob:cp014-/)
    })
    expect(getAuthToken()).toBe('token-B-media')
    expect(expiredEvents).not.toHaveBeenCalled()
    unsub()
  })

  it('F-11: Logout cancels in-flight runDemo state resurrection & ReportTab decodes JSON Blob errors', async () => {
    setAuthSession('live-tok', 'alice')
    let resolveDemo
    vi.spyOn(api, 'runInvestigation').mockImplementation(
      () => new Promise((resolve) => { resolveDemo = resolve }),
    )
    vi.spyOn(api, 'logout').mockImplementation(() => {})

    render(
      <ThemeProvider>
        <App />
      </ThemeProvider>,
    )

    fireEvent.click(screen.getAllByText(/RUN ANALYSIS/)[0])
    fireEvent.click(screen.getByTestId('logout-btn'))
    resolveDemo({ ...urlInvestigation, id: 'resurrected-id' })

    await waitFor(() => {
      expect(getAuthToken()).toBeNull()
      expect(screen.queryByText(/resurrected-id/)).toBeNull()
      expect(window.sessionStorage.getItem('mpi_active_investigation_id')).toBeNull()
    })

    cleanup()

    vi.spyOn(api, 'getReportMarkdown').mockResolvedValue('# Ready')
    vi.spyOn(api, 'downloadReportPdf').mockRejectedValue({
      message: 'Request failed with status code 404',
      response: {
        data: new Blob([JSON.stringify({ detail: 'Report artifact missing on server' })], { type: 'application/json' }),
      },
    })
    render(<ReportTab investigation={urlInvestigation} />)
    fireEvent.click(screen.getByRole('button', { name: 'Download PDF' }))
    await waitFor(() => {
      expect(screen.getByText(/Report artifact missing on server/)).toBeInTheDocument()
    })
  })
})
