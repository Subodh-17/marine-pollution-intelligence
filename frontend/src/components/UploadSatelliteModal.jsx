import { useRef, useState } from 'react'
import { useDialogA11y } from '../lib/useDialogA11y'

export default function UploadSatelliteModal({ onClose, onSubmit }) {
  const fileRef = useRef(null)
  const timeRef = useRef(null)
  const orderRef = useRef(null)
  const shipsRef = useRef(null)
  const dialogRef = useRef(null)
  const [fileName, setFileName] = useState(null)
  const [detector, setDetector] = useState('auto')
  const [isSentinel1, setIsSentinel1] = useState(false)
  const [busy, setBusy] = useState(false)
  // A synchronous, render-independent guard against a second submit firing
  // before React has re-rendered the button as `disabled` - `busy` (state)
  // only takes effect on the NEXT render, so two clicks (or one real click
  // plus a stray duplicate, e.g. a fast double-click or an Enter-key repeat)
  // arriving in the same tick could otherwise both pass the `disabled`
  // check and both call `onSubmit`. A ref updates immediately, with no
  // render in between, so the second call is rejected synchronously - this
  // is what actually guarantees one click produces exactly one upload
  // request, with the `busy` state still driving the visible disabled/label
  // change for the user.
  const submittingRef = useRef(false)

  useDialogA11y(dialogRef, () => {
    if (!busy) onClose()
  })

  return (
    <>
      <div className="drawer-backdrop" onClick={() => { if (!busy) onClose() }} />
      <div
        ref={dialogRef}
        tabIndex={-1}
        className="panel modal-dialog-panel"
        role="dialog"
        aria-modal="true"
        aria-labelledby="upload-satellite-title"
        style={{
          position: 'fixed', top: '50%', left: '50%', transform: 'translate(-50%,-50%)',
          zIndex: 902, width: 460, maxWidth: '92vw',
        }}>
        <h3 id="upload-satellite-title" style={{ marginTop: 0, fontFamily: 'var(--font-display)' }}>Use a real satellite image</h3>
        <p style={{ fontSize: 12.5, color: 'var(--text-secondary)', lineHeight: 1.6 }}>
          Upload a Sentinel-1 radar (SAR) image. A single-band image never gets more than “needs human review”: only a
          two-band (VV and VH) image can get an oil verdict. This runs the same detection → geometry → drift
          pipeline as the demo, on your actual image instead of the synthetic scene. Vessels are
          ranked only if you add a ship file below that covers the same place and time. Embedded geographic
          GeoTIFF metadata is used when available. Without a latitude/longitude (EPSG:4326) or UTM (WGS 84) position in the file,
          as in the samples below, you get the oil check but no area in km², coordinates or drift.
        </p>

        <input
          ref={fileRef}
          type="file"
          aria-label="Upload SAR GeoTIFF or PNG image"
          accept=".tif,.tiff,.geotiff,.png,.jpg,.jpeg,.webp"
          disabled={busy}
          onChange={e => {
            setFileName(e.target.files[0]?.name || null)
            setIsSentinel1(false)
            orderRef.current.value = '' // the order belongs to one file
          }}
          style={{ margin: '10px 0', fontSize: 12.5, color: 'var(--text-secondary)' }}
        />

        <label style={{ display: 'flex', alignItems: 'center', gap: 8, minHeight: 28, fontSize: 12.5, margin: '0 0 10px', cursor: 'pointer' }}>
          <input type="checkbox" style={{ width: 16, height: 16, flexShrink: 0 }} checked={isSentinel1} disabled={busy || !fileName} onChange={e => setIsSentinel1(e.target.checked)} />
          This is a Sentinel-1 radar image, not a photo, map or other picture
        </label>

        <label htmlFor="image-taken-at" style={{ display: 'block', fontSize: 12.5, fontWeight: 600 }}>Image taken at (UTC)</label>
        <input
          ref={timeRef}
          id="image-taken-at"
          type="datetime-local"
          aria-describedby="image-taken-at-help"
          min="1978-01-01T00:00"
          max={new Date().toISOString().slice(0, 16)}
          disabled={busy}
          style={{ margin: '4px 0', fontSize: 12.5 }}
        />
        <p id="image-taken-at-help" style={{ fontSize: 11.5, color: 'var(--text-secondary)', lineHeight: 1.5, margin: '0 0 10px' }}>
          Leave this empty if the file still has its original Sentinel-1 name, which holds the time. If the time
          is unknown, you get no weather, drift or age.
        </p>

        <label htmlFor="channel-order" style={{ display: 'block', fontSize: 12.5, fontWeight: 600 }}>Channel order (two-channel files)</label>
        <select
          ref={orderRef}
          id="channel-order"
          aria-describedby="channel-order-help"
          disabled={busy}
          style={{ margin: '4px 0', fontSize: 12.5 }}
        >
          <option value="">Read it from the file</option>
          <option value="VV,VH">VV first, then VH</option>
          <option value="VH,VV">VH first, then VV</option>
        </select>
        <p id="channel-order-help" style={{ fontSize: 11.5, color: 'var(--text-secondary)', lineHeight: 1.5, margin: '0 0 10px' }}>
          If the file does not name its channels, choose the order here. Only choose it if you know it: with the wrong
          order, a real spill can be missed.
        </p>

        <label htmlFor="ship-file" style={{ display: 'block', fontSize: 12.5, fontWeight: 600 }}>Ship positions (AIS), optional</label>
        <input
          ref={shipsRef}
          id="ship-file"
          type="file"
          accept=".csv"
          aria-describedby="ship-file-help"
          disabled={busy}
          style={{ margin: '4px 0', fontSize: 12.5, color: 'var(--text-secondary)' }}
        />
        <p id="ship-file-help" style={{ fontSize: 11.5, color: 'var(--text-secondary)', lineHeight: 1.5, margin: '0 0 10px' }}>
          A CSV with MMSI, date and time (UTC), latitude and longitude, such as a MarineCadastre export. Write dates
          as 2019-01-31 05:12:00. Ships are compared only if the image has a position and a time, shows oil, and your
          file covers that place and time. A match is a lead, not proof. The file is deleted after the check; only
          the ranked ships are saved with the result.
        </p>

        <div style={{ margin: '10px 0 14px', padding: '10px 12px', background: 'var(--bg-inset)', borderRadius: 6, border: '1px solid var(--border-hairline)' }}>
          <div style={{ fontSize: 11, fontWeight: 600, color: 'var(--text-secondary)', marginBottom: 8, textTransform: 'uppercase', letterSpacing: '0.04em' }}>
            Or analyze a bundled sample SAR scene:
          </div>
          <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 6 }}>
            <button
              type="button"
              className="btn-secondary"
              style={{ fontSize: 11, padding: '6px 8px', textAlign: 'left', cursor: 'pointer' }}
              disabled={busy}
              onClick={() => {
                if (submittingRef.current) return
                submittingRef.current = true
                setBusy(true)
                onSubmit(null, {
                  detector,
                  sampleName: 'demo_oil_scene_03.tif',
                  allowFallback: detector === 'ml' ? false : undefined,
                })
                  .finally(() => {
                    submittingRef.current = false
                    setBusy(false)
                  })
              }}
            >
              Oil Spill (Zenodo SAR · Real)
            </button>
            <button
              type="button"
              className="btn-secondary"
              style={{ fontSize: 11, padding: '6px 8px', textAlign: 'left', cursor: 'pointer' }}
              disabled={busy}
              onClick={() => {
                if (submittingRef.current) return
                submittingRef.current = true
                setBusy(true)
                onSubmit(null, {
                  detector,
                  sampleName: 'demo_oil_scene_01.tif',
                  allowFallback: detector === 'ml' ? false : undefined,
                })
                  .finally(() => {
                    submittingRef.current = false
                    setBusy(false)
                  })
              }}
            >
              Oil Scene (Synthetic)
            </button>
            <button
              type="button"
              className="btn-secondary"
              style={{ fontSize: 11, padding: '6px 8px', textAlign: 'left', cursor: 'pointer' }}
              disabled={busy}
              onClick={() => {
                if (submittingRef.current) return
                submittingRef.current = true
                setBusy(true)
                onSubmit(null, {
                  detector,
                  sampleName: 'demo_lookalike_scene_01.tif',
                  allowFallback: detector === 'ml' ? false : undefined,
                })
                  .finally(() => {
                    submittingRef.current = false
                    setBusy(false)
                  })
              }}
            >
              Lookalike (Synthetic)
            </button>
            <button
              type="button"
              className="btn-secondary"
              style={{ fontSize: 11, padding: '6px 8px', textAlign: 'left', cursor: 'pointer' }}
              disabled={busy}
              onClick={() => {
                if (submittingRef.current) return
                submittingRef.current = true
                setBusy(true)
                onSubmit(null, {
                  detector,
                  sampleName: 'demo_no_oil_scene_01.tif',
                  allowFallback: detector === 'ml' ? false : undefined,
                })
                  .finally(() => {
                    submittingRef.current = false
                    setBusy(false)
                  })
              }}
            >
              Clean Water (No-Oil · Synthetic)
            </button>
          </div>
        </div>

        <div style={{ display: 'flex', gap: 14, margin: '10px 0', fontSize: 12 }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: 6, cursor: 'pointer' }}>
            <input type="radio" name="detector" checked={detector === 'auto'} onChange={() => setDetector('auto')} />
            Auto (Recommended)
          </label>
          <label style={{ display: 'flex', alignItems: 'center', gap: 6, cursor: 'pointer' }}>
            <input type="radio" name="detector" checked={detector === 'ml'} onChange={() => setDetector('ml')} />
            Real ML (Dual-Pol VV/VH)
          </label>
          <label style={{ display: 'flex', alignItems: 'center', gap: 6, cursor: 'pointer' }}>
            <input type="radio" name="detector" checked={detector === 'classical'} onChange={() => setDetector('classical')} />
            Classical SAR
          </label>
        </div>
        {detector === 'auto' && (
          <p style={{ fontSize: 11.5, color: 'var(--text-secondary)', lineHeight: 1.5, margin: '4px 0 10px' }}>
            Auto Mode: Inspects input and executes deep learning ML on dual-polarization (VV+VH) images, or Classical SAR detection for single-band images.
          </p>
        )}
        {detector === 'ml' && (
          <p style={{ fontSize: 11.5, color: 'var(--signal-amber)', lineHeight: 1.5, margin: '4px 0 10px' }}>
            Strict ML Mode: Runs trained deep learning models (SpillUNet + SceneClassifierV2; provenance: ML_REAL_ZENODO_TRAINED). Requires dual-polarization (VV+VH) SAR input.
          </p>
        )}
        {detector === 'classical' && (
          <p style={{ fontSize: 11.5, color: 'var(--text-secondary)', lineHeight: 1.5, margin: '4px 0 10px' }}>
            Classical SAR Mode: Literature-standard dark-spot adaptive thresholding, morphological filtering, and texture analysis (heuristic scores).
          </p>
        )}

        <div style={{ display: 'flex', gap: 10, marginTop: 16, justifyContent: 'flex-end' }}>
          <button className="btn-secondary" onClick={onClose} disabled={busy}>Cancel</button>
          <button
            className="btn-run-demo"
            disabled={!fileName || !isSentinel1 || busy}
            onClick={async () => {
              // Synchronous re-entrancy guard (see submittingRef comment
              // above): reject a second call outright, before doing
              // anything else, rather than relying only on the `disabled`
              // attribute which can lag one render behind a fast repeat
              // click.
              if (submittingRef.current) return
              if (!timeRef.current.reportValidity()) return // half-filled reads as empty, so the time would be lost
              submittingRef.current = true
              setBusy(true)
              try {
                await onSubmit(fileRef.current.files[0], {
                  detector,
                  aisFile: shipsRef.current.files[0],
                  observedTime: timeRef.current.value || undefined,
                  channelOrder: orderRef.current.value || undefined,
                  allowFallback: detector === 'ml' ? false : undefined,
                })
              } finally {
                // The modal is typically closed by the parent (via onClose,
                // triggered from onSubmit's own success/failure handling)
                // before this line ever runs, but resetting both the ref
                // and the state here is what keeps this guard correct if
                // the modal instead stays mounted (e.g. onSubmit lets the
                // user retry in place after a genuine failure).
                submittingRef.current = false
                setBusy(false)
              }
            }}
          >
            {busy ? 'Uploading…' : 'Upload & run'}
          </button>
        </div>
      </div>
    </>
  )
}
