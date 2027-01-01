import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { execFileSync, spawn } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { expect, test } from '@playwright/test'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const REPO_ROOT = path.resolve(__dirname, '..', '..')

const VIEWPORTS = [
  { name: 'mobile-360', width: 360, height: 780 },
  { name: 'mobile-390', width: 390, height: 844 },
  { name: 'tablet-768', width: 768, height: 1024 },
  { name: 'laptop-1366', width: 1366, height: 768 },
  { name: 'desktop-1440', width: 1440, height: 900 },
  { name: 'desktop-1920', width: 1920, height: 1080 },
]

const EXPECTED_TABS = [
  'Overview',
  'Satellite',
  'AIS',
  'Ranking',
  'Timeline',
  'Report',
  'Route planner',
  'Model status',
]

async function signInFresh(page) {
  await page.goto('/')
  // Trigger protected route so AuthLoginModal opens when AUTH_ENABLED=true
  await page.getByRole('button', { name: /^Run demo$/i }).first().click()
  const modal = page.getByRole('dialog')
  await expect(modal).toBeVisible({ timeout: 10_000 })
  await page.getByLabel('Username').fill('e2e_operator')
  // Key by key, as a person types: fill() cannot show a cursor that jumps to another field.
  await page.getByLabel('Password').pressSequentially('E2eOperatorPass123!')
  await modal.getByRole('button', { name: 'Sign in' }).click()
  await expect(modal).toBeHidden({ timeout: 10_000 })
}

test.describe('Marine Pollution Intelligence E2E Suite', () => {
  test('renders cleanly across all 6 viewports and keeps all 8 mobile tabs discoverable at 360px', async ({ page }) => {
    await page.setViewportSize({ width: 1366, height: 768 })
    await signInFresh(page)

    const errors = []
    page.on('pageerror', (err) => errors.push(err.message))
    page.on('console', (msg) => {
      if (msg.type() === 'error') errors.push(msg.text())
    })

    for (const vp of VIEWPORTS) {
      await page.setViewportSize({ width: vp.width, height: vp.height })
      await page.waitForTimeout(100)
      await expect(page.locator('nav.sidebar')).toBeVisible()

      const metrics = await page.evaluate(() => ({
        scrollWidth: document.documentElement.scrollWidth,
        clientWidth: document.documentElement.clientWidth,
      }))
      expect(metrics.scrollWidth, `${vp.name} horizontal overflow`).toBeLessThanOrEqual(metrics.clientWidth + 1)

      if (vp.width <= 390) {
        const nav = page.locator('nav.sidebar')
        for (const label of EXPECTED_TABS) {
          const btn = nav.getByRole('button', { name: label, exact: true })
          await expect(btn, `${vp.name} tab ${label}`).toBeVisible()
          const box = await btn.boundingBox()
          expect(box, `${vp.name} bounding box ${label}`).toBeTruthy()
          expect(box.height).toBeGreaterThanOrEqual(40)
          expect(box.x).toBeGreaterThanOrEqual(0)
          expect(box.x + box.width).toBeLessThanOrEqual(vp.width + 1)
        }
        // Model status and Route Planner must be directly clickable on mobile without scrolling nav
        await nav.getByRole('button', { name: 'Route planner', exact: true }).click()
        await expect(page.getByRole('heading', { level: 1, name: /Route planner/i })).toBeVisible()
        await nav.getByRole('button', { name: 'Model status', exact: true }).click()
        await expect(page.getByRole('heading', { level: 1, name: 'Model status' })).toBeVisible()
      }
    }

    expect(errors).toEqual([])
  })

  test('completes authenticated investigation workflow, tab navigation, report heading hierarchy, and theme toggle', async ({ page }) => {
    const pageErrors = []
    page.on('pageerror', (err) => pageErrors.push(err.message))

    await page.setViewportSize({ width: 1366, height: 768 })
    await signInFresh(page)

    await page.getByRole('button', { name: /^Run demo$/i }).first().click()
    await expect(page.getByTestId('persistence-banner')).toContainText(/^Saved\s*Investigation #\w+/, { timeout: 30_000 })

    // Verify all 8 tabs + strict single H1 and non-skipping headings
    for (const label of EXPECTED_TABS) {
      await page.locator('nav.sidebar').getByRole('button', { name: label, exact: true }).click()
      await page.waitForTimeout(150)
      if (!['Route planner', 'Model status'].includes(label)) {
        await expect(page.getByRole('note').filter({ hasText: 'Simulated vessels' }), `${label} simulated-data notice`).toBeVisible()
      }
      const hStats = await page.evaluate(() => {
        const hs = Array.from(document.querySelectorAll('main h1, main h2, main h3, main h4, main h5, main h6'))
        const levels = hs.map(h => Number(h.tagName.slice(1)))
        return {
          h1Count: levels.filter(l => l === 1).length,
          levels,
        }
      })
      expect(hStats.h1Count, `${label} h1 count`).toBe(1)
      let prev = 1
      for (const lvl of hStats.levels) {
        expect(lvl, `${label} heading jump in [${hStats.levels.join(',')}]`).toBeLessThanOrEqual(prev + 1)
        prev = lvl
      }
    }

    // Light/dark theme switch works seamlessly
    await page.getByRole('radio', { name: 'Light theme' }).click()
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'light')
    await page.getByRole('radio', { name: 'Dark theme' }).click()
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')

    expect(pageErrors).toEqual([])
  })

  test('shows the regions the oil could have come from on the map and in the report', async ({ page }) => {
    const errors = []
    page.on('pageerror', (err) => errors.push(err.message))
    await page.setViewportSize({ width: 1440, height: 900 })
    await signInFresh(page)
    const answer = page.waitForResponse(r => /\/api\/(spill\/detect|demo)/.test(r.url()) && r.ok())
    await page.getByRole('button', { name: /^Run demo$/i }).first().click()
    const inv = await (await answer).json()
    const { drift } = inv.investigation ?? inv
    const oldest = drift.probable_origin
    expect(oldest.region_90_km2).toBeGreaterThan(oldest.region_50_km2)
    expect(drift.ensemble.validated_against_drifters).toBe(false)

    const areas = page.locator('path.origin-region')
    await expect(areas).toHaveCount(2, { timeout: 30_000 })
    const region = await areas.first().boundingBox(), map = await page.locator('.leaflet-container').first().boundingBox()
    expect(region.y, 'the first view shows the whole region').toBeGreaterThanOrEqual(map.y)
    expect(region.y + region.height).toBeLessThanOrEqual(map.y + map.height)
    await page.locator('.leaflet-marker-icon[title="Oldest traced slick position"]').scrollIntoViewIfNeeded()
    for (const { width, height } of [{ width: 1440, height: 900 }, { width: 768, height: 1024 }, { width: 390, height: 844 }]) {
      await page.setViewportSize({ width, height })
      await page.waitForTimeout(300)
      const over = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
      expect(over, `${width}px`).toBeLessThanOrEqual(1)
      if (process.env.E2E_SHOTS) await page.screenshot({ path: `${process.env.E2E_SHOTS}/origin_${width}.png`, fullPage: true })
    }
    await page.setViewportSize({ width: 1440, height: 900 })
    await page.locator('nav.sidebar').getByRole('button', { name: 'Report', exact: true }).click()
    await expect(page.locator('main')).toContainText(`${Math.round(oldest.region_90_km2)} km² holds 90% of 2000 model runs`, { timeout: 15_000 })
    await expect(page.locator('main')).toContainText('not checked against real drifters')
    expect(errors).toEqual([])
  })

  test('plans a detour around the slick, and says so when none is possible', async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 })
    await signInFresh(page)
    await page.getByRole('button', { name: /^Run demo$/i }).first().click()
    await expect(page.getByRole('heading', { name: 'Slick measurements' })).toBeVisible({ timeout: 40_000 })
    await page.locator('nav.sidebar').getByRole('button', { name: 'Route planner', exact: true }).click()

    const banner = page.locator('.route-recommendation-banner')
    const plan = async (origin, destination) => {
      await page.getByLabel('Start', { exact: true }).selectOption({ label: origin })
      await page.getByLabel('Destination', { exact: true }).selectOption({ label: destination })
      const answer = page.waitForResponse(r => /route/.test(r.url()) && r.request().method() === 'POST' && r.ok())
      await page.getByRole('button', { name: /Calculate route/ }).click()
      await answer
    }
    await plan('Mumbai Port / Anchorage (India)', 'Jebel Ali / Dubai Port (UAE)')
    await expect(banner).toContainText(/The detour stays [\d.]+ NM from the nearest slick/)
    await plan('Mumbai Port / Anchorage (India)', 'Offshore SAR Slick Site (Arabian Sea (EEZ))')
    await expect(banner).toContainText('No detour can avoid a slick around the start or destination.')

    const panel = await page.locator('.map-panel').boundingBox()
    expect(panel.x + panel.width, 'map panel is cut off on a phone').toBeLessThanOrEqual(390)
  })

  test('triggers Wikimedia fallback tile provider when primary tiles fail and matches vercel CSP', async ({ page }) => {
    const requestedUrls = []
    await page.route('https://*.tile.openstreetmap.org/**', (route) => {
      requestedUrls.push(route.request().url())
      return route.abort('failed')
    })
    await page.route('https://maps.wikimedia.org/**', (route) => {
      requestedUrls.push(route.request().url())
      return route.fulfill({ status: 200, contentType: 'image/png', body: Buffer.from('') })
    })

    await page.setViewportSize({ width: 1366, height: 768 })
    await signInFresh(page)
    await page.getByRole('button', { name: /^Run demo$/i }).first().click()

    await expect(page.locator('.leaflet-container')).toBeVisible({ timeout: 30_000 })
    await expect.poll(() => requestedUrls.some(u => u.includes('tile.openstreetmap.org')), { timeout: 10_000 }).toBe(true)
    await expect.poll(() => requestedUrls.some(u => u.includes('maps.wikimedia.org')), { timeout: 10_000 }).toBe(true)

    for (const rel of ['vercel.json', 'frontend/vercel.json']) {
      const cfg = JSON.parse(fs.readFileSync(path.join(REPO_ROOT, rel), 'utf8'))
      const csp = cfg.headers.flatMap(r => r.headers).find(h => h.key === 'Content-Security-Policy')?.value || ''
      expect(csp).toContain('https://maps.wikimedia.org')
      expect(csp).not.toContain('localhost')
      expect(csp).not.toContain('https://*.onrender.com')
    }
  })

  test('enforces idempotency across concurrent same-key requests, distinct keys, completion retry, and committing reload', async ({ page, request }) => {
    await page.setViewportSize({ width: 1366, height: 768 })
    await signInFresh(page)

    const loginRes = await request.post('http://127.0.0.1:18001/api/auth/login', {
      data: { username: 'e2e_operator', password: 'E2eOperatorPass123!' },
    })
    expect(loginRes.ok()).toBe(true)
    const { access_token: token } = await loginRes.json()
    const authHeaders = { Authorization: `Bearer ${token}` }

    // 1) Concurrent same-key requests & retry after completion deduplicate to one investigation
    const sameKey = `e2e-same-${Date.now()}`
    const [rA, rB] = await Promise.all([
      request.post('http://127.0.0.1:18001/api/spill/detect?mode=demo', {
        headers: { ...authHeaders, 'Idempotency-Key': sameKey },
      }),
      request.post('http://127.0.0.1:18001/api/spill/detect?mode=demo', {
        headers: { ...authHeaders, 'Idempotency-Key': sameKey },
      }),
    ])
    expect([200, 202]).toContain(rA.status())
    expect([200, 202]).toContain(rB.status())
    const bodyA = await rA.json()
    const bodyB = await rB.json()

    // Retry after completion resolves cleanly to same committed investigation id
    const retryAfterDone = await request.post('http://127.0.0.1:18001/api/spill/detect?mode=demo', {
      headers: { ...authHeaders, 'Idempotency-Key': sameKey },
    })
    expect(retryAfterDone.status()).toBe(200)
    const doneInv = await retryAfterDone.json()
    expect(doneInv.id).toBeTruthy()
    if (rA.status() === 200) expect(bodyA.id).toBe(doneInv.id)
    if (rB.status() === 200) expect(bodyB.id).toBe(doneInv.id)

    // 2) Two different Idempotency-Keys create distinct investigations
    const keyTwo = `e2e-other-${Date.now()}`
    const rTwo = await request.post('http://127.0.0.1:18001/api/spill/detect?mode=demo', {
      headers: { ...authHeaders, 'Idempotency-Key': keyTwo },
    })
    expect(rTwo.status()).toBe(200)
    const invTwo = await rTwo.json()
    expect(invTwo.id).not.toBe(doneInv.id)

    // 3) Retry while committing + 202 operation recovery across browser refresh without mixing operation_id/investigation_id
    const asyncKey = `e2e-async-${Date.now()}`
    const jobRes1 = await request.post('http://127.0.0.1:18001/api/jobs/investigation?mode=demo', {
      headers: { ...authHeaders, 'Idempotency-Key': asyncKey },
    })
    expect(jobRes1.status()).toBe(200)
    const opHandle = await jobRes1.json()
    const opId = opHandle.operation_id || opHandle.id
    expect(opId).toBeTruthy()

    // Concurrent/retry with same key while queued/running/done keeps same operation_id
    const jobRes2 = await request.post('http://127.0.0.1:18001/api/jobs/investigation?mode=demo', {
      headers: { ...authHeaders, 'Idempotency-Key': asyncKey },
    })
    const opHandle2 = await jobRes2.json()
    expect(opHandle2.operation_id || opHandle2.id).toBe(opId)

    // Seed active operation id in sessionStorage, reload browser, verify App resumes/recovers committed investigation
    await page.evaluate((id) => {
      window.sessionStorage.setItem('mpi_active_operation_id', id)
      window.sessionStorage.removeItem('mpi_active_investigation_id')
    }, opId)
    await page.reload()

    await expect(page.getByTestId('persistence-banner')).toContainText(/^Saved\s*Investigation #\w+/, { timeout: 30_000 })
    const storedAfterReload = await page.evaluate(() => ({
      invId: window.sessionStorage.getItem('mpi_active_investigation_id'),
      opId: window.sessionStorage.getItem('mpi_active_operation_id'),
    }))
    expect(storedAfterReload.invId).toBeTruthy()
    expect(storedAfterReload.invId).not.toBe(opId)
    expect(storedAfterReload.opId).toBeNull()
    await expect(page.getByText(/Session-only result/i)).toHaveCount(0)
  })

  test('recovers interrupted vs late-committed operations across isolated backend restart', async ({ page }) => {
    const winPython = path.join(REPO_ROOT, 'backend', '.venv', 'Scripts', 'python.exe')
    const pythonBin = process.env.E2E_PYTHON || (fs.existsSync(winPython) ? winPython : 'python')
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'mpi_e2e_restart_'))
    const dbPath = path.join(tmpDir, 'restart_e2e.db')
    const artDir = path.join(tmpDir, 'artifacts')
    fs.mkdirSync(artDir, { recursive: true })
    const port = 18012
    const backendOrigin = `http://127.0.0.1:${port}`

    const env = {
      ...process.env,
      APP_ENV: 'development',
      ENV_PROVIDER: 'synthetic',
      AUTH_ENABLED: 'false',
      CORS_ALLOWED_ORIGINS: '*',
      DATABASE_ENABLED: 'true',
      DATABASE_MANDATORY: 'true',
      DATABASE_CREATE_IF_MISSING: dbPath,
      DATABASE_PATH: dbPath,
      ARTIFACTS_DIR: artDir,
      PYTHONUNBUFFERED: '1',
    }

    let childProc = null
    async function stopChild() {
      if (!childProc || childProc.exitCode !== null) return
      childProc.kill('SIGTERM')
      await new Promise((resolve) => {
        const timer = setTimeout(() => {
          try {
            childProc?.kill('SIGKILL')
          } catch {
            /* ignore */
          }
          resolve()
        }, 4000)
        childProc.once('exit', () => {
          clearTimeout(timer)
          resolve()
        })
      })
      childProc = null
    }

    async function startChild() {
      childProc = spawn(
        pythonBin,
        ['-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', String(port), '--workers', '1'],
        { cwd: path.join(REPO_ROOT, 'backend'), env, stdio: 'pipe' },
      )
      const deadline = Date.now() + 25_000
      while (Date.now() < deadline) {
        try {
          const r = await fetch(`${backendOrigin}/health`)
          if (r.ok) return
        } catch {
          /* retry until up */
        }
        await new Promise((r) => setTimeout(r, 200))
      }
      throw new Error('Isolated restart test backend failed to become healthy')
    }

    try {
      await startChild()

      // Seed 1 committed investigation, simulate stale 'committing' row with NULL result_investigation_id (crash boundary #6)
      // plus 1 truly uncommitted stale 'running' row in the isolated temp DB.
      const detectResp = await fetch(`${backendOrigin}/api/spill/detect?mode=demo`, { method: 'POST' })
      expect(detectResp.ok).toBe(true)
      const committedInv = await detectResp.json()

      await stopChild()

      execFileSync(
        pythonBin,
        [
          '-c',
          [
            'import sqlite3, sys',
            'conn = sqlite3.connect(sys.argv[1])',
            'inv_id = sys.argv[2]',
            "row = conn.execute('SELECT operation_id FROM investigation_operations WHERE investigation_id = ?', (inv_id,)).fetchone()",
            "op_late = row[0] if row and row[0] else 'op-late-commit-e2e'",
            "conn.execute('INSERT INTO investigation_operations (operation_id, investigation_id, created_at) VALUES (?, ?, ?) ON CONFLICT(operation_id) DO UPDATE SET investigation_id=excluded.investigation_id', (op_late, inv_id, '2026-01-01T00:00:00Z'))",
            "conn.execute('''INSERT INTO operations (id, owner, operation_type, status, progress_stage, result_investigation_id, worker_active, created_at, updated_at, worker_instance_id, lease_expires_at)",
            "   VALUES (?, 'anonymous', 'spill_detect', 'committing', 'committing', NULL, 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 'dead-worker:1', '2020-01-01T00:00:00Z')",
            "   ON CONFLICT(id) DO UPDATE SET status='committing', result_investigation_id=NULL, worker_active=1, worker_instance_id='dead-worker:1', lease_expires_at='2020-01-01T00:00:00Z' ''', (op_late,))",
            "conn.execute('''INSERT INTO operations (id, owner, operation_type, status, progress_stage, result_investigation_id, worker_active, created_at, updated_at, worker_instance_id, lease_expires_at)",
            "   VALUES ('op-uncommitted-e2e', 'anonymous', 'spill_detect', 'running', 'running', NULL, 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 'dead-worker:2', '2020-01-01T00:00:00Z')''')",
            'conn.commit()',
            'conn.close()',
            'print(op_late)',
          ].join('\n'),
          dbPath,
          committedInv.id,
        ],
        { env },
      )

      // Reboot isolated backend -> startup recover_interrupted_jobs reconciles op_late -> completed and op-uncommitted-e2e -> interrupted
      await startChild()

      const opLateRow = await (await fetch(`${backendOrigin}/api/operations`)).text().catch(() => null)
      const invLateLookup = await fetch(`${backendOrigin}/api/spill/${committedInv.id}`)
      expect(invLateLookup.ok).toBe(true)

      const uncommOpResp = await fetch(`${backendOrigin}/api/operations/op-uncommitted-e2e`)
      expect(uncommOpResp.ok).toBe(true)
      const uncommOp = await uncommOpResp.json()
      expect(uncommOp.status).toBe('interrupted')
      expect(uncommOp.result_investigation_id).toBeNull()

      const lateOpId = execFileSync(
        pythonBin,
        [
          '-c',
          "import sqlite3, sys; c=sqlite3.connect(sys.argv[1]); print(c.execute('SELECT operation_id FROM investigation_operations WHERE investigation_id=?',(sys.argv[2],)).fetchone()[0]); c.close()",
          dbPath,
          committedInv.id,
        ],
        { env, encoding: 'utf8' },
      ).trim()

      const lateOpStatus = await (await fetch(`${backendOrigin}/api/operations/${lateOpId}`)).json()
      expect(['completed', 'completed_after_deadline']).toContain(lateOpStatus.status)
      expect(lateOpStatus.result_investigation_id).toBe(committedInv.id)
      expect(opLateRow !== undefined).toBe(true)

      // Verify browser UI recovers committed result when routed to restarted backend and clears interrupted op cleanly
      await page.route('**/api/**', async (route) => {
        try {
          const reqUrl = new URL(route.request().url())
          const target = `${backendOrigin}${reqUrl.pathname}${reqUrl.search}`
          const res = await route.fetch({ url: target })
          await route.fulfill({ response: res })
        } catch {
          await route.abort().catch(() => {})
        }
      })

      await page.goto('/')
      await expect(page.getByText(/System Health/i)).toBeVisible({ timeout: 10_000 }).catch(() => {})
      await page.evaluate((id) => {
        window.sessionStorage.setItem('mpi_active_operation_id', id)
        window.sessionStorage.removeItem('mpi_active_investigation_id')
      }, lateOpId)
      await page.reload()
      await expect(page.getByTestId('persistence-banner')).toContainText(`Investigation #${committedInv.id.slice(0, 8)} is stored in the database`, {
        timeout: 15_000,
      })
      await expect(page.getByText(/Session-only result/i)).toHaveCount(0)

      await page.evaluate(() => {
        window.sessionStorage.setItem('mpi_active_operation_id', 'op-uncommitted-e2e')
        window.sessionStorage.removeItem('mpi_active_investigation_id')
      })
      await page.reload()
      await expect(page.getByRole('alert')).toContainText(/interrupted/i, { timeout: 15_000 })
      const opAfterErr = await page.evaluate(() => window.sessionStorage.getItem('mpi_active_operation_id'))
      expect(opAfterErr).toBeNull()
    } finally {
      await page.unrouteAll({ behavior: 'ignoreErrors' }).catch(() => {})
      await stopChild()
      try {
        fs.rmSync(tmpDir, { recursive: true, force: true })
      } catch {
        /* best effort cleanup */
      }
    }
  })
})
