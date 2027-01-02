import { useEffect, useState } from 'react'
import { plainStatus } from '../../lib/formatters'
import { marked, Renderer } from 'marked'
import api from '../../api'
import CaseDecision from '../CaseDecision'
import './ReportTab.css'

function escapeHtml(text) {
  return String(text ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;')
}

function isSafeUrl(href) {
  if (!href || typeof href !== 'string') return false
  const trimmed = href.trim()
  if (trimmed.startsWith('#') || (trimmed.startsWith('/') && !trimmed.startsWith('//'))) return true
  return /^(https?:|mailto:)/i.test(trimmed)
}

function createSafeRenderer() {
  const renderer = new Renderer()
  const baseLink = Renderer.prototype.link
  renderer.html = (token) => {
    const raw = typeof token === 'string' ? token : (token?.text ?? token?.raw ?? '')
    return escapeHtml(raw)
  }
  renderer.link = function safeLink(token) {
    const href = typeof token === 'object' ? token?.href : ''
    if (!isSafeUrl(href)) {
      const label = typeof token === 'object' ? (token?.text ?? token?.raw ?? '') : String(token ?? '')
      return escapeHtml(label)
    }
    return baseLink.call(this, token)
  }
  renderer.image = function safeImage(token) {
    const label = typeof token === 'object' ? (token?.text ?? 'image') : 'image'
    return escapeHtml(label)
  }
  renderer.heading = function shiftHeading(token) {
    const rawDepth = typeof token === 'object' ? Number(token?.depth || 1) : 1
    const depth = Math.min(6, Math.max(2, rawDepth + 1))
    const inlineText =
      typeof token === 'object' && this?.parser?.parseInline
        ? this.parser.parseInline(token.tokens || [])
        : escapeHtml(typeof token === 'object' ? (token?.text ?? '') : String(token ?? ''))
    return `<h${depth}>${inlineText}</h${depth}>\n`
  }
  return renderer
}

const SAFE_MARKED_RENDERER = createSafeRenderer()

// The PDF and vessel-ranking CSV endpoints already send a real
// `Content-Disposition: attachment` header (see backend `app/main.py`), so
// a plain <a href target="_blank"> triggers a genuine file-save prompt for
// those two. The investigation-JSON and both GeoJSON endpoints, however,
// are plain JSON API responses with no such header - clicking those links
// used to just open the raw JSON inline in a new tab instead of
// downloading anything, even though the buttons say "Download". This
// helper builds a real file client-side (via a Blob + a throwaway <a
// download> element) so all five buttons behave the same way. For the
// investigation JSON specifically, this also sidesteps an unnecessary
// second network round-trip: the exact data already sitting in this page's
// `investigation` prop is guaranteed to match what's on screen, so we
// download that directly instead of re-fetching (and risking it not
// matching if a later investigation had since been started elsewhere).
function downloadBlob(filename, blob) {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  a.remove()
  URL.revokeObjectURL(url)
}

function downloadJson(filename, data) {
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' })
  downloadBlob(filename, blob)
}

export default function ReportTab({ investigation, onUpdateInvestigation }) {
  const [reportState, setReportState] = useState({ id: null, html: '', error: null })
  const [downloadError, setDownloadError] = useState(null)

  const reportId = `${investigation.id}/${investigation.decisions?.[0]?.at}/${investigation.decisions?.length}` // the report lists the decisions
  const loading = reportState.id !== reportId
  const html = reportState.id === reportId ? reportState.html : ''
  const reportError = reportState.id === reportId ? reportState.error : null

  useEffect(() => {
    let cancelled = false
    api.getReportMarkdown(investigation.id).then(md => {
      if (!cancelled) {
        setReportState({
          id: reportId,
          html: marked.parse(md, { renderer: SAFE_MARKED_RENDERER }),
          error: null,
        })
      }
    }).catch((err) => {
      if (!cancelled) {
        setReportState({
          id: reportId,
          html: '',
          error: err?.response?.data?.detail || 'Could not load investigation report from the backend.',
        })
      }
    })
    return () => { cancelled = true }
  }, [investigation.id, reportId])

  const handleDownloadJson = () => {
    setDownloadError(null)
    downloadJson(`investigation_${investigation.id}.json`, investigation)
  }

  const handleDownloadGeojson = (label, fetcher, filename) => async () => {
    setDownloadError(null)
    try {
      const geojson = await fetcher(investigation.id)
      downloadJson(filename, geojson)
    } catch (e) {
      setDownloadError(`Couldn't download ${label}: ${e.response?.data?.detail || e.message}`)
    }
  }

  const extractBlobErrorDetail = async (err) => {
    const rawData = err?.response?.data
    if (rawData instanceof Blob && rawData.size < 16384) {
      try {
        const text = await rawData.text()
        const parsed = JSON.parse(text)
        if (parsed?.detail) return String(parsed.detail)
      } catch (error) {
        console.warn('The server\'s error message could not be read', error)
      }
    }
    return rawData?.detail || err?.message || 'Request failed'
  }

  const handleDownloadBlob = (label, fetcher, filename) => async () => {
    setDownloadError(null)
    try {
      const blob = await fetcher(investigation.id)
      downloadBlob(filename, blob)
    } catch (e) {
      const detail = await extractBlobErrorDetail(e)
      setDownloadError(`Couldn't download ${label}: ${detail}`)
    }
  }

  return (
    <div>
      <div className="section-head">
        <div>
          <h1 className="page-title">Investigation report</h1>
        </div>
      </div>

      <div className="report-meta-strip">
        <span><strong>Investigation:</strong> #{investigation.id}</span>
        <span><strong>Type:</strong> {plainStatus(investigation.mode || 'investigation')}</span>
        <span><strong>Verdict:</strong> {investigation.satellite?.scene_classification?.label || 'Unknown'}</span>
        <span><strong>Ship ranking:</strong> {plainStatus(investigation.ais_summary?.attribution_status || 'Unknown')}</span>
      </div>

      <div className="report-toolbar">
        <button
          type="button"
          className="btn-secondary"
          onClick={handleDownloadBlob('PDF report', api.downloadReportPdf, `investigation_${investigation.id}.pdf`)}
        >
          Download PDF
        </button>
        <button type="button" className="btn-secondary" onClick={handleDownloadJson}>
          Download JSON
        </button>
        <button
          type="button"
          className="btn-secondary"
          onClick={handleDownloadBlob('vessel ranking (CSV)', api.downloadVesselsCsv, `vessels_${investigation.id}.csv`)}
        >
          Download vessel ranking (CSV)
        </button>
        {investigation.satellite.geometry && (
          <button
            type="button"
            className="btn-secondary"
            onClick={handleDownloadGeojson('spill polygon', api.getSpillPolygonGeojson, `spill_polygon_${investigation.id}.geojson`)}
          >
            Download spill polygon (GeoJSON)
          </button>
        )}
        {investigation.candidates.length > 0 && (
          <button
            type="button"
            className="btn-secondary"
            onClick={handleDownloadGeojson('vessel tracks', api.getVesselTracksGeojson, `vessel_tracks_${investigation.id}.geojson`)}
          >
            Download vessel tracks (GeoJSON)
          </button>
        )}
        <button
          type="button"
          className="btn-secondary"
          onClick={() => window.print()}
        >
          Print report
        </button>
      </div>

      <CaseDecision key={investigation.id} investigation={investigation} onUpdateInvestigation={onUpdateInvestigation} />

      {downloadError && <p className="report-download-error">{downloadError}</p>}

      {loading ? (
        <p style={{ color: 'var(--text-muted)' }}>Generating report…</p>
      ) : reportError ? (
        <p className="report-download-error">{reportError}</p>
      ) : (
        <div className="report-doc" dangerouslySetInnerHTML={{ __html: html }} />
      )}
    </div>
  )
}
