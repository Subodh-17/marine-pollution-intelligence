import { useCallback, useEffect, useRef, useState } from 'react'
import './styles/tokens.css'
import './styles/shell.css'
import './styles/components.css'
import Header from './components/Header'
import Sidebar from './components/Sidebar'
import ErrorBoundary from './components/ErrorBoundary'
import ProgressChecklist from './components/ProgressChecklist'
import VesselDetailDrawer from './components/VesselDetailDrawer'
import UploadAisModal from './components/UploadAisModal'
import UploadSatelliteModal from './components/UploadSatelliteModal'
import AuthLoginModal from './components/AuthLoginModal'
import PersistenceBanner from './components/PersistenceBanner'
import ServerStatusNotice from './components/ServerStatusNotice'
import AisSourceNotice from './components/AisSourceNotice'
import {
  clearAuthSession,
  getAuthGeneration,
  getAuthRequired,
  getAuthToken,
  getAuthUsername,
  subscribeAuthRequired,
  subscribeAuthRequiredState,
  subscribeAuthToken,
} from './lib/auth'
import DashboardTab from './components/tabs/DashboardTab'
import SatelliteTab from './components/tabs/SatelliteTab'
import AisTab from './components/tabs/AisTab'
import RankingTab from './components/tabs/RankingTab'
import TimelineTab from './components/tabs/TimelineTab'
import ReportTab from './components/tabs/ReportTab'
import MlTrainingTab from './components/tabs/MlTrainingTab'
import RoutePlannerTab from './components/tabs/RoutePlannerTab'
import { getInitialTabFromLocation } from './lib/routing'
import api from './api'
import { plainStatus, shortId } from './lib/formatters'
import demoScene from './assets/demo-scene.webp'

// Surfaces the backend's structured `{"detail": "..."}` error message when
// available (see backend/app/main.py's global exception handlers), falling
// back to a generic message otherwise - so a specific, actionable reason
// (e.g. "missing required columns: mmsi, lat") reaches the user instead of
// only ever a generic string.
function extractErrorDetail(e, fallback) {
  const detail = e?.response?.data?.detail
  if (e?.response?.status === 429) {
    const retryAfter = e?.response?.headers?.['retry-after'] || e?.response?.headers?.['Retry-After']
    const waitHint = retryAfter ? ` Retry after ${retryAfter}s.` : ' Please wait briefly and retry.'
    const base = typeof detail === 'string' && detail.trim()
      ? detail
      : 'Server inference capacity is currently busy (HTTP 429).'
    return `${base}${waitHint}`
  }
  if (e?.response?.status === 401) return 'Sign in to continue.'
  if (typeof detail === 'string' && detail.trim()) return detail
  const message = e?.response?.data?.message
  if (typeof message === 'string' && message.trim()) return message
  if (e?.code === 'ECONNABORTED' || e?.message?.toLowerCase().includes('timeout')) {
    const isImageUpload = fallback.toLowerCase().includes('satellite image') || fallback.toLowerCase().includes('image')
    const tip = isImageUpload
      ? 'please retry or try a smaller image'
      : 'the backend may be waking up or retrieving live data — please retry'
    return `${fallback} (Request timed out — ${tip})`
  }
  if (e?.response?.status === 504) {
    return `${fallback} (Processing exceeded server timeout — HTTP 504)`
  }
  if (e?.response?.status === 502) {
    return `${fallback} (Backend gateway waking up - please retry in a few moments)`
  }
  if (e?.message && (e.message === 'Network Error' || e.code === 'ERR_NETWORK')) {
    return `${fallback} (Could not reach backend server — connection failed)`
  }
  return fallback
}

function derivePersistenceState(inv, activeJob, running) {
  if (activeJob) {
    return {
      kind: 'job',
      title: activeJob.status === 'committing'
        ? 'Finalizing saved investigation'
        : 'Background analysis in progress',
      message: `Step: ${plainStatus(activeJob.progress_stage || activeJob.status || 'running')}`,
      investigationId: activeJob.result_investigation_id || null,
      canRefreshFromDb: false,
    }
  }
  if (running) return null
  if (!inv) return null
  if (inv.cache_reconciliation_incomplete) {
    return {
      kind: 'warning',
      title: 'Saved in database, refresh recommended',
      message: inv.persistence_warning || 'Your changes were saved, but this page may show older values until you refresh.',
      investigationId: inv.id,
      canRefreshFromDb: true,
    }
  }
  if (inv.persisted === false) {
    return {
      kind: 'warning',
      title: 'Session-only result (not saved)',
      message: inv.persistence_warning || 'Database storage is disabled or read-only; this investigation exists in server memory only.',
      investigationId: inv.id,
      canRefreshFromDb: false,
    }
  }
  if (inv.persistence_warning) {
    return {
      kind: 'warning',
      title: 'Storage notice',
      message: inv.persistence_warning,
      investigationId: inv.id,
      canRefreshFromDb: Boolean(inv.id),
    }
  }
  if (inv.persisted === true) {
    return {
      kind: 'saved',
      title: 'Saved',
      message: `Investigation #${shortId(inv.id)} is stored in the database.`,
      investigationId: inv.id,
      canRefreshFromDb: false,
    }
  }
  return null
}

// Persists only the investigation id (never the investigation payload
// itself) so that reloading the page - a lost wifi blip, an accidental
// F5, re-opening a pinned tab - can restore the same investigation from
// the backend's own store (SQLite by default, see DATA_PIPELINE.md §6)
// instead of dropping the user back to a blank console. sessionStorage
// (not localStorage) is deliberate: it survives a refresh within the
// same tab but does not quietly resurrect a days-old investigation the
// next time the app is opened, and it never leaks across tabs/devices.
const ACTIVE_INVESTIGATION_KEY = 'mpi_active_investigation_id'
const ACTIVE_OPERATION_KEY = 'mpi_active_operation_id'

function readStoredInvestigationId() {
  try {
    return window.sessionStorage.getItem(ACTIVE_INVESTIGATION_KEY)
  } catch {
    // Storage can throw in locked-down/private-browsing contexts - treat
    // exactly like "nothing stored" rather than crashing the app shell.
    return null
  }
}

function storeInvestigationId(id) {
  try {
    if (id) window.sessionStorage.setItem(ACTIVE_INVESTIGATION_KEY, id)
    else window.sessionStorage.removeItem(ACTIVE_INVESTIGATION_KEY)
  } catch (error) {
    console.warn('The open investigation will not be remembered after a reload', error)
  }
}

function readStoredOperationId() {
  try {
    return window.sessionStorage.getItem(ACTIVE_OPERATION_KEY)
  } catch {
    return null
  }
}

function storeOperationId(id) {
  try {
    if (id) window.sessionStorage.setItem(ACTIVE_OPERATION_KEY, id)
    else window.sessionStorage.removeItem(ACTIVE_OPERATION_KEY)
  } catch (error) {
    console.warn('The running analysis will not be remembered after a reload', error)
  }
}

export default function App() {
  const [investigation, setInvestigation] = useState(null)
  const [activeTab, setActiveTab] = useState(getInitialTabFromLocation)
  const [running, setRunning] = useState(false)
  const [revealedCount, setRevealedCount] = useState(0)
  const [progressSteps, setProgressSteps] = useState([])
  const [selectedMmsi, setSelectedMmsi] = useState(null)
  const [showUpload, setShowUpload] = useState(false)
  const [showSatelliteUpload, setShowSatelliteUpload] = useState(false)
  const [showAuthModal, setShowAuthModal] = useState(false)
  const [authToken, setAuthTokenState] = useState(() => getAuthToken())
  const [authRequired, setAuthRequiredState] = useState(() => getAuthRequired())
  const authUsername = authToken ? (getAuthUsername() || 'authenticated') : null
  const [error, setError] = useState(null)
  const [canRetry, setCanRetry] = useState(false)
  const [activeJob, setActiveJob] = useState(null)
  const [persistenceOverride, setPersistenceOverride] = useState(null)
  const [syncingPersistence, setSyncingPersistence] = useState(false)
  const [dismissedBannerId, setDismissedBannerId] = useState(null)
  const retryRef = useRef(null)
  const activeInvestigationIdRef = useRef(null)
  const [restoring, setRestoring] = useState(() => !!(readStoredInvestigationId() || readStoredOperationId()))
  const timerRef = useRef(null)

  useEffect(() => {
    activeInvestigationIdRef.current = investigation?.id ?? null
  }, [investigation?.id])

  // Workstream B: Synchronizes browser address bar with client activeTab
  // so deep-links, browser navigation, and refresh preserve the current view.
  useEffect(() => {
    try {
      if (typeof window === 'undefined') return
      const currentRaw = window.location.pathname.replace(/^\/+/, '').split('/')[0].toLowerCase()
      const normalizedCurrent = currentRaw === 'ml-training' ? 'mltraining' : (currentRaw || 'dashboard')
      if (normalizedCurrent !== activeTab) {
        const targetUrl = activeTab === 'dashboard' ? '/' : `/${activeTab}`
        window.history.replaceState(null, '', targetUrl)
      }
    } catch (error) {
      console.warn('The address bar does not show the open page', error)
    }
  }, [activeTab])
  // Defense-in-depth re-entrancy guards for pipeline invocations
  const runDemoInFlightRef = useRef(false)
  const runCustomAisInFlightRef = useRef(false)
  const satelliteUploadInFlightRef = useRef(false)

  const resolveOperationIfPending = useCallback(async (payload, startGen) => {
    const isOpShape = Boolean(
      payload &&
      !payload.candidates &&
      (payload.job_type || payload.operation_id || payload.operation_type || payload.status_url)
    )
    if (isOpShape && payload.result_investigation_id) {
      storeOperationId(null)
      return api.getInvestigation(payload.result_investigation_id)
    }

    const isOpHandle = Boolean(
      isOpShape &&
      ['queued', 'running', 'cancellation_requested', 'committing'].includes(payload.status)
    )
    if (!isOpHandle) {
      if (isOpShape) {
        storeOperationId(null)
        throw {
          response: {
            data: { detail: payload.error || 'Analysis operation could not complete cleanly.' },
          },
        }
      }
      return payload
    }

    const opId = payload.operation_id || payload.id
    storeOperationId(opId)
    setActiveJob(payload)
    const startTime = Date.now()
    const maxWaitMs = 300000
    let op = payload
    const seenStages = new Set()
    const liveSteps = []

    const stageDescriptions = {
      real_satellite_scene_loaded: 'Load real satellite SAR scene',
      sar_preprocessing_completed: 'Preprocessing (Lee speckle filter & normalization)',
      oil_slick_detected: 'Dark-spot detection & morphological segmentation',
      slick_geometry_calculated: 'Slick geometry & physical dimensions derived',
      environmental_conditions_loaded: 'Metocean conditions fetched (wind & current vectors)',
      hindcast_completed: 'Lagrangian drift hindcast calculated',
      forecast_completed: 'Forward drift forecast calculated',
      ais_fleet_filtered: 'AIS vessel fleet spatiotemporal filtering',
      candidates_ranked: 'Attribution scoring & candidate ranking',
      committing: 'Saving the investigation',
    }

    let consecutiveNetworkErrors = 0
    const MAX_CONSECUTIVE_ERRORS = 5
    const pollFn = typeof api.getOperationStatus === 'function' ? api.getOperationStatus : api.getJobStatus

    while (['queued', 'running', 'cancellation_requested', 'committing'].includes(op.status)) {
      if (getAuthGeneration() !== startGen) {
        return null
      }
      if (Date.now() - startTime > maxWaitMs) {
        throw new Error('Operation timed out after 5 minutes.')
      }
      await new Promise(res => setTimeout(res, 800))
      try {
        op = await pollFn(opId)
        setActiveJob(op)
        consecutiveNetworkErrors = 0
      } catch (pollErr) {
        consecutiveNetworkErrors += 1
        if (consecutiveNetworkErrors >= MAX_CONSECUTIVE_ERRORS) {
          throw pollErr
        }
        await new Promise(res => setTimeout(res, Math.min(1000 * consecutiveNetworkErrors, 4000)))
        continue
      }

      if (op.progress_stage && !seenStages.has(op.progress_stage)) {
        seenStages.add(op.progress_stage)
        const desc = stageDescriptions[op.progress_stage] || op.progress_stage.replace(/_/g, ' ')
        liveSteps.push(desc)
        setProgressSteps([...liveSteps])
        setRevealedCount(liveSteps.length)
      }
    }

    setActiveJob(null)
    storeOperationId(null)

    if (op.result_investigation_id) {
      return api.getInvestigation(op.result_investigation_id)
    }
    if (op.status === 'timed_out') {
      throw { response: { status: 504, data: { detail: op.error || 'Investigation timed out before completion.' } } }
    }
    if (op.status === 'failed') {
      throw { response: { data: { detail: op.error || 'Background analysis failed.' } } }
    }
    if (op.status === 'interrupted') {
      throw { response: { data: { detail: 'Analysis was interrupted by a server restart. Please retry your investigation.' } } }
    }
    if (op.status === 'cancelled') {
      throw { response: { data: { detail: 'Investigation operation was cancelled.' } } }
    }
    throw { response: { data: { detail: 'Unexpected operation status: ' + op.status } } }
  }, [])

  // Restore-on-refresh: resumes in-flight background/committing operations first
  // (stored separately from investigation IDs) and falls back to restoring the
  // last committed investigation from persistent storage.
  useEffect(() => {
    const storedOpId = readStoredOperationId()
    const storedInvId = readStoredInvestigationId()
    if (!storedOpId && !storedInvId) return
    const startGen = getAuthGeneration()
    let cancelled = false

    async function restoreSession() {
      if (storedOpId) {
        try {
          const opStatus = await api.getOperationStatus(storedOpId)
          if (cancelled || getAuthGeneration() !== startGen) return
          const inv = await resolveOperationIfPending(opStatus, startGen)
          if (cancelled || getAuthGeneration() !== startGen) return
          if (inv) {
            storeInvestigationId(inv.id)
            setInvestigation(inv)
            setActiveTab('dashboard')
            return
          }
        } catch (opErr) {
          if (cancelled || getAuthGeneration() !== startGen) return
          storeOperationId(null)
          setActiveJob(null)
          setError(extractErrorDetail(opErr, 'Previous analysis operation was interrupted before committing.'))
        }
      }

      if (storedInvId) {
        try {
          const inv = await api.getInvestigation(storedInvId)
          if (cancelled || getAuthGeneration() !== startGen) return
          setInvestigation(inv)
        } catch {
          if (cancelled || getAuthGeneration() !== startGen) return
          storeInvestigationId(null)
        }
      }
    }

    restoreSession().finally(() => {
      if (!cancelled) setRestoring(false)
    })
    return () => { cancelled = true }
  }, [resolveOperationIfPending])

  useEffect(() => {
    return () => {
      if (timerRef.current) clearInterval(timerRef.current)
    }
  }, [])

  useEffect(() => {
    const unsubModal = subscribeAuthRequired(() => {
      setShowAuthModal(true)
    })
    const unsubTok = subscribeAuthToken((nextTok) => {
      setAuthTokenState(nextTok)
    })
    const unsubReq = subscribeAuthRequiredState((nextReq) => {
      setAuthRequiredState(nextReq)
    })
    return () => {
      unsubModal()
      unsubTok()
      unsubReq()
    }
  }, [])

  const clearSignInError = () => { setError(null); setCanRetry(false) }

  // Offer sign-in from the start, not only after the first refused request.
  const offerSignIn = useCallback(() => {
    Promise.resolve(api.getConfig?.())
      .then(cfg => { if (cfg?.auth_enabled && !getAuthToken()) setAuthRequiredState(true) })
      .catch(() => { /* a refused request still asks for sign-in */ })
  }, [])
  useEffect(() => { offerSignIn() }, [offerSignIn])

  const handleSignOut = useCallback(() => {
    api.logout?.()
    clearAuthSession({ requireAuth: true })
    storeInvestigationId(null)
    storeOperationId(null)
    activeInvestigationIdRef.current = null
    setInvestigation(null)
    setActiveJob(null)
    setPersistenceOverride(null)
    setDismissedBannerId(null)
    setSelectedMmsi(null)
    setProgressSteps([])
    setRevealedCount(0)
    setError(null)
    setCanRetry(false)
    setActiveTab('dashboard')
    setShowAuthModal(true)
  }, [])

  const stageProgress = useCallback((inv) => {
    const steps = (inv?.progress_log || []).map(p => p.step)
    setProgressSteps(steps)
    setRevealedCount(0)
    if (steps.length === 0) {
      setInvestigation(inv)
      setRunning(false)
      setActiveTab('dashboard')
      return
    }
    let i = 0
    clearInterval(timerRef.current)
    timerRef.current = setInterval(() => {
      i += 1
      setRevealedCount(i)
      if (i >= steps.length) {
        clearInterval(timerRef.current)
        setTimeout(() => {
          setInvestigation(inv)
          setRunning(false)
          setActiveTab('dashboard')
        }, 350)
      }
    }, 180)
  }, [])

  const runDemo = useCallback(async ({ idempotencyKey: providedKey } = {}) => {
    if (runDemoInFlightRef.current) {
      console.warn('runDemo: analysis already in flight, ignoring duplicate call')
      return
    }
    runDemoInFlightRef.current = true
    const idempotencyKey = providedKey || api.generateIdempotencyKey?.()
    setError(null)
    setCanRetry(false)
    setPersistenceOverride(null)
    setDismissedBannerId(null)
    setRunning(true)
    setProgressSteps([])
    setRevealedCount(0)
    setSelectedMmsi(null)
    const startGen = getAuthGeneration()
    try {
      let inv = await api.runInvestigation({ mode: 'demo', idempotencyKey })
      inv = await resolveOperationIfPending(inv, startGen)
      if (!inv || getAuthGeneration() !== startGen) {
        setRunning(false)
        setActiveJob(null)
        return
      }
      storeInvestigationId(inv.id)
      stageProgress(inv)
    } catch (e) {
      if (getAuthGeneration() !== startGen) {
        setRunning(false)
        return
      }
      console.error(e)
      setActiveJob(null)
      setError(extractErrorDetail(e, 'Investigation failed to run. Check that the backend API is reachable.'))
      retryRef.current = { type: 'demo', idempotencyKey }
      setCanRetry(true)
      setRunning(false)
      setProgressSteps([])
    } finally {
      runDemoInFlightRef.current = false
    }
  }, [stageProgress, resolveOperationIfPending])

  const runCustomAis = useCallback(async (file, { idempotencyKey: providedKey } = {}) => {
    if (runCustomAisInFlightRef.current) {
      console.warn('runCustomAis: analysis already in flight, ignoring duplicate call')
      return
    }
    runCustomAisInFlightRef.current = true
    const idempotencyKey = providedKey || api.generateIdempotencyKey?.()
    setError(null)
    setCanRetry(false)
    setPersistenceOverride(null)
    setDismissedBannerId(null)
    setShowUpload(false)
    setRunning(true)
    setProgressSteps([])
    setRevealedCount(0)
    setSelectedMmsi(null)
    const startGen = getAuthGeneration()
    try {
      await api.uploadAis(file)
      let inv = await api.runInvestigation({ mode: 'custom_ais', idempotencyKey })
      inv = await resolveOperationIfPending(inv, startGen)
      if (!inv || getAuthGeneration() !== startGen) {
        setRunning(false)
        setActiveJob(null)
        return
      }
      storeInvestigationId(inv.id)
      stageProgress(inv)
    } catch (e) {
      if (getAuthGeneration() !== startGen) {
        setRunning(false)
        return
      }
      console.error(e)
      setActiveJob(null)
      setError(extractErrorDetail(e, 'Investigation with custom AIS data failed. Check the CSV format and try again.'))
      retryRef.current = { type: 'custom_ais', file, idempotencyKey }
      setCanRetry(true)
      setRunning(false)
      setProgressSteps([])
    } finally {
      runCustomAisInFlightRef.current = false
    }
  }, [stageProgress, resolveOperationIfPending])

  const handleUpdateInvestigation = useCallback((nextInv) => {
    activeInvestigationIdRef.current = nextInv?.id ?? null
    setInvestigation(nextInv)
    setPersistenceOverride(null)
    setDismissedBannerId(null)
  }, [])

  const handleRefreshFromDb = useCallback(async (id) => {
    if (!id) return
    setSyncingPersistence(true)
    try {
      const fresh = await api.getInvestigation(id)
      if (activeInvestigationIdRef.current && activeInvestigationIdRef.current !== id) {
        return
      }
      setInvestigation({
        ...fresh,
        cache_reconciliation_incomplete: Boolean(fresh?.cache_reconciliation_incomplete),
      })
      setPersistenceOverride(null)
      setDismissedBannerId(null)
    } catch (err) {
      if (activeInvestigationIdRef.current && activeInvestigationIdRef.current !== id) {
        return
      }
      setPersistenceOverride({
        kind: 'error',
        title: 'Database refresh failed',
        message: extractErrorDetail(err, 'Could not reload saved state from database.'),
        investigationId: id,
        canRefreshFromDb: true,
      })
    } finally {
      setSyncingPersistence(false)
    }
  }, [])

  const runRealSatellite = useCallback(async (file, { aisFile, detector, centerLat, centerLon, observedTime, channelOrder, sampleName, allowFallback, idempotencyKey: providedKey } = {}) => {
    if (satelliteUploadInFlightRef.current) {
      console.warn('runRealSatellite: upload already in flight, ignoring duplicate call')
      return
    }
    satelliteUploadInFlightRef.current = true
    const idempotencyKey = providedKey || api.generateIdempotencyKey?.()
    setError(null)
    setCanRetry(false)
    setPersistenceOverride(null)
    setDismissedBannerId(null)
    setShowSatelliteUpload(false)
    setRunning(true)
    setProgressSteps([])
    setRevealedCount(0)
    setSelectedMmsi(null)
    const effectiveAllowFallback = allowFallback ?? (detector === 'ml' ? false : undefined)
    try {
      const startGen = getAuthGeneration()
      let inv
      if (sampleName) {
        inv = await api.runSampleSatellite({
          sampleName,
          detector,
          centerLat,
          centerLon,
          asyncJob: true,
          allowFallback: effectiveAllowFallback,
          idempotencyKey,
        })
      } else {
        inv = await api.uploadSatelliteImage(file, {
          aisFile,
          detector,
          centerLat,
          centerLon,
          observedTime,
          channelOrder,
          asyncJob: true,
          allowFallback: effectiveAllowFallback,
          idempotencyKey,
        })
      }
      if (getAuthGeneration() !== startGen) {
        setRunning(false)
        setActiveJob(null)
        return
      }

      inv = await resolveOperationIfPending(inv, startGen)
      if (!inv || getAuthGeneration() !== startGen) {
        setRunning(false)
        setActiveJob(null)
        return
      }
      storeInvestigationId(inv.id)
      try {
        stageProgress(inv)
      } catch (stageErr) {
        console.warn('stageProgress animation failed, falling back to direct render', stageErr)
        setInvestigation(inv)
        setRunning(false)
        setActiveTab('dashboard')
      }
    } catch (e) {
      console.error(e)
      setActiveJob(null)
      setError(extractErrorDetail(e, 'Investigation on the uploaded satellite image failed. Check the file format (GeoTIFF/PNG) and try again.'))
      retryRef.current = {
        type: 'real_satellite',
        file,
        params: { aisFile, detector, centerLat, centerLon, observedTime, channelOrder, sampleName, allowFallback, idempotencyKey },
      }
      setCanRetry(true)
      setRunning(false)
      setProgressSteps([])
    } finally {
      satelliteUploadInFlightRef.current = false
    }
  }, [stageProgress, resolveOperationIfPending])

  const handleRetry = useCallback(() => {
    const action = retryRef.current
    if (!action) return
    setError(null)
    setCanRetry(false)
    if (action.type === 'demo') {
      runDemo({ idempotencyKey: action.idempotencyKey })
    } else if (action.type === 'custom_ais') {
      runCustomAis(action.file, { idempotencyKey: action.idempotencyKey })
    } else if (action.type === 'real_satellite') {
      runRealSatellite(action.file, action.params)
    }
  }, [runDemo, runCustomAis, runRealSatellite])

  const selectedRank = investigation && selectedMmsi
    ? investigation.candidates.findIndex(c => c.mmsi === selectedMmsi)
    : -1

  const currentInvId = investigation?.id ?? null
  const scopedOverride = persistenceOverride && (!persistenceOverride.investigationId || persistenceOverride.investigationId === currentInvId)
    ? persistenceOverride
    : null
  const isDismissed = Boolean(currentInvId && dismissedBannerId === currentInvId)
  const activePersistenceBanner = activeJob
    ? derivePersistenceState(null, activeJob, true)
    : (scopedOverride || (isDismissed ? null : derivePersistenceState(investigation, null, running)))
  const onStartPage = !running && !restoring && !investigation && activeTab !== 'mltraining' && activeTab !== 'routeplanner'

  return (
    <div className="app-shell">
      <a className="skip-link" href="#main-content">Skip to main content</a>
      <Sidebar active={activeTab} onSelect={setActiveTab} enabled={!!investigation} />
      <Header
        investigationId={investigation?.id}
        onRunDemo={onStartPage ? undefined : runDemo}
        running={running}
        onUploadClick={() => setShowUpload(true)}
        onUploadSatelliteClick={() => setShowSatelliteUpload(true)}
        authUsername={authUsername}
        authRequired={authRequired}
        onSignOut={handleSignOut}
        onOpenSignIn={() => setShowAuthModal(true)}
      />
      <main id="main-content" tabIndex={-1} className="app-main">
        <ServerStatusNotice recheckOn={`${activeTab}:${error || ''}`} onReady={offerSignIn} />
        <PersistenceBanner
          persistenceState={activePersistenceBanner}
          onRetrySync={handleRefreshFromDb}
          syncing={syncingPersistence}
          onDismiss={activePersistenceBanner?.kind === 'saved' && currentInvId ? () => setDismissedBannerId(currentInvId) : undefined}
        />
        {error && (
          <div className="caveat-note" role="alert" style={{ marginBottom: 'var(--sp-4)', borderLeftColor: 'var(--signal-coral)', display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 'var(--sp-3)' }}>
            <span>{error}</span>
            {canRetry && (
              <button
                className="btn-secondary"
                style={{ padding: '4px 12px', fontSize: '13px', whiteSpace: 'nowrap' }}
                onClick={handleRetry}
              >
                Retry
              </button>
            )}
          </div>
        )}

        {running && (
          <ProgressChecklist steps={progressSteps} revealedCount={revealedCount} />
        )}

        {/* A rendering bug in any single tab (e.g. an unexpected shape in
            investigation data) is caught here instead of taking down the
            whole console. Keyed on the active tab + investigation id so
            switching tabs or starting a new investigation always starts
            from a clean slate rather than re-showing a stale error. */}
        <ErrorBoundary resetKey={`${activeTab}:${investigation?.id ?? 'none'}`}>
          {!running && activeTab === 'mltraining' && <MlTrainingTab />}
          {!running && activeTab === 'routeplanner' && <RoutePlannerTab investigation={investigation} />}

          {/* While a stored investigation id from a previous page load is
              being re-fetched, show neither the empty state (which would
              flash misleadingly before the restore resolves) nor the full
              step-by-step progress checklist (which implies a pipeline is
              actively running, not just being re-fetched). */}
          {!running && restoring && activeTab !== 'mltraining' && activeTab !== 'routeplanner' && !investigation && (
            <div className="empty-state empty-state--wait" role="status">
              <p>Restoring your last investigation…</p>
            </div>
          )}

          {onStartPage && (
            <div className="empty-state">
              <div className="empty-state__intro">
                <h1>Find oil slicks in radar images and trace where they came from</h1>
                <p>
                  Upload a Sentinel-1 satellite image, or start with the demo. The demo uses a simulated
                  scene and simulated ships.
                </p>
                <div className="empty-state__actions">
                  <button type="button" className="btn-run-demo" onClick={runDemo}>Run demo</button>
                  <button type="button" className="btn-secondary" onClick={() => setShowSatelliteUpload(true)}>Upload an image</button>
                </div>
              </div>
              <figure className="empty-state__figure">
                <img src={demoScene} width="960" height="691" alt="Grey radar image of the sea with one narrow oil slick coloured red" />
                <figcaption>The simulated demo scene. Red is what the detector marked as oil.</figcaption>
              </figure>
              <section className="empty-state__results" aria-labelledby="results-title">
                <h2 id="results-title">What you get</h2>
                <dl>
                  <div><dt>Slick outline</dt><dd>Size, shape and a score for oil, look-alike or clean sea.</dd></div>
                  <div><dt>Drift</dt><dd>Where wind and current could have moved the oil from. Needs the image&apos;s place and time.</dd></div>
                  <div><dt>Candidate ships</dt><dd>Ships ranked by place and time. For your own image, add an AIS file that covers both.</dd></div>
                  <div><dt>Report</dt><dd>The evidence and its limits, with space for a person&apos;s decision.</dd></div>
                </dl>
              </section>
            </div>
          )}

          {!running && activeTab !== 'mltraining' && activeTab !== 'routeplanner' && investigation && (
            <>
              <AisSourceNotice investigation={investigation} />
              {activeTab === 'dashboard' && (
                <DashboardTab
                  investigation={investigation}
                  selectedMmsi={selectedMmsi}
                  onSelectVessel={setSelectedMmsi}
                  onRunDemo={runDemo}
                  onSelectInvestigation={(id) => {
                    const startGen = getAuthGeneration()
                    setPersistenceOverride(null)
                    setError(null)
                    api.getInvestigation(id).then(inv => {
                      if (getAuthGeneration() !== startGen) return
                      storeInvestigationId(inv.id)
                      handleUpdateInvestigation(inv)
                    }).catch(console.error)
                  }}
                />
              )}
              {activeTab === 'satellite' && <SatelliteTab investigation={investigation} />}
              {activeTab === 'ais' && (
                <AisTab
                  investigation={investigation}
                  selectedMmsi={selectedMmsi}
                  onSelectVessel={setSelectedMmsi}
                  onUpdateInvestigation={handleUpdateInvestigation}
                  onPersistenceError={(msg) => setPersistenceOverride({
                    kind: 'error',
                    title: 'Save failed',
                    message: msg,
                    investigationId: investigation?.id,
                    canRefreshFromDb: Boolean(investigation?.id),
                  })}
                />
              )}
              {activeTab === 'ranking' && (
                <RankingTab investigation={investigation} onSelectVessel={setSelectedMmsi} />
              )}
              {activeTab === 'timeline' && (
                <TimelineTab investigation={investigation} onSelectVessel={setSelectedMmsi} />
              )}
              {activeTab === 'report' && <ReportTab investigation={investigation} onUpdateInvestigation={handleUpdateInvestigation} />}
            </>
          )}
        </ErrorBoundary>
      </main>

      {investigation && selectedMmsi && (
        <VesselDetailDrawer
          investigation={investigation}
          mmsi={selectedMmsi}
          rank={Math.max(0, selectedRank)}
          onClose={() => setSelectedMmsi(null)}
        />
      )}

      {showUpload && (
        <UploadAisModal onClose={() => setShowUpload(false)} onSubmit={runCustomAis} />
      )}

      {showSatelliteUpload && (
        <UploadSatelliteModal onClose={() => setShowSatelliteUpload(false)} onSubmit={runRealSatellite} />
      )}

      {showAuthModal && (
        <AuthLoginModal
          onClose={() => setShowAuthModal(false)}
          onLogin={(username, password) => api.login(username, password).then(clearSignInError)}
          onRegister={(username, password) => api.register(username, password).then(clearSignInError)}
        />
      )}
    </div>
  )
}
