import { useRef, useState } from 'react'
import { useDialogA11y } from '../lib/useDialogA11y'

export default function UploadAisModal({ onClose, onSubmit }) {
  const fileRef = useRef(null)
  const dialogRef = useRef(null)
  const [fileName, setFileName] = useState(null)
  const [busy, setBusy] = useState(false)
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
        aria-labelledby="upload-ais-title"
        style={{
          position: 'fixed', top: '50%', left: '50%', transform: 'translate(-50%,-50%)',
          zIndex: 902, width: 440, maxWidth: '92vw',
        }}>
        <h3 id="upload-ais-title" style={{ marginTop: 0, fontFamily: 'var(--font-display)' }}>Use your own AIS data</h3>
        <p style={{ fontSize: 12.5, color: 'var(--text-secondary)', lineHeight: 1.6 }}>
          Upload a MarineCadastre-format AIS CSV (or any CSV with MMSI / timestamp / lat / lon
          columns — common header aliases are auto-detected). The file is run against the built-in
          demo slick, which is not a real spill, so no ship is ranked as a suspect.
        </p>
        <input
          ref={fileRef}
          type="file"
          accept=".csv"
          disabled={busy}
          onChange={e => setFileName(e.target.files[0]?.name || null)}
          style={{ margin: '12px 0', fontSize: 12.5, color: 'var(--text-secondary)' }}
        />
        <div style={{ display: 'flex', gap: 10, marginTop: 16, justifyContent: 'flex-end' }}>
          <button className="btn-secondary" onClick={onClose} disabled={busy}>Cancel</button>
          <button
            className="btn-run-demo"
            disabled={!fileName || busy}
            onClick={async () => {
              if (submittingRef.current) return
              submittingRef.current = true
              setBusy(true)
              try {
                await onSubmit(fileRef.current.files[0])
              } finally {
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
