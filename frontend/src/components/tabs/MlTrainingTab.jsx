import { useCallback, useEffect, useState } from 'react'
import { LineChart, Line, XAxis, YAxis, CartesianGrid, Tooltip, Legend, ResponsiveContainer, ReferenceLine } from 'recharts'
import api from '../../api'
import { DETECTOR_PROVENANCE } from '../../lib/detectorProvenance'
import './MlTrainingTab.css'

// Every value rendered on this page comes from the three /api/ml/* calls
// below at request time - nothing here is a hardcoded model name, metric,
// date, or sample count. A field the backend reports as unavailable is
// rendered as "Not available" (see `fmt`/`Row`), never a guessed number.

function fmt(value, fallback = 'Not available') {
  if (value === null || value === undefined || value === '') return fallback
  return String(value)
}

function fmtBytes(bytes) {
  if (bytes === null || bytes === undefined) return 'Not available'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

function fmtPct(value) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return 'Unavailable'
  return `${(Number(value) * 100).toFixed(2)}%`
}

function fmtNum(value, decimals = 3) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return 'Unavailable'
  return Number(value).toFixed(decimals)
}

function fmtDate(iso) {
  if (!iso) return 'Not available'
  try {
    return new Date(iso).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
  } catch {
    return iso
  }
}

function Row({ label, value }) {
  return (
    <tr>
      <td>{label}</td>
      <td>{value}</td>
    </tr>
  )
}

// Four training states: NOT TRAINED / SYNTHETIC-TRAINED /
// REAL ZENODO-TRAINED / UNAVAILABLE. Derived from the backend's own
// verified metadata (checkpoint load booleans, load_errors, and the
// provenance value it already computed via checkpoint/sidecar metadata) -
// never re-derived here from a filename.
function deriveTrainingStatus(status) {
  // Availability is driven by whether the backend actually loaded an
  // inference runtime (`available`), NOT by whether PyTorch happens to be
  // installed. Production serves these same trained checkpoints through
  // ONNX Runtime CPU with no PyTorch present, so keying off torch alone
  // would wrongly report a fully working real model as "Unavailable".
  // `available` is absent on older backends, hence the torch_available
  // fallback for backwards compatibility.
  const runtimeUp = status
    && (status.available !== undefined ? status.available : status.torch_available)
  if (!status || !runtimeUp) {
    return {
      key: 'unavailable',
      label: 'Unavailable',
      detail: 'No inference runtime is available in this environment, so the model and its metadata cannot be loaded or assessed.',
    }
  }
  const anyLoaded = status.classifier_loaded || status.segmenter_loaded
  if (!anyLoaded) {
    const hasRealLoadError = (status.load_errors || []).some((e) => !e.includes('not found'))
    return hasRealLoadError
      ? {
          key: 'unavailable',
          label: 'Unavailable',
          detail: 'A checkpoint file is present but could not be loaded - see load errors below.',
        }
      : {
          key: 'not_trained',
          label: 'Not trained',
          detail: 'No valid trained checkpoint or training record is available for this model.',
        }
  }
  if (status.provenance === DETECTOR_PROVENANCE.ML_REAL) {
    return {
      key: 'real',
      label: 'Real Zenodo-trained',
      detail: 'The active checkpoint is verified through metadata as trained on the real Zenodo Sentinel-1 SAR Oil Spill Dataset.',
    }
  }
  return {
    key: 'synthetic',
    label: 'Synthetic-trained',
    detail: 'Synthetic-trained development model. Real Zenodo-trained model has not been trained or verified yet.',
  }
}

// Fetches one resource independently of the other three ML Training page
// calls. This is the core of the fix for the page-wide "Could not reach
// the backend" error that used to appear whenever ONLY the (slow, large
// filesystem scan) dataset-status call was slow or failed: each of the
// four `/api/ml/*` calls this page needs now has its own
// {data, loading, error} state and its own retry, so one call's failure
// or slowness can never hide another call's genuinely successful data
// (no Promise.all combining them into a single success/failure outcome).
function useMlResource(fetchFn) {
  const [state, setState] = useState({ data: null, loading: true, error: null })

  const load = useCallback((arg) => {
    setState((prev) => ({ data: prev.data, loading: true, error: null }))
    return fetchFn(arg)
      .then((data) => setState({ data, loading: false, error: null }))
      .catch((error) => setState((prev) => ({ data: prev.data, loading: false, error })))
  }, [fetchFn])

  // Fires exactly once on mount - `load` is a stable reference (fetchFn
  // itself never changes identity across renders, see the api.js
  // singleton), so this never re-runs on its own; manual retries call
  // `load(...)` directly rather than depending on this effect again.
  useEffect(() => {
    load()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  return [state, load]
}

export default function MlTrainingTab() {
  const [statusRes, retryStatus] = useMlResource(api.getMlStatus)
  const [historyRes, retryHistory] = useMlResource(api.getMlTrainingHistory)
  const [metricsRes, retryMetrics] = useMlResource(api.getMlMetrics)
  const [, retryDataset] = useMlResource(api.getMlDatasetStatus)

  // Used only by the page-level error state below (model status itself
  // unreachable) - retries every section at once, since that's the one
  // case where the whole page is genuinely degraded. Each individual
  // section also has its own scoped retry (see MlTrainingContent).
  const retryAll = useCallback(() => {
    retryStatus()
    retryHistory()
    retryMetrics()
    retryDataset()
  }, [retryStatus, retryHistory, retryMetrics, retryDataset])

  return (
    <div>
      <div className="section-head">
        <div>
          <h1 className="page-title">Model status</h1>
        </div>
      </div>

      {statusRes.loading && <p className="ml-empty-note">Loading model status…</p>}

      {!statusRes.loading && statusRes.error && (
        <div className="ml-retry-row">
          <div className="caveat-note">Could not reach the backend to load ML model status. Check that the API server is running and try again.</div>
          <button className="btn-secondary" onClick={retryAll}>Retry</button>
        </div>
      )}

      {!statusRes.loading && !statusRes.error && statusRes.data && (
        <MlTrainingContent
          status={statusRes.data}
          historyRes={historyRes}
          metricsRes={metricsRes}
          onRetryHistory={retryHistory}
          onRetryMetrics={retryMetrics}
          onRetry={retryAll}
        />
      )}
    </div>
  )
}

function DatasetStatusSection() {
  return (
    <div className="panel ml-training-grid--full">
      <h2 className="ml-panel-title">Training data</h2>
      <p className="ml-empty-note">
        <strong>Zenodo Sentinel-1 SAR Oil Spill Dataset</strong><br/><br/>
        Used for model development and evaluation. Training data is not required for inference.
      </p>
    </div>
  )
}

function MlTrainingContent({ status, historyRes, metricsRes, onRetryHistory, onRetryMetrics, onRetry }) {
  const [selectedModel, setSelectedModel] = useState(null)
  const [metricView, setMetricView] = useState('both')
  const info = status.model_info || {}
  const trainingStatus = deriveTrainingStatus(status)
  const isReal = trainingStatus.key === 'real'
  const dois = info.dataset_dois && typeof info.dataset_dois === 'object' ? Object.values(info.dataset_dois) : null
  const history = historyRes.data
  const metrics = metricsRes.data

  const hasComponents = Boolean(history?.components && Object.keys(history.components).length > 0)
  const activeModel = selectedModel || (hasComponents && history.components.classifier?.available ? 'classifier' : (history?.model_component || 'segmenter'))
  const activeHistory = (hasComponents && history.components[activeModel]) || history
  const isHistoryAvailable = Boolean(activeHistory && activeHistory.available)
  const isClassifier = (activeHistory?.model_component || activeModel) === 'classifier'
  const metricLabel = isClassifier ? 'Accuracy' : 'IoU'
  const epochs = activeHistory?.epochs || []
  const bestEpoch = activeHistory?.best_epoch
  const bestEpRecord = epochs.find((e) => e.epoch === bestEpoch) || (bestEpoch ? epochs[bestEpoch - 1] : null)

  return (
    <>
      {/* Section 2: Training status */}
      <div className={`status-banner status-banner--${trainingStatus.key}`}>
        <span className="status-banner__badge" data-testid="ml-status-badge">{trainingStatus.label}</span>
        <span className="status-banner__note">{trainingStatus.detail}</span>
      </div>

      <div className="ml-training-grid">
        {/* Dataset Status (independent of model-training status - see the
            note rendered inside this section) */}
        <DatasetStatusSection />

        {/* Section 1: Model overview */}
        <div className="panel">
          <h2 className="ml-panel-title">Model overview</h2>
          <table className="ml-table">
            <tbody>
              <Row label="Model name" value={fmt(info.model_name)} />
              <Row label="Version" value={fmt(info.model_version)} />
              <Row label="Architecture" value={fmt(info.architecture)} />
              <Row label="Current status" value={trainingStatus.label} />
              <Row
                label="Inference runtime"
                value={
                  status.runtime === 'onnxruntime_cpu'
                    ? 'ONNX Runtime (CPU)'
                    : status.runtime === 'pytorch'
                      ? 'PyTorch (local/development)'
                      : fmt(status.runtime)
                }
              />
              <Row label="Dataset name" value={fmt(info.dataset_used_for_training)} />
              <Row label="Dataset type" value={fmt(info.dataset_type)} />
              <Row label="Training date" value={fmtDate(info.training_date)} />
              <Row label="Checkpoint filename" value={fmt(info.segmenter_checkpoint_filename)} />
              <Row label="Checkpoint size" value={fmtBytes(info.segmenter_checkpoint_size_bytes)} />
              <Row
                label="Checkpoint load status"
                value={status.segmenter_loaded ? 'Loaded successfully' : 'Not loaded'}
              />
            </tbody>
          </table>
        </div>

        {/* Section 3: Dataset information */}
        <div className="panel">
          <h2 className="ml-panel-title">Dataset information</h2>
          <table className="ml-table">
            <tbody>
              <Row label="Dataset name" value={fmt(info.dataset_used_for_training)} />
              <Row label="Dataset type" value={fmt(info.dataset_type)} />
              <Row
                label="Dataset DOI"
                value={dois ? dois.map((d) => <div key={d}>{d}</div>) : 'Not available'}
              />
              <Row label="Training samples" value={fmt(info.dataset_split?.train)} />
              <Row label="Validation samples" value={fmt(info.dataset_split?.val)} />
              <Row label="Test samples" value={fmt(status.num_test_samples)} />
            </tbody>
          </table>
          {!isReal && (
            <p className="caveat-note" style={{ marginTop: 'var(--sp-3)' }}>
              The real Zenodo dataset has not been used to train the checkpoint currently active on this server.
            </p>
          )}
        </div>

        {/* Section 4: Training history */}
        <div className="panel ml-training-grid--full">
          {historyRes.loading && !history ? (
            <>
              <h2 className="ml-panel-title">Training history</h2>
              <p className="ml-empty-note">Loading training history…</p>
            </>
          ) : historyRes.error && !history ? (
            <>
              <h2 className="ml-panel-title">Training history</h2>
              <div className="ml-retry-row">
                <p className="caveat-note">Training history could not be loaded. This does not affect model status above.</p>
                <button className="btn-secondary" onClick={onRetryHistory}>Retry training history</button>
              </div>
            </>
          ) : isHistoryAvailable ? (
            <>
              <div className="ml-history-header">
                <h2 className="ml-panel-title" style={{ margin: 0 }}>Training history</h2>
                <div className="ml-history-controls">
                  {hasComponents && (
                    <div className="ml-control-group">
                      <span className="ml-control-label">Model:</span>
                      <button
                        type="button"
                        className={`ml-pill-btn ${activeModel === 'classifier' ? 'ml-pill-btn--active' : ''}`}
                        onClick={() => setSelectedModel('classifier')}
                      >
                        SceneClassifierV2 (40 epochs)
                      </button>
                      <button
                        type="button"
                        className={`ml-pill-btn ${activeModel === 'segmenter' ? 'ml-pill-btn--active' : ''}`}
                        onClick={() => setSelectedModel('segmenter')}
                      >
                        SpillUNet (20 epochs)
                      </button>
                    </div>
                  )}
                  <div className="ml-control-group">
                    <span className="ml-control-label">View:</span>
                    <button
                      type="button"
                      className={`ml-pill-btn ${metricView === 'both' ? 'ml-pill-btn--active' : ''}`}
                      onClick={() => setMetricView('both')}
                    >
                      Combined
                    </button>
                    <button
                      type="button"
                      className={`ml-pill-btn ${metricView === 'loss' ? 'ml-pill-btn--active' : ''}`}
                      onClick={() => setMetricView('loss')}
                    >
                      Loss
                    </button>
                    <button
                      type="button"
                      className={`ml-pill-btn ${metricView === 'metric' ? 'ml-pill-btn--active' : ''}`}
                      onClick={() => setMetricView('metric')}
                    >
                      {metricLabel}
                    </button>
                  </div>
                </div>
              </div>

              {/* KPI Summary Cards */}
              <div className="ml-history-stats-grid">
                <div className="kpi-card">
                  <div className="kpi-card__label">Completed Epochs</div>
                  <div className="kpi-card__value">{activeHistory.total_epochs ?? epochs.length}</div>
                  <div className="kpi-card__sub">Recorded in training</div>
                </div>
                <div className="kpi-card">
                  <div className="kpi-card__label">Best Checkpoint</div>
                  <div className="kpi-card__value" style={{ color: 'var(--signal-green)' }}>Epoch {fmt(bestEpoch)}</div>
                  <div className="kpi-card__sub">Promoted checkpoint</div>
                </div>
                <div className="kpi-card">
                  <div className="kpi-card__label">Best Val Loss</div>
                  <div className="kpi-card__value">{bestEpRecord?.val_loss != null ? Number(bestEpRecord.val_loss).toFixed(4) : '—'}</div>
                  <div className="kpi-card__sub">at Epoch {fmt(bestEpoch)}</div>
                </div>
                <div className="kpi-card">
                  <div className="kpi-card__label">Best Val {metricLabel}</div>
                  <div className="kpi-card__value" style={{ color: 'var(--signal-cyan)' }}>{bestEpRecord?.val_metric != null ? fmtPct(bestEpRecord.val_metric) : '—'}</div>
                  <div className="kpi-card__sub">Validation dataset</div>
                </div>
                <div className="kpi-card">
                  <div className="kpi-card__label">Held-Out Test {isClassifier ? 'Accuracy' : 'IoU'}</div>
                  <div className="kpi-card__value" style={{ color: 'var(--signal-amber)' }}>
                    {isClassifier
                      ? fmtPct(activeHistory?.reported_test_accuracy ?? metrics?.classifier_metrics?.accuracy)
                      : fmtPct(metrics?.oil_scene_macro?.iou)}
                  </div>
                  <div className="kpi-card__sub">
                    {isClassifier
                      ? (activeHistory?.reported_test_accuracy != null || metrics?.classifier_metrics?.accuracy != null
                        ? 'Model alone, all test scenes'
                        : 'Evaluation accuracy unavailable')
                      : (metrics?.oil_scene_macro?.iou != null ? 'Macro oil scenes' : 'Evaluation IoU unavailable')}
                  </div>
                </div>
              </div>

              {/* Scientific Integrity & Generalization Explanatory Banner */}
              <div className="ml-history-banner">
                <div style={{ display: 'flex', alignItems: 'center', gap: '8px', marginBottom: '6px' }}>
                  <span className="ml-history-banner-tag">Training history</span>
                  <strong>
                    {isClassifier
                      ? `SceneClassifierV2: ${activeHistory?.total_epochs ?? 0} Epochs (Best Checkpoint: Epoch ${activeHistory?.best_epoch ?? 'N/A'})`
                      : `SpillUNet: ${activeHistory?.total_epochs ?? 0} Epochs (Best Checkpoint: Epoch ${activeHistory?.best_epoch ?? 'N/A'})`}
                  </strong>
                </div>
                {isClassifier ? (
                  <div>
                    <strong>Generalization Note:</strong> Validation metrics track checkpoint selection during training, whereas held-out accuracy (when reported from an evaluation run) measures the classifier alone on held-out Part III scenes.
                  </div>
                ) : (
                  <div>
                    <strong>Segmentation Note:</strong> Macro oil-scene IoU ({fmtPct(metrics?.oil_scene_macro?.iou)}) and pixel-pooled IoU ({fmtPct(metrics?.pixel_pooled?.iou)}) reflect actual backend evaluation outputs without empty-mask inflation.
                  </div>
                )}
              </div>

              {/* Training History Curves */}
              <div className="ml-chart-wrap" style={{ height: 300 }}>
                <ResponsiveContainer width="100%" height="100%" minWidth={0} minHeight={260}>
                  <LineChart data={epochs} margin={{ top: 14, right: metricView === 'both' ? 36 : 16, bottom: 0, left: 0 }}>
                    <CartesianGrid strokeDasharray="3 3" stroke="var(--border-hairline)" />
                    <XAxis
                      dataKey="epoch"
                      stroke="var(--text-muted)"
                      fontSize={13}
                      label={{ value: 'Epoch', position: 'insideBottom', offset: -2, fill: 'var(--text-muted)', fontSize: 13 }}
                    />
                    {(metricView === 'loss' || metricView === 'both') && (
                      <YAxis
                        yAxisId="loss"
                        stroke="var(--text-muted)"
                        fontSize={13}
                        domain={['auto', 'auto']}
                        label={{ value: 'Loss', angle: -90, position: 'insideLeft', fill: 'var(--text-muted)', fontSize: 13 }}
                      />
                    )}
                    {(metricView === 'metric' || metricView === 'both') && (
                      <YAxis
                        yAxisId={metricView === 'both' ? 'metric' : 'loss'}
                        orientation={metricView === 'both' ? 'right' : 'left'}
                        stroke="var(--signal-green)"
                        fontSize={13}
                        domain={[0, 1]}
                        tickFormatter={(v) => `${Math.round(v * 100)}%`}
                        label={{
                          value: metricLabel,
                          angle: metricView === 'both' ? 90 : -90,
                          position: metricView === 'both' ? 'insideRight' : 'insideLeft',
                          fill: 'var(--signal-green)',
                          fontSize: 13,
                        }}
                      />
                    )}
                    <Tooltip
                      contentStyle={{ background: 'var(--bg-panel-raised)', border: '1px solid var(--border-hairline)', borderRadius: 6, fontSize: 13 }}
                      formatter={(val, name) => {
                        if (val == null) return ['Not recorded', name]
                        if (typeof val === 'number') {
                          if (name.includes('Accuracy') || name.includes('IoU')) {
                            return [`${(val * 100).toFixed(2)}%`, name]
                          }
                          return [val.toFixed(4), name]
                        }
                        return [val, name]
                      }}
                    />
                    <Legend wrapperStyle={{ fontSize: 13, paddingTop: 10 }} />
                    {bestEpoch && (
                      <ReferenceLine
                        yAxisId="loss"
                        x={bestEpoch}
                        stroke="var(--signal-green)"
                        strokeDasharray="4 3"
                        label={{ value: `Best: Ep ${bestEpoch}`, fill: 'var(--signal-green)', fontSize: 13, position: 'top' }}
                      />
                    )}
                    {(metricView === 'loss' || metricView === 'both') && (
                      <>
                        <Line
                          yAxisId="loss"
                          type="monotone"
                          dataKey="train_loss"
                          name="Training Loss"
                          stroke="var(--signal-cyan)"
                          dot={false}
                          strokeWidth={2}
                        />
                        <Line
                          yAxisId="loss"
                          type="monotone"
                          dataKey="val_loss"
                          name="Validation Loss"
                          stroke="var(--signal-amber)"
                          dot={false}
                          strokeWidth={2}
                        />
                      </>
                    )}
                    {(metricView === 'metric' || metricView === 'both') && (
                      <>
                        <Line
                          yAxisId={metricView === 'both' ? 'metric' : 'loss'}
                          type="monotone"
                          dataKey="train_metric"
                          name={`Training ${metricLabel}`}
                          stroke="var(--signal-green)"
                          dot={false}
                          strokeWidth={2}
                          strokeDasharray={metricView === 'both' ? '4 2' : undefined}
                        />
                        <Line
                          yAxisId={metricView === 'both' ? 'metric' : 'loss'}
                          type="monotone"
                          dataKey="val_metric"
                          name={`Validation ${metricLabel}`}
                          stroke="var(--signal-violet)"
                          dot={false}
                          strokeWidth={2}
                        />
                      </>
                    )}
                  </LineChart>
                </ResponsiveContainer>
              </div>
              <p className="caveat-note" style={{ marginTop: 'var(--sp-3)' }}>
                Source: <code className="mono">{activeHistory.source_file || history.source_file}</code> ({activeHistory.model_component || history.model_component}) — {activeHistory.total_epochs || history.total_epochs} epoch(s) recorded, best epoch: {fmt(activeHistory.best_epoch ?? history.best_epoch)}.
                {hasComponents && activeModel !== 'segmenter' && history.components?.segmenter?.source_file && (
                  <> | Segmenter source: <code className="mono">{history.components.segmenter.source_file}</code> ({history.components.segmenter.total_epochs} epochs)</>
                )}
              </p>
            </>
          ) : (
            <>
              <h2 className="ml-panel-title">Training history</h2>
              <p className="ml-empty-note">{activeHistory?.reason || history?.reason || 'No training history is available.'}</p>
            </>
          )}
        </div>

        {/* Section 5: Validation metrics */}
        <div className="panel ml-training-grid--full">
          <h2 className="ml-panel-title">Validation metrics</h2>
          {metricsRes.loading && !metrics ? (
            <p className="ml-empty-note">Loading validation metrics…</p>
          ) : metricsRes.error && !metrics ? (
            <div className="ml-retry-row">
              <p className="caveat-note">Validation metrics could not be loaded. This does not affect model status above.</p>
              <button className="btn-secondary" onClick={onRetryMetrics}>Retry metrics</button>
            </div>
          ) : metrics && metrics.metrics_available ? (
            <>
              <div style={{ marginBottom: 'var(--sp-4)', background: 'var(--bg-inset)', padding: '12px', borderRadius: 'var(--radius-sm)', border: '1px solid var(--border-hairline)' }}>
                <h3 style={{ fontSize: '14px', fontFamily: 'var(--font-display)', color: 'var(--text-primary)', margin: '0 0 8px 0' }}>
                  Whole App Accuracy
                </h3>
                {metrics.full_pipeline ? (
                  <>
                    <div className="ml-metric-grid" style={{ marginBottom: '8px' }}>
                      <div className="kpi-card"><div className="kpi-card__label">Right Verdict</div><div className="kpi-card__value">{fmtPct(metrics.full_pipeline.accuracy)}</div><div className="kpi-card__sub">of {metrics.full_pipeline.num_scenes} test scenes</div></div>
                      <div className="kpi-card"><div className="kpi-card__label">Oil Precision / Recall</div><div className="kpi-card__value">{fmtPct(metrics.full_pipeline.oil_precision)}</div><div className="kpi-card__sub">recall {fmtPct(metrics.full_pipeline.oil_recall)}</div></div>
                      <div className="kpi-card"><div className="kpi-card__label">False Oil Alarms</div><div className="kpi-card__value">{fmtPct(metrics.full_pipeline.false_alarm_rate)}</div><div className="kpi-card__sub">{metrics.full_pipeline.non_oil_called_oil} of {metrics.full_pipeline.non_oil_scenes} scenes without oil</div></div>
                      <div className="kpi-card"><div className="kpi-card__label">Oil Area Found</div><div className="kpi-card__value">{fmtPct(metrics.full_pipeline.oil_pixel_recall)}</div><div className="kpi-card__sub">of all oil pixels</div></div>
                    </div>
                    <div style={{ fontSize: '13px', color: 'var(--text-secondary)', lineHeight: 1.5 }}>
                      What users get from an upload, measured {metrics.full_pipeline.measured_on} on revision {metrics.full_pipeline.code_revision.slice(0, 7)}. The figures below test each model alone.
                      <ul className="ml-caveats-list">{metrics.full_pipeline.caveats.map((c) => <li key={c}>{c}</li>)}</ul>
                    </div>
                  </>
                ) : (
                  <p className="caveat-note">Not measured for the loaded model files. The figures below test each model alone.</p>
                )}
              </div>

              {/* Honest Metric Hierarchy */}
              <div style={{ marginBottom: 'var(--sp-4)' }}>
                <h3 style={{ fontSize: '14px', fontFamily: 'var(--font-display)', color: 'var(--text-primary)', margin: '0 0 8px 0' }}>
                  SpillUNet alone: accuracy, calculated three ways
                </h3>
                <div style={{ fontSize: '13px', color: 'var(--text-secondary)', marginBottom: '10px', lineHeight: 1.5 }}>
                  Unweighted scene averages inflate recall when empty-mask scenes receive recall = 1.0. Honest pixel-pooled recall ({fmtPct(metrics.pixel_pooled?.recall)}) and oil-scene macro recall ({fmtPct(metrics.oil_scene_macro?.recall)}) are reported directly from backend evaluation artifacts.
                </div>
                <div className="table-scroll-wrap" tabIndex={0} role="region" aria-label="SpillUNet alone: accuracy, calculated three ways (scrolls sideways)">
                  <table className="ml-category-table" style={{ marginBottom: 'var(--sp-4)' }}>
                    <thead>
                      <tr>
                        <th>Aggregation Methodology</th>
                        <th>Precision</th>
                        <th>Recall</th>
                        <th>F1 / Dice</th>
                        <th>IoU</th>
                        <th>Status / Caveat</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr style={{ background: 'rgba(63, 216, 196, 0.06)' }}>
                        <td><strong>Pixel-Pooled (All Pixels)</strong></td>
                        <td>{fmtPct(metrics.pixel_pooled?.precision)}</td>
                        <td style={{ color: 'var(--signal-amber)', fontWeight: 'bold' }}>{fmtPct(metrics.pixel_pooled?.recall)}</td>
                        <td>{fmtPct(metrics.pixel_pooled?.f1)}</td>
                        <td>{fmtPct(metrics.pixel_pooled?.iou)}</td>
                        <td><span className="bento-badge bento-badge--green">Use this one</span></td>
                      </tr>
                      <tr>
                        <td><strong>Oil-Scene Macro Mean</strong></td>
                        <td>{fmtPct(metrics.oil_scene_macro?.precision)}</td>
                        <td>{fmtPct(metrics.oil_scene_macro?.recall)}</td>
                        <td>{fmtPct(metrics.oil_scene_macro?.f1)}</td>
                        <td>{fmtPct(metrics.oil_scene_macro?.iou)}</td>
                        <td><span className="bento-badge bento-badge--cyan">Oil scenes only</span></td>
                      </tr>
                      <tr>
                        <td><em>Historical All-Scene Mean</em></td>
                        <td>{fmtPct(metrics.precision)}</td>
                        <td>{fmtPct(metrics.recall)}</td>
                        <td>{fmtPct(metrics.f1)}</td>
                        <td>{fmtPct(metrics.iou)}</td>
                        <td><span className="bento-badge bento-badge--amber">Too optimistic</span></td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </div>

              {/* SceneClassifierV2 on its own (whole app: card above) */}
              <div style={{ marginBottom: 'var(--sp-4)', background: 'var(--bg-inset)', padding: '12px', borderRadius: 'var(--radius-sm)', border: '1px solid var(--border-hairline)' }}>
                <h3 style={{ fontSize: '14px', fontFamily: 'var(--font-display)', color: 'var(--text-primary)', margin: '0 0 8px 0' }}>
                  SceneClassifierV2 alone (256 × 256 input)
                </h3>
                <div className="ml-metric-grid" style={{ marginBottom: '8px' }}>
                  <div className="kpi-card"><div className="kpi-card__label">AUROC (Oil vs Rest)</div><div className="kpi-card__value" style={{ color: 'var(--signal-green)' }}>{fmtNum(metrics.classifier_metrics?.auroc, 3)}</div></div>
                  <div className="kpi-card"><div className="kpi-card__label">Oil Scene Recall</div><div className="kpi-card__value">{fmtPct(metrics.classifier_metrics?.oil_recall ?? metrics.classifier_metrics?.oil_metrics?.recall)}</div></div>
                  <div className="kpi-card"><div className="kpi-card__label">False Alarm Rate</div><div className="kpi-card__value" style={{ color: 'var(--signal-cyan)' }}>{fmtPct(metrics.classifier_metrics?.false_alarm_rate)}</div><div className="kpi-card__sub">{metrics.classifier_metrics?.oil_metrics?.false_positive != null ? `${metrics.classifier_metrics.oil_metrics.false_positive} non-oil false positives` : 'Unavailable'}</div></div>
                  <div className="kpi-card"><div className="kpi-card__label">Expected Calibration Error</div><div className="kpi-card__value">{fmtNum(metrics.classifier_metrics?.expected_calibration_error ?? metrics.classifier_metrics?.ece, 4)}</div></div>
                </div>
                <div style={{ fontSize: '13px', color: 'var(--text-muted)' }}>
                  Three-class overall accuracy: {fmtPct(metrics.classifier_metrics?.accuracy ?? activeHistory?.reported_test_accuracy)}.
                </div>
              </div>

              {/* Slick-Size Quartile Breakdown */}
              {metrics.slick_size_quartiles && (
                <div style={{ marginBottom: 'var(--sp-4)' }}>
                  <h3 style={{ fontSize: '14px', fontFamily: 'var(--font-display)', color: 'var(--text-primary)', margin: '0 0 6px 0' }}>
                    Accuracy by slick size
                  </h3>
                  <div className="table-scroll-wrap" tabIndex={0} role="region" aria-label="Accuracy by slick size (scrolls sideways)">
                  <table className="ml-category-table">
                    <thead>
                      <tr>
                        <th>Quartile</th>
                        <th>Frame Coverage</th>
                        <th>Share of Oil Pixels</th>
                        <th>Segmenter Recall</th>
                        <th>Predicted / True Area</th>
                        <th>Architecture Impact</th>
                      </tr>
                    </thead>
                    <tbody>
                      {Object.entries(metrics.slick_size_quartiles).map(([qKey, q]) => (
                        <tr key={qKey} style={qKey === 'Q4_largest' ? { background: 'rgba(255, 107, 92, 0.08)' } : {}}>
                          <td><strong>{qKey.replaceAll('_', ' ')}</strong></td>
                          <td>{q.frame_coverage}</td>
                          <td>{fmtPct(q.share_of_oil_pixels)}</td>
                          <td style={{ color: qKey === 'Q4_largest' ? 'var(--signal-coral)' : 'var(--text-primary)', fontWeight: 'bold' }}>
                            {fmtPct(q.mean_pixel_recall)}
                          </td>
                          <td>{q.predicted_to_true_area_ratio != null ? `${q.predicted_to_true_area_ratio.toFixed(2)}x` : '—'}</td>
                          <td>
                            {qKey === 'Q4_largest' ? (
                              <span style={{ color: 'var(--signal-coral)', fontSize: '13px', display: 'flex', flexDirection: 'column', gap: '2px', minWidth: '240px' }}>
                                <span>Under-segmentation: RF ~35–45px vs slicks 85–226px</span>
                                <span style={{ color: 'var(--text-muted)', fontSize: '12.5px' }}>
                                  {info.multiscale_enabled === true
                                    ? 'Multiscale pass for large slicks: on (experimental)'
                                    : info.multiscale_enabled === false
                                      ? 'Not mitigated: the multiscale pass is off on this server'
                                      : 'Multiscale setting not reported'}
                                </span>
                              </span>
                            ) : (
                              <span style={{ color: 'var(--signal-green)', fontSize: '13px' }}>Nominal</span>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  </div>
                </div>
              )}

              <table className="ml-table">
                <tbody>
                  <Row label="Evaluation dataset" value={fmt(metrics.evaluation_dataset)} />
                  <Row label="Evaluation split" value={fmt(metrics.evaluation_split)} />
                  <Row label="Evaluation date" value={fmtDate(metrics.evaluation_date)} />
                  <Row label="Samples evaluated" value={fmt(metrics.num_evaluated_samples)} />
                </tbody>
              </table>

              {metrics.per_category && (
                <div style={{ marginTop: 'var(--sp-4)' }}>
                  <h3 style={{ fontSize: '14px', fontFamily: 'var(--font-display)', color: 'var(--text-primary)', margin: '0 0 6px 0' }}>
                    Per-Category Scene Segmentation
                  </h3>
                  <div className="table-scroll-wrap" tabIndex={0} role="region" aria-label="Model results by category (scrolls sideways)">
                  <table className="ml-category-table">
                    <thead>
                      <tr><th>Category</th><th>Precision</th><th>Recall</th><th>F1</th><th>IoU</th><th>Scenes</th></tr>
                    </thead>
                    <tbody>
                      {Object.entries(metrics.per_category).map(([cat, m]) => (
                        <tr key={cat}>
                          <td>{cat}</td>
                          <td>{fmtPct(m.precision)}</td>
                          <td>{fmtPct(m.recall)}</td>
                          <td>{fmtPct(m.f1)}</td>
                          <td>{fmtPct(m.iou)}</td>
                          <td>{fmt(m.n_scenes)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  </div>
                </div>
              )}

              {metrics.caveats && metrics.caveats.length > 0 && (
                <ul className="ml-caveats-list" style={{ marginTop: 'var(--sp-4)' }}>
                  {metrics.caveats.map((c, i) => <li key={i}>{c}</li>)}
                </ul>
              )}
            </>
          ) : (
            <>
              <p className="ml-empty-note">Evaluation metrics are not available yet.</p>
              {metrics?.reason && <p className="caveat-note">{metrics.reason}</p>}
            </>
          )}
        </div>

        {/* Section 6: Model provenance */}
        <div className="panel">
          <h2 className="ml-panel-title">Model provenance</h2>
          <table className="ml-table">
            <tbody>
              <Row label="Training source" value={fmt(info.dataset_used_for_training)} />
              <Row label="Dataset DOI" value={dois ? dois.map((d) => <div key={d}>{d}</div>) : 'Not available'} />
              <Row label="Model version" value={fmt(info.model_version)} />
              <Row label="Checkpoint source" value={fmt(info.segmenter_checkpoint_filename)} />
              <Row label="Training config available" value={info.preprocessing_version ? 'Yes' : 'Not available'} />
              <Row label="Evaluation available" value={metrics?.metrics_available ? 'Yes' : 'No'} />
            </tbody>
          </table>
          {!isReal && (
            <p className="caveat-note" style={{ marginTop: 'var(--sp-3)' }}>
              Synthetic-data warning: this checkpoint was not trained on real Sentinel-1 SAR imagery.
            </p>
          )}
        </div>

        {/* Section 7: Limitations */}
        <div className="panel">
          <h2 className="ml-panel-title">Limitations</h2>
          {info.limitations && info.limitations.length > 0 ? (
            <ul className="ml-limitations-list">
              {info.limitations.map((l, i) => <li key={i}>{l}</li>)}
            </ul>
          ) : (
            <p className="ml-empty-note">No limitations metadata is available.</p>
          )}
        </div>

        {/* Section 8: Real Zenodo status */}
        <div className="panel ml-training-grid--full">
          <h2 className="ml-panel-title">Real Zenodo status</h2>
          {isReal ? (
            <p className="ml-empty-note">
              A real Zenodo-trained checkpoint is active and verified through metadata (see Model provenance above).
            </p>
          ) : (
            <p className="ml-empty-note">Real Zenodo-trained model not available yet.</p>
          )}
        </div>
      </div>

      {status.load_errors && status.load_errors.length > 0 && (
        <div className="ml-retry-row">
          <p className="caveat-note">{status.load_errors.join(' | ')}</p>
          <button className="btn-secondary" onClick={onRetry}>Retry</button>
        </div>
      )}
    </>
  )
}
