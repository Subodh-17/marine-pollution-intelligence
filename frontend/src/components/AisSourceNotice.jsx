// Says when the vessels on screen are simulated or come from the user's own file, or why none were evaluated.
export default function AisSourceNotice({ investigation }) {
  const ais = investigation?.ais_summary || {}
  const simulated = /SYNTHETIC/.test(ais.ais_source || '')
  const ownFile = investigation?.mode === 'real_satellite' && ais.ais_source === 'USER_UPLOADED_CSV'
  if (!simulated && !ownFile && ais.ais_source !== 'NOT_RUN') return null
  return (
    <p className="caveat-note" role="note" style={{ marginTop: 0, marginBottom: 'var(--sp-4)', borderLeftColor: 'var(--signal-amber)' }}>
      {simulated
        ? <><strong>Simulated vessels.</strong> The ships, tracks and scores in this investigation are demo data, not real AIS traffic.</>
        : ownFile
          ? <><strong>Ships from your file.</strong> The ranking compares only the ships in the file you uploaded. A high place is a lead, not proof. A ship that is not in the file, or had its AIS switched off, is not listed.</>
          : ais.reference_dataset}
    </p>
  )
}
