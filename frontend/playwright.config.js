import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { defineConfig } from '@playwright/test'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const REPO_ROOT = path.resolve(__dirname, '..')
const winPython = path.join(REPO_ROOT, 'backend', '.venv', 'Scripts', 'python.exe')
const pythonBin = process.env.E2E_PYTHON || (fs.existsSync(winPython) ? winPython : 'python')

function resolveChromiumChannel() {
  if (process.env.CI) return undefined
  if (fs.existsSync('C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe')) return 'chrome'
  if (fs.existsSync('C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe')) return 'msedge'
  return undefined
}

const channel = resolveChromiumChannel()

export default defineConfig({
  testDir: './e2e',
  timeout: 60_000,
  retries: process.env.CI ? 1 : 0,
  fullyParallel: false,
  workers: 1,
  reporter: [['list']],
  use: {
    baseURL: 'http://127.0.0.1:14173',
    trace: 'on-first-retry',
    headless: true,
    ...(channel ? { channel } : {}),
  },
  webServer: [
    {
      command: `"${pythonBin}" "${path.join(REPO_ROOT, 'scripts', 'run_e2e_backend.py')}"`,
      url: 'http://127.0.0.1:18001/health',
      reuseExistingServer: false,
      timeout: 60_000,
      cwd: REPO_ROOT,
    },
    {
      command: 'npm run dev -- --host 127.0.0.1 --port 14173 --strictPort',
      url: 'http://127.0.0.1:14173/',
      reuseExistingServer: false,
      timeout: 60_000,
      cwd: __dirname,
      env: {
        ...process.env,
        VITE_DEV_PROXY_TARGET: 'http://127.0.0.1:18001',
      },
    },
  ],
})
