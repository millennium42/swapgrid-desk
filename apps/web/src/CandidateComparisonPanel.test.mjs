import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { CandidateComparisonPanel } from './CandidateComparisonPanel.mjs'

const serviceId = '12345678-1234-4234-8234-123456789abc'
const marginId = 'abcdefab-cdef-4abc-8def-abcdefabcdef'
const setId = 'fedcba98-7654-4321-8765-123456789abc'
const inputHash = 'a'.repeat(64)
const setHash = 'b'.repeat(64)
const serviceHash = 'c'.repeat(64)
const marginHash = 'd'.repeat(64)

function candidate(candidateId, candidateHash, criterionId, criterionLabel, importKw) {
  return {
    candidate_id: candidateId,
    candidate_hash: candidateHash,
    contract_version: 'mpc-candidate.v2',
    criterion_id: criterionId,
    criterion_label: criterionLabel,
    rationale: 'Minimize firm-reservation shortfall first, then apply the listed criterion.',
    service: {
      reservation_feasible_count: 1,
      reservation_eligible_count: 1,
      reservation_count: 1,
      reservation_shortfall_kwh: 0,
      first_action_feasible: true,
    },
    plan: {
      input_version: 4,
      input_hash: inputHash,
      action: {
        packs: [{ pack_id: 'A', charge_kw: importKw, discharge_kw: 0 }],
        import_kw: importKw,
        export_kw: 0,
      },
      action_economics: {
        purchase_cost_brl: 0, sale_revenue_brl: 0, export_fees_brl: 0,
        synthetic_wear_brl: 0, net_margin_brl: importKw > 0 ? -0.4 : 0,
      },
      horizon_economics: {
        purchase_cost_brl: 0, sale_revenue_brl: 0, export_fees_brl: 0,
        synthetic_wear_brl: 0, net_margin_brl: 0.2,
      },
      reservations: [{
        reservation_id: 'swap-a', pack_id: 'A', due_step: 2,
        required_energy_kwh: 4.25, energy_at_deadline_kwh: 4.25,
        shortfall_kwh: 0, feasible: true,
      }],
    },
  }
}

const service = candidate(serviceId, serviceHash, 'SERVICE_CONSERVATIVE', 'Service first · minimum DC throughput', 0)
const margin = candidate(marginId, marginHash, 'ADJUSTED_MARGIN', 'Adjusted margin · service protected', 1)
const candidateSet = {
  contract_version: 'mpc-candidate-set.v2',
  candidate_set_id: setId,
  candidate_ids: [serviceId, marginId],
  candidate_count: 2,
  snapshot_version: 4,
  cursor: 0,
  virtual_time: '2026-01-01T17:00:00Z',
  input_hash: inputHash,
  candidate_hashes: { [serviceId]: serviceHash, [marginId]: marginHash },
  candidate_set_hash: setHash,
  profile_version: 'appendix-a-variant-synthetic-v2',
  strategy: 'deterministic-mpc',
  omissions: [{
    criterion_id: 'OBSERVED_TARIFF_STRESS',
    reason_code: 'NO_STRESS_INPUTS',
    detail: 'The current snapshot supplies one deterministic tariff path and no uncertainty bounds or stress cases.',
  }],
  candidates: [service, margin],
}

const quote = {
  contract_version: 'decision-agent.v2',
  source: 'LOCAL_DETERMINISTIC_POLICY',
  snapshot_version: 4,
  input_hash: inputHash,
  candidate_set_id: setId,
  candidate_ids: [serviceId, marginId],
  candidate_set_hash: setHash,
  candidate_hash: serviceHash,
  decision_id: '87654321-4321-4321-8765-abcdefabcdef',
  candidate_id: serviceId,
  candidate_count: 2,
  status: 'OK',
  decision: 'QUOTE',
  recommended_action: 'HOLD',
  preview_only: true,
  reason_codes: ['PHYSICAL_VALIDATED', 'SERVICE_PRIORITY', 'ADJUSTED_MARGIN', 'QUOTE_ONLY'],
  evidence: [
    { evidence_id: 'decision.snapshot.version', value: 4 },
    { evidence_id: `decision.candidate.${serviceId}.physical`, value: true },
    { evidence_id: `decision.candidate.${serviceId}.action`, value: 'HOLD' },
    { evidence_id: `decision.candidate.${serviceId}.plan_hash`, value: serviceHash },
    { evidence_id: `decision.candidate.${serviceId}.margin_brl`, value: 0 },
  ],
  fallback_code: 'NONE',
}

test('renders distinct candidates with service, margin, units, evidence, and quote selection', () => {
  const html = renderToStaticMarkup(createElement(CandidateComparisonPanel, {
    candidateSet,
    currentVersion: 4,
    decision: quote,
    decisionRunId: 'run-1',
    currentRunId: 'run-1',
  }))
  assert.match(html, /MPC candidate comparison/)
  assert.match(html, /Service first · minimum DC throughput/)
  assert.match(html, /Adjusted margin · service protected/)
  assert.match(html, /Firm reservations feasible by deadline/)
  assert.match(html, /Assigned packs currently eligible/)
  assert.match(html, /1 \/ 1/)
  assert.match(html, /0\.00 kWh/)
  assert.match(html, /First-step adjusted energy margin/)
  assert.match(html, /R\$/)
  assert.match(html, /1\.00 kW AC/)
  assert.match(html, /Reservation evidence \(1\)/)
  assert.match(html, /Deadline step 2 · required 4\.25 kWh · projected 4\.25 kWh/)
  assert.match(html, /DECISOR QUOTE/)
  assert.match(html, /NO STRESS INPUTS/)
  assert.match(html, /no uncertainty bounds or stress cases/)
})

test('does not render a comparison for a singleton or collapsed first actions', () => {
  for (const currentSet of [
    { ...candidateSet, candidate_ids: [serviceId], candidate_count: 1,
      candidate_hashes: { [serviceId]: serviceHash }, candidates: [service] },
    { ...candidateSet, candidates: [service, { ...margin, plan: {
      ...margin.plan,
      action: service.plan.action,
    } }] },
  ]) {
    const html = renderToStaticMarkup(createElement(CandidateComparisonPanel, {
      candidateSet: currentSet,
      currentVersion: 4,
      decision: null,
    }))
    assert.equal(html, '')
  }
})

test('clears comparison on snapshot staleness or invalid repeated candidate IDs', () => {
  const stale = renderToStaticMarkup(createElement(CandidateComparisonPanel, {
    candidateSet,
    currentVersion: 5,
    decision: null,
  }))
  const repeated = renderToStaticMarkup(createElement(CandidateComparisonPanel, {
    candidateSet: { ...candidateSet, candidate_ids: [serviceId, serviceId] },
    currentVersion: 4,
    decision: null,
  }))
  assert.equal(stale, '')
  assert.equal(repeated, '')
})

test('does not mark a candidate selected from an invalid quote', () => {
  const html = renderToStaticMarkup(createElement(CandidateComparisonPanel, {
    candidateSet,
    currentVersion: 4,
    decision: { ...quote, candidate_hash: marginHash },
    decisionRunId: 'run-1',
    currentRunId: 'run-1',
  }))
  assert.doesNotMatch(html, /DECISOR QUOTE/)
})
