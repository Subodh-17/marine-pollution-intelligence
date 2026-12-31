import axios from 'axios'
import { isProtectedApiMediaUrl, resolveImageryUrl } from './lib/mediaUrl'
import { clearAuthSession, getAuthGeneration, getAuthToken, notifyAuthRequired, setAuthSession } from './lib/auth'

// Base URL resolution:
// - Local dev (`npm run dev`): relative '/api', proxied by Vite's dev
//   server to the backend (see vite.config.js) - unaffected by anything
//   below, since VITE_API_BASE_URL is normally unset locally.
// - Production build (`npm run build`): the built static files get
//   deployed somewhere (e.g. Vercel) with no Vite dev server and
//   therefore no proxy - a relative '/api' would resolve against the
//   FRONTEND's own origin, not the backend's, and every request would
//   404. VITE_API_BASE_URL must be set at BUILD time (Vite inlines
//   import.meta.env.* values into the bundle - this is not readable or
//   changeable at runtime after the build, it has to be set in the
//   hosting provider's build-time environment variables) to the deployed
//   backend's full origin, e.g. https://your-backend.onrender.com/api.
//   See docs/DEPLOYMENT.md.
// A production build with VITE_API_BASE_URL left unset falls back to the
// same relative '/api' as dev - a deliberate, honest failure mode (a
// same-origin 404 an engineer can diagnose from the Network tab) rather
// than silently defaulting to a localhost URL, which would work during a
// demo on the deploying engineer's own machine and then silently break
// for every actual visitor.
const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || '/api'

// For the two download links that must be plain <a href> browser
// navigations rather than an axios call (see ReportTab.jsx's comment on
// why: the PDF and vessel-CSV endpoints send a real
// `Content-Disposition: attachment` header, so letting the browser
// navigate directly gives a real save-file prompt for free). A plain
// <a href="/api/..."> resolves against the CURRENT PAGE's origin, not
// axios's configured baseURL - harmless in local dev (frontend and
// backend share an origin through the Vite proxy) but a real bug in
// production, where it would silently request
// https://<frontend>.vercel.app/api/... instead of the deployed backend.
// This helper guarantees both call sites resolve exactly the same way
// axios's `client` below does.
function apiUrl(path) {
  return `${API_BASE_URL}${path}`
}

const client = axios.create({ baseURL: API_BASE_URL, timeout: 30000 })
export { client as apiClient }

function _extractBearerToken(headers) {
  if (!headers) return null
  const raw = headers.Authorization || headers.authorization
  if (typeof raw !== 'string') return null
  const m = raw.match(/^Bearer\s+(.+)$/i)
  return m ? m[1].trim() : null
}

client?.interceptors?.request?.use((config) => {
  const token = getAuthToken()
  const authGeneration = getAuthGeneration()
  const rawUrl = String(config?.url || '')
  const isCrossOriginAbsolute =
    /^https?:\/\//i.test(rawUrl) && !isProtectedApiMediaUrl(rawUrl, API_BASE_URL)
  if (token && !isCrossOriginAbsolute) {
    config.headers = config.headers || {}
    if (!config.headers.Authorization && !config.headers.authorization) {
      config.headers.Authorization = `Bearer ${token}`
    }
  }
  config._authToken = isCrossOriginAbsolute ? null : token || null
  config._authGeneration = authGeneration
  return config
})

client?.interceptors?.response?.use(
  (response) => response,
  (error) => {
    const cfg = error?.config || {}
    const reqUrl = String(cfg.url || '')
    const isAuthAttempt = reqUrl.includes('/auth/login') || reqUrl.includes('/auth/register')
    if (error?.response?.status === 401 && !isAuthAttempt) {
      const expected =
        cfg._authGeneration !== undefined
          ? { generation: cfg._authGeneration, token: cfg._authToken ?? null }
          : { token: _extractBearerToken(cfg.headers) }
      notifyAuthRequired('unauthorized', expected)
    }
    return Promise.reject(error)
  },
)

// Dev-only diagnostics: when a request fails, log the exact URL and status
// that failed so a "could not reach backend" error in the UI can be
// traced back to its real cause (proxy misconfiguration, backend down,
// wrong path, etc.) instead of staying opaque. Never runs in production
// builds (import.meta.env.DEV is stripped/false there), and never logs
// request/response bodies, headers, or anything that could carry secrets.
if (import.meta.env.DEV) {
  client.interceptors.response.use(
    (response) => response,
    (error) => {
      const req = error.config || {}
      const fullUrl = `${req.baseURL || ''}${req.url || ''}`
      if (error.response) {
        // Server responded, but with an error status.
        console.error(
          `[api] ${req.method?.toUpperCase() || 'GET'} ${fullUrl} -> HTTP ${error.response.status}`,
        )
      } else if (error.request) {
        // Request was sent but no response came back - this is the
        // network-level failure (e.g. proxy target unreachable) that
        // surfaces to users as "Could not reach the backend".
        console.error(
          `[api] ${req.method?.toUpperCase() || 'GET'} ${fullUrl} -> no response (network error: ${error.message}). ` +
            'Check that the backend is running and that the Vite dev proxy target in vite.config.js is reachable.',
        )
      } else {
        console.error(`[api] request setup failed for ${fullUrl}:`, error.message)
      }
      return Promise.reject(error)
    },
  )
}

function generateIdempotencyKey() {
  if (typeof globalThis !== 'undefined' && globalThis.crypto?.randomUUID) {
    return globalThis.crypto.randomUUID()
  }
  return `op-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
}

// The server stops reading a file that is too large, and browsers then report a lost connection
// instead of its answer. So look up the limit and say it here, before sending anything.
async function refuseTooLarge(...files) {
  const limitMb = await client.get('/config').then(r => r.data?.max_upload_size_mb, () => null)
  const sizeMb = files.reduce((sum, file) => sum + (file?.size || 0), 0) / (1024 * 1024)
  if (!limitMb || sizeMb <= limitMb) return
  const detail = files.filter(Boolean).length > 1
    ? `These files are ${Math.ceil(sizeMb)} MB together. You can upload at most ${limitMb} MB at once.`
    : `This file is ${Math.ceil(sizeMb)} MB. The largest file you can upload is ${limitMb} MB.`
  throw Object.assign(new Error(detail), { response: { status: 413, data: { detail } } })
}

function serverRootUrl(path) {
  const root = API_BASE_URL.replace(/\/api\/?$/, '')
  return `${root}${path}`
}

export const api = {
  generateIdempotencyKey,

  // A sleeping server usually needs about a minute to start.
  health: () => client.get('/health', { timeout: 75000 }).then(r => r.data),

  ready: () => axios.get(serverRootUrl('/ready'), { timeout: 25000 }).then(r => r.data),

  getConfig: () => client.get('/config').then(r => r.data),

  healthUrl: apiUrl('/health'),

  readyUrl: serverRootUrl('/ready'),

  login: async (username, password) => {
    const res = await client.post('/auth/login', { username, password })
    const token = res.data?.access_token
    if (token) setAuthSession(token, username)
    return res.data
  },

  register: async (username, password) => {
    const res = await client.post('/auth/register', { username, password })
    const token = res.data?.access_token
    if (token) setAuthSession(token, username)
    return res.data
  },

  me: () => client.get('/auth/me').then(r => r.data),

  logout: () => clearAuthSession(),

  getCommandCenter: () => client.get('/command-center').then(r => r.data),

  getInvestigations: (limit = 20) => client.get('/investigations', { params: { limit } }).then(r => r.data),

  // Given a 75s timeout (below Render's 100s proxy threshold): allows absorbing a
  // 35-50s container cold start plus live Open-Meteo fetches (~10-15s), avoiding client aborts.
  runInvestigation: ({ mode = 'demo', searchRadiusKm = 50, timeWindowHours = 12, idempotencyKey } = {}) =>
    client.post('/spill/detect', null, {
      params: { mode, search_radius_km: searchRadiusKm, time_window_hours: timeWindowHours },
      headers: idempotencyKey ? { 'Idempotency-Key': idempotencyKey } : undefined,
      timeout: 75000,
    }).then(r => r.data),

  uploadAis: async (file) => {
    await refuseTooLarge(file)
    const form = new FormData()
    form.append('file', file)
    return client.post('/ais/upload', form).then(r => r.data)
  },

  uploadSatelliteImage: async (file, { aisFile, detector = 'auto', centerLat = 19.05, centerLon = 71.20, observedTime, channelOrder, asyncJob = false, allowFallback, idempotencyKey, onUploadProgress } = {}) => {
    await refuseTooLarge(file, aisFile)
    const form = new FormData()
    form.append('file', file)
    if (aisFile) form.append('ais_file', aisFile)
    const params = { detector, center_lat: centerLat, center_lon: centerLon }
    if (observedTime) {
      params.observed_time = observedTime + 'Z' // the form asks for UTC
    }
    if (channelOrder) {
      params.channel_order = channelOrder
    }
    if (allowFallback !== undefined) {
      params.allow_fallback = allowFallback
    }
    if (asyncJob) {
      params.async_job = true
    }
    return client.post('/satellite/upload', form, {
      params,
      headers: idempotencyKey ? { 'Idempotency-Key': idempotencyKey } : undefined,
      onUploadProgress,
      timeout: 300000,
    }).then(r => r.data)
  },

  runSampleSatellite: ({ sampleName = 'demo_oil_scene_03.tif', detector = 'auto', centerLat = 19.05, centerLon = 71.20, asyncJob = false, allowFallback, idempotencyKey } = {}) => {
    const params = { sample_name: sampleName, detector, center_lat: centerLat, center_lon: centerLon }
    if (allowFallback !== undefined) {
      params.allow_fallback = allowFallback
    }
    if (asyncJob) {
      params.async_job = true
    }
    return client.post('/satellite/sample', null, {
      params,
      headers: idempotencyKey ? { 'Idempotency-Key': idempotencyKey } : undefined,
      timeout: 120000,
    }).then(r => r.data)
  },

  getJobStatus: (id) => client.get('/jobs/' + id).then(r => r.data),

  getOperationStatus: (id) => client.get('/operations/' + id).then(r => r.data),

  getSampleScenes: () => client.get('/satellite/samples').then(r => r.data),

  getMlStatus: () => client.get('/ml/status').then(r => r.data),

  getMlTrainingHistory: (component) => client.get('/ml/training-history', { params: component ? { component } : {} }).then(r => r.data),

  getMlMetrics: () => client.get('/ml/metrics').then(r => r.data),

  // Deliberately fetched independently of the three calls above (see
  // MlTrainingTab.jsx) and given a longer timeout: this one endpoint
  // performs a full filesystem scan and TIFF image/mask validation over
  // the (potentially very large) dataset on disk, so it can legitimately
  // take much longer than a normal API call even though the backend
  // caches its result between calls (see app/ml/dataset.py). `refresh:
  // true` forces the backend to bypass that cache and rescan now - this
  // is what the ML Training page's "Refresh dataset status" button sends.
  getMlDatasetStatus: ({ refresh = false } = {}) =>
    client.get('/ml/dataset-status', { params: refresh ? { refresh: true } : undefined, timeout: 120000 }).then(r => r.data),

  getInvestigation: (id) => client.get(`/spill/${id}`).then(r => r.data),

  // The provider can need more than a minute for a busy area.
  getNearbyShips: (id) => client.get(`/spill/${id}/nearby-ships`, { timeout: 95000 }).then(r => r.data),

  saveDecision: (id, decision) => client.post(`/spill/${id}/decisions`, decision).then(r => r.data),

  reanalyzeAis: (id, { searchRadiusKm, timeWindowHours }) =>
    client.post('/ais/analyze', null, {
      params: { investigation_id: id, search_radius_km: searchRadiusKm, time_window_hours: timeWindowHours },
    }).then(r => r.data),

  getReportMarkdown: (id) => client.get(`/report/${id}`, { params: { fmt: 'markdown' } }).then(r => r.data.markdown),

  reportPdfUrl: (id) => apiUrl(`/report/${id}?fmt=pdf`),

  vesselsCsvUrl: (id) => apiUrl(`/export/${id}/vessels.csv`),

  downloadReportPdf: (id) =>
    client.get(`/report/${id}`, { params: { fmt: 'pdf' }, responseType: 'blob' }).then(r => r.data),

  downloadVesselsCsv: (id) =>
    client.get(`/export/${id}/vessels.csv`, { responseType: 'blob' }).then(r => r.data),

  imageryUrl: (id, kind) => apiUrl(`/spill/${id}/imagery/${kind}`),

  resolveImageryUrl: (urlOrPath) => resolveImageryUrl(urlOrPath, API_BASE_URL),

  getSpillPolygonGeojson: (id) => client.get(`/export/${id}/spill_polygon.geojson`).then(r => r.data),

  getVesselTracksGeojson: (id) => client.get(`/export/${id}/vessel_tracks.geojson`).then(r => r.data),

  // Spill-Aware Maritime Route Optimization & Fuel Intelligence
  getRoutePorts: () => client.get('/routes/ports').then(r => r.data),

  getVesselProfiles: () => client.get('/vessels/profiles').then(r => r.data),

  getRouteSpills: ({ investigationId } = {}) =>
    client.get('/routes/spills', { params: investigationId ? { investigation_id: investigationId } : undefined }).then(r => r.data),

  planRoute: (payload) => client.post('/routes/plan', payload).then(r => r.data),

  compareRoutes: (payload) => client.post('/routes/compare', payload).then(r => r.data),
}

export default api
