import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import ClassificationScorecard from '../components/ClassificationScorecard'
import KpiCards from '../components/KpiCards'
import MlTrainingTab from '../components/tabs/MlTrainingTab'
import { DETECTOR_PROVENANCE, getConfidencePresentation, getProvenanceInfo } from '../lib/detectorProvenance'
import api from '../api'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

const RELIABILITY = 'On 450 held-out test scenes, the app was right 55 of the 73 times (75%) it said "Lookalike" with a score of 90% or more.'

function satellite(verdict, overrides = {}) {
  return {
    detector_provenance: DETECTOR_PROVENANCE.ML_REAL,
    confidence_kind: 'calibrated_probability',
    confidence: 0.95,
    canonical_verdict: verdict,
    geometry: { area_km2: 2.1, length_km: 3.2, width_km: 0.7 },
    ...overrides,
  }
}

const investigation = (sat) => ({
  satellite: sat, drift: {}, candidates: [], ais_summary: { total_raw_records: 0 },
})

describe('score wording', () => {
  it.each(['Oil', 'No-Oil', 'Lookalike', 'Uncertain'])('never calls a %s model score a calibrated probability', (verdict) => {
    const shown = getConfidencePresentation(satellite(verdict))
    const text = [shown.kpiSub, shown.inlineHint, shown.caveat].join(' ')
    expect(text).toMatch(/model score/i)
    expect(text).toMatch(/not the chance/i)
    expect(text).not.toMatch(/calibrated|class probability|softmax/i)
  })

  it('uses the same words for the map popup', () => {
    expect(getProvenanceInfo(DETECTOR_PROVENANCE.ML_REAL).confidenceSub).toBe('Model score')
  })

  it('still calls a classical score heuristic', () => {
    const shown = getConfidencePresentation(satellite('Oil', { detector_provenance: DETECTOR_PROVENANCE.CLASSICAL, confidence_kind: 'heuristic_score' }))
    expect(shown.kpiSub).toMatch(/heuristic/i)
  })

  it('shows how often a score like this was right, even for results saved with the old label', () => {
    render(<ClassificationScorecard sceneClassification={{
      label: 'Lookalike', confidence: 0.95, oil_status: 'LOOKALIKE', score_type: 'probability',
      score_type_label: 'Model probability', score_reliability: RELIABILITY, probabilities: { Oil: 0.02, 'No-Oil': 0.03, Lookalike: 0.95 },
    }} />)
    expect(screen.getByText('Model score 95.0%')).toBeInTheDocument()
    expect(screen.getByText(RELIABILITY)).toBeInTheDocument()
    expect(screen.queryByText('Model probability')).toBeNull()
  })
})

describe('spill area', () => {
  it('says the model usually underestimates it', () => {
    render(<KpiCards investigation={investigation(satellite('Oil'))} />)
    expect(screen.getByText(/usually an underestimate/i)).toBeInTheDocument()
  })

  it('makes no such claim for the classical detector', () => {
    render(<KpiCards investigation={investigation(satellite('Oil', { detector_provenance: DETECTOR_PROVENANCE.CLASSICAL }))} />)
    expect(screen.queryByText(/underestimate/i)).toBeNull()
  })
})

describe('ML page accuracy', () => {
  const metrics = {
    metrics_available: true,
    classifier_metrics: { accuracy: 0.7933, false_alarm_rate: 0.0167 },
    full_pipeline: {
      num_scenes: 450, accuracy: 0.7222, oil_precision: 0.8552, oil_recall: 0.8267, false_alarm_rate: 0.07,
      non_oil_called_oil: 21, non_oil_scenes: 300, oil_pixel_recall: 0.1914, measured_on: '2026-12-14',
      code_revision: '2638741eaf88', caveats: ['Not independent validation.'],
    },
  }

  async function show(value) {
    vi.spyOn(api, 'getMlStatus').mockResolvedValue({ available: true, model_info: {} })
    vi.spyOn(api, 'getMlTrainingHistory').mockResolvedValue({ available: false, epochs: [] })
    vi.spyOn(api, 'getMlDatasetStatus').mockResolvedValue({ status: 'missing' })
    vi.spyOn(api, 'getMlMetrics').mockResolvedValue(value)
    render(<MlTrainingTab />)
    return screen.findByRole('heading', { name: 'Whole App Accuracy' })
  }

  it('leads with the accuracy of the whole app and labels the rest as the model alone', async () => {
    const heading = await show(metrics)
    const card = heading.parentElement
    expect(card).toHaveTextContent('72.22%')
    expect(card).toHaveTextContent('21 of 300')
    expect(card).toHaveTextContent('Not independent validation.')
    const model = screen.getByRole('heading', { name: /SceneClassifierV2 alone/ })
    expect(heading.compareDocumentPosition(model) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })

  it('says so when the whole app was not measured with these model files', async () => {
    const heading = await show({ ...metrics, full_pipeline: null })
    expect(heading.parentElement).toHaveTextContent('Not measured for the loaded model files')
  })
})
