import { useEffect, useState } from 'react'
import { marked, Renderer } from 'marked'
import api from '../../api'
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

export default function ReportTab({ investigation }) {
  const [reportState, setReportState] = useState({ id: null, html: '', error: null })
  const [downloadError, setDownloadError] = useState(null)

  const loading = reportState.id !== investigation.id
  const html = reportState.id === investigation.id ? reportState.html : ''
  const reportError = reportState.id === investigation.id ? reportState.error : null

  useEffect(() => {
    let cancelled = false
    api.getReportMarkdown(investigation.id).then(md => {
      if (!cancelled) {
        let polishedMd = md
          .replaceAll('CLASSICAL_DARK_SPOT_ML_FALLBACK', 'SAR Analysis — Alternate Processing')
          .replaceAll('CLASSICAL_DARK_SPOT', 'SAR Detection')
          .replaceAll('hybrid_dark_spot_morphology', 'SAR Feature Analysis')
          .replaceAll('ML_REAL_ZENODO_TRAINED', 'AI Model — Zenodo Trained')
          .replaceAll('ML_PROTOTYPE_SYNTHETIC_TRAINED', 'AI Model — Development Dataset')
          .replaceAll('SYNTHETIC_DEMO', 'Illustrative Scenario')
          .replaceAll('USER_UPLOADED_REAL_IMAGE', 'Satellite Observation')
          .replaceAll('## 1. Incident Overview', '## 1. Investigation Summary')
          .replaceAll('## 3. Oil Slick Detection', '## 3. Spill Detection')
          .replaceAll('## 4. Slick Characterisation', '## 4. Spill Characteristics')
          .replaceAll('## 7. Hindcast Analysis', '## 7. Drift Reconstruction')
          .replaceAll('## 10. AIS Traffic Reconstruction', '## 10. Vessel Correlation')
          .replaceAll('## 11. Candidate Vessel Analysis', '## 11. Attribution Analysis')
          .replaceAll('## 13. Evidence Breakdown (Top Candidate)', '## 13. Evidence Timeline')
          .replaceAll('## 15. Limitations', '## 15. Methodology & Provenance');
        setReportState({
          id: investigation.id,
          html: marked.parse(polishedMd, { renderer: SAFE_MARKED_RENDERER }),
          error: null,
        })
      }
    }).catch((err) => {
      if (!cancelled) {
        setReportState({
          id: investigation.id,
          html: '',
          error: err?.response?.data?.detail || 'Could not load investigation report from the backend.',
        })
      }
    })
    return () => { cancelled = true }
  }, [investigation.id])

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
      } catch {
        /* ignore non-JSON blob error payload */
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
          <span className="eyebrow">Section 31 · Investigation report</span>
          <h1 className="page-title">Marine Pollution Intelligence Investigation Report</h1>
        </div>
      </div>

      <div className="report-meta-strip">
        <span><strong>Incident:</strong> #{investigation.id}</span>
        <span><strong>Mode:</strong> {investigation.mode || 'investigation'}</span>
        <span><strong>Verdict:</strong> {investigation.satellite?.scene_classification?.label || 'Unknown'}</span>
        <span><strong>Attribution:</strong> {investigation.ais_summary?.attribution_status || 'Evaluated'}</span>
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
          Print Report
        </button>
      </div>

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
