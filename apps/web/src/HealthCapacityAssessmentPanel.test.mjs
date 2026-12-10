import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { HealthCapacityAssessmentPanel } from './HealthCapacityAssessmentPanel.mjs'

const evidence = [
  'health.pack.A.state',
  'health.pack.A.capacity',
  'health.pack.A.throughput',
]

const baseAssessment = {
  contract_version: 'health-capacity-assessment.v1',
  snapshot_version: 4,
  input_hash: 'b'.repeat(64),
  status: 'DEGRADED',
  risk_codes: ['PACK_UNAVAILABLE'],
  evidence_ids: evidence,
  observations: [{
    pack_id: 'A',
    availability_status: 'UNAVAILABLE',
    energy_kwh: 4.4,
    maximum_stored_energy_kwh: null,
    minimum_reserve_kwh: 4.25,
    energy_above_reserve_kwh: 0.15,
    export_headroom_kwh: 0,
    configured_charge_limit_kw: 0,
    configured_export_limit_kw: 2,
    throughput_proxy_kwh: 0,
    evidence_ids: evidence,
  }],
  recommendations: [{ pack_id: 'A', code: 'KEEP_UNAVAILABLE', evidence_ids: [evidence[0]] }],
  wear_proxy_method: 'CUMULATIVE_CHARGE_ADDED_PLUS_ENERGY_REMOVED_KWH',
  source: 'LOCAL_SYNTHETIC_RULES',
  abstain_reason: null,
}

function render(assessment, { assessmentRunId = 'run-1', currentRunId = 'run-1', currentVersion = 4, disabled = false } = {}) {
  return renderToStaticMarkup(createElement(HealthCapacityAssessmentPanel, {
    assessment,
    assessmentRunId,
    currentRunId,
    currentVersion,
    onRequest() {},
    busy: false,
    disabled,
  }))
}

test('shows local synthetic facts, conservative recommendations, and allowlisted evidence', () => {
  const html = render(baseAssessment)
  assert.match(html, /LOCAL SYNTHETIC/)
  assert.match(html, /DEGRADED/)
  assert.match(html, /Pack A:.*Keep the pack unavailable/)
  assert.match(html, /no changes applied/i)
  assert.match(html, /No sensor telemetry is modeled/i)
  assert.match(html, /not SoH, remaining life, or a real diagnosis/i)
  assert.match(html, /before service matching; it is not a dispatch plan/i)
  assert.match(html, /Pack-level export headroom/)
  assert.match(html, /Not modeled/)
  assert.match(html, /health\.pack\.A\.state/)
  assert.match(html, /cumulative pack-side energy added by charging plus energy removed by export/i)
})

test('does not show facts from a stale snapshot or another run with the same version', () => {
  for (const options of [
    { currentVersion: 5 },
    { currentRunId: 'run-2' },
  ]) {
    const html = render(baseAssessment, options)
    assert.match(html, /ABSTAIN/)
    assert.match(html, /run or snapshot changed/i)
    assert.doesNotMatch(html, /Pack A/)
    assert.doesNotMatch(html, /health\.pack\.A\.state/)
  }
})

test('shows no recommendation or evidence on a validated abstention', () => {
  const html = render({
    ...baseAssessment,
    status: 'ABSTAIN',
    risk_codes: [],
    evidence_ids: [],
    observations: [],
    recommendations: [],
    abstain_reason: 'INVALID_SNAPSHOT',
  })
  assert.match(html, /ABSTAIN/)
  assert.match(html, /No risk or recommendation was asserted/i)
  assert.doesNotMatch(html, /Keep the pack unavailable/)
  assert.doesNotMatch(html, /health\.pack\.A\.state/)
})

test('fails safe on unknown contracts, hashes, risks, sources, and evidence citations', () => {
  for (const invalid of [
    { ...baseAssessment, contract_version: 'health-capacity-assessment.v2' },
    { ...baseAssessment, input_hash: 'not-a-hash' },
    { ...baseAssessment, risk_codes: ['REAL_DIAGNOSIS'] },
    { ...baseAssessment, source: 'groq' },
    { ...baseAssessment, evidence_ids: [] },
  ]) {
    const html = render(invalid)
    assert.match(html, /ABSTAIN/)
    assert.match(html, /No validated health and capacity assessment/i)
    assert.doesNotMatch(html, /Pack A:.*Keep the pack unavailable/)
    assert.doesNotMatch(html, /health\.pack\.A\.state/)
  }
})

test('exposes a disabled action before a run is ready and identifies the local source', () => {
  const html = render(null, { disabled: true })
  assert.match(html, /Assess health &amp; capacity/)
  assert.match(html, /disabled=""/)
  assert.match(html, /NOT REQUESTED/)
  assert.match(html, /LOCAL SYNTHETIC/)
})
