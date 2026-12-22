import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import React from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render } from '@testing-library/react'
import api from '../api'
import AisTab from '../components/tabs/AisTab'
import DashboardTab from '../components/tabs/DashboardTab'
import MlTrainingTab from '../components/tabs/MlTrainingTab'
import RankingTab from '../components/tabs/RankingTab'
import ReportTab from '../components/tabs/ReportTab'
import RoutePlannerTab from '../components/tabs/RoutePlannerTab'
import SatelliteTab from '../components/tabs/SatelliteTab'
import TimelineTab from '../components/tabs/TimelineTab'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const FRONTEND_ROOT = path.resolve(__dirname, '..', '..')
const REPO_ROOT = path.resolve(FRONTEND_ROOT, '..')

function hexToRgb(hex) {
  const clean = hex.replace('#', '').trim()
  const full = clean.length === 3 ? clean.split('').map(c => c + c).join('') : clean
  const n = parseInt(full, 16)
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255]
}

function relativeLuminance([r, g, b]) {
  const srgb = [r, g, b].map(v => {
    const s = v / 255
    return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4
  })
  return 0.2126 * srgb[0] + 0.7152 * srgb[1] + 0.0722 * srgb[2]
}

function contrastRatio(hexA, hexB) {
  const l1 = relativeLuminance(hexToRgb(hexA))
  const l2 = relativeLuminance(hexToRgb(hexB))
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05)
}

function extractCssVars(cssText, blockRegex) {
  const match = cssText.match(blockRegex)
  expect(match).toBeTruthy()
  const vars = {}
  for (const [, name, val] of match[1].matchAll(/(--[a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{3,8})\s*;/g)) {
    vars[name] = val
  }
  return vars
}

function makeSampleInvestigation() {
  return {
    id: 'a11y-inv',
    mode: 'demo',
    created_at: '2026-12-12T00:00:00Z',
    persisted: true,
    satellite: {
      source: 'Sentinel-1',
      method: 'classical_dark_spot',
      detector_used: 'classical_dark_spot',
      detector_provenance: 'CLASSICAL_DARK_SPOT',
      confidence_kind: 'heuristic_plausibility',
      confidence: 0.85,
      geolocation_source: 'Assumed',
      geolocation_is_assumed: true,
      detector_version: 'v1',
      detection_notes: ['Note 1'],
      geometry: {
        area_km2: 1.5,
        area_px: 500,
        perimeter_km: 5,
        length_km: 2,
        width_km: 0.8,
        aspect_ratio: 2.5,
        orientation_deg: 30,
        centroid_lat: 19.05,
        centroid_lon: 71.2,
        center: [19.05, 71.2],
        polygon_latlon: [[19.05, 71.2], [19.06, 71.21], [19.04, 71.22]],
      },
      age_estimate: { hours: 4, hours_low: 2, hours_high: 6, confidence: 'medium', caveat: 'approx' },
      scene_classification: {
        label: 'Oil',
        confidence: 0.85,
        oil_status: 'LIKELY_OIL',
        score_type: 'heuristic_score',
        scores: { Oil: 0.85, 'No-Oil': 0.1, Lookalike: 0.05 },
      },
      attribution_gating: { gated: false, status: 'ATTRIBUTION_PERMITTED', reason: 'Oil verified' },
    },
    drift: {
      probable_origin: { lat: 19.01, lon: 71.15, t_offset_hours: -4, timestamp: '2026-12-11T20:00:00Z', uncertainty_km: 0.9 },
      observed: { lat: 19.05, lon: 71.2, t_offset_hours: 0, timestamp: '2026-12-12T00:00:00Z', uncertainty_km: 0.5 },
      backward_track: [{ lat: 19.03, lon: 71.17, t_offset_hours: -2, timestamp: '2026-12-11T22:00:00Z', uncertainty_km: 0.7 }],
      forward_track: [{ lat: 19.07, lon: 71.22, t_offset_hours: 2, timestamp: '2026-12-12T02:00:00Z', uncertainty_km: 0.8 }],
      origin_confidence: 'medium',
      drift_status: 'OK',
      hindcast_points: [{ lat: 19.05, lon: 71.2, t_offset_hours: 0, timestamp: '2026-12-12T00:00:00Z', uncertainty_km: 0.5 }],
      forecast_points: [{ lat: 19.07, lon: 71.22, t_offset_hours: 2, timestamp: '2026-12-12T02:00:00Z', uncertainty_km: 0.8 }],
      timeline_nodes: [{ lat: 19.05, lon: 71.2, t_offset_hours: 0, timestamp: '2026-12-12T00:00:00Z', kind: 'observed', label: 'T0', uncertainty_km: 0.5 }],
    },
    ais_summary: {
      total_raw_records: 20,
      candidate_vessels: 1,
      attribution_status: 'ATTRIBUTION_PERMITTED',
      search_radius_km: 50,
      time_window_hours: 12,
      excluded_vessels: [{ mmsi: '419999999', vessel_name: 'EXCLUDED SHIP', vessel_type: 'Cargo', reason: 'Too far' }],
    },
    candidates: [
      {
        mmsi: '419000111',
        vessel_name: 'MV TESTER',
        vessel_type: 'Tanker',
        flag: 'IN',
        final_score: 78,
        min_distance_km: 1.4,
        track: [],
        evidence: [],
      },
    ],
    environmental: { wind_speed_mps: 6.2, wind_dir_deg: 210, current_speed_mps: 0.4, current_dir_deg: 180 },
    data_sources: { detection_method: 'classical_dark_spot', provenance_summary: 'Classical SAR' },
    progress_log: [],
  }
}

describe('CP-01.6L Light/Dark contrast, CSP, and Heading Hierarchy', () => {
  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  it('achieves >= 4.5:1 WCAG AA contrast across light & dark theme surface/signal pairs', () => {
    const tokensCss = fs.readFileSync(path.join(FRONTEND_ROOT, 'src', 'styles', 'tokens.css'), 'utf8')
    const darkVars = extractCssVars(tokensCss, /:root,\s*\[data-theme='dark'\]\s*\{([\s\S]*?)\}/)
    const lightVars = extractCssVars(tokensCss, /\[data-theme='light'\]\s*\{([\s\S]*?)\}/)

    const textTokens = [
      '--text-primary',
      '--text-secondary',
      '--text-muted',
      '--signal-cyan',
      '--signal-amber',
      '--signal-coral',
      '--signal-violet',
      '--signal-green',
    ]
    for (const [themeName, vars] of [['dark', darkVars], ['light', lightVars]]) {
      for (const fgToken of textTokens) {
        for (const bgToken of ['--bg-panel', '--bg-panel-raised', '--bg-inset']) {
          const ratio = contrastRatio(vars[fgToken], vars[bgToken])
          expect(ratio, `${themeName} ${fgToken} (${vars[fgToken]}) on ${bgToken} (${vars[bgToken]})`).toBeGreaterThanOrEqual(4.5)
        }
      }
      expect(contrastRatio(vars['--on-signal-amber'], vars['--signal-amber'])).toBeGreaterThanOrEqual(4.5)
      expect(contrastRatio(vars['--on-signal-green'], vars['--signal-green'])).toBeGreaterThanOrEqual(4.5)
      expect(contrastRatio(vars['--border-strong'], vars['--bg-panel'])).toBeGreaterThanOrEqual(1.5)
      expect(contrastRatio(vars['--signal-cyan-dim'], vars['--bg-panel'])).toBeGreaterThanOrEqual(3.0)
    }
  })

  it('enforces hardened production CSP across both vercel.json manifests', () => {
    for (const rel of ['vercel.json', 'frontend/vercel.json']) {
      const cfg = JSON.parse(fs.readFileSync(path.join(REPO_ROOT, rel), 'utf8'))
      const cspHeader = cfg.headers.flatMap(r => r.headers).find(h => h.key === 'Content-Security-Policy')
      expect(cspHeader, `${rel} Content-Security-Policy`).toBeTruthy()
      const val = cspHeader.value
      expect(val).toContain('https://maps.wikimedia.org')
      expect(val).toContain('https://marine-pollution-intelligence-api.onrender.com')
      expect(val).not.toContain('localhost')
      expect(val).not.toContain('127.0.0.1')
      expect(val).not.toContain('https://*.onrender.com')
    }
  })

  it('maintains single h1 and non-skipping heading hierarchy across every tab view', () => {
    vi.spyOn(api, 'getInvestigations').mockResolvedValue([])
    vi.spyOn(api, 'getCommandCenter').mockResolvedValue({ summary: {}, data_sources: {} })
    vi.spyOn(api, 'getMlStatus').mockResolvedValue({ torch_available: false, onnx_available: true, model_info: {} })
    vi.spyOn(api, 'getMlTrainingHistory').mockResolvedValue({ available: false })
    vi.spyOn(api, 'getMlMetrics').mockResolvedValue({ metrics_available: false })
    vi.spyOn(api, 'getReportMarkdown').mockResolvedValue('# Spill Report\n\n## Findings\n\n### Details')
    vi.spyOn(api, 'getRoutePorts').mockResolvedValue({ ports: [] })
    vi.spyOn(api, 'getVesselProfiles').mockResolvedValue({ profiles: [] })
    vi.spyOn(api, 'getRouteSpills').mockResolvedValue({ spills: [] })

    const inv = makeSampleInvestigation()
    const tabs = [
      ['DashboardTab', <DashboardTab key="d" investigation={inv} onSelectVessel={() => {}} />],
      ['SatelliteTab', <SatelliteTab key="s" investigation={inv} />],
      ['AisTab', <AisTab key="a" investigation={inv} onSelectVessel={() => {}} onUpdateInvestigation={() => {}} />],
      ['RankingTab', <RankingTab key="r" investigation={inv} onSelectVessel={() => {}} />],
      ['TimelineTab', <TimelineTab key="t" investigation={inv} onSelectVessel={() => {}} />],
      ['ReportTab', <ReportTab key="rp" investigation={inv} />],
      ['MlTrainingTab', <MlTrainingTab key="ml" />],
      ['RoutePlannerTab', <RoutePlannerTab key="rt" investigation={inv} />],
    ]

    for (const [name, element] of tabs) {
      const { container, unmount } = render(element)
      const headings = Array.from(container.querySelectorAll('h1, h2, h3, h4, h5, h6'))
      const h1s = headings.filter(h => h.tagName === 'H1')
      expect(h1s.length, `${name} h1 count`).toBe(1)
      let prev = 1
      for (const h of headings) {
        const level = Number(h.tagName.slice(1))
        expect(level, `${name} heading ${h.tagName} ("${h.textContent}") jumped from H${prev}`).toBeLessThanOrEqual(prev + 1)
        prev = level
      }
      unmount()
    }
  })
})
