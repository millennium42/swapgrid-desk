import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { DecisionAgentPanel, isValidDecision } from './DecisionAgentPanel.mjs'

const conservativeId = '12345678-1234-4234-8234-123456789abc'
const marginId = 'abcdefab-cdef-4abc-8def-abcdefabcdef'
const setId = 'fedcba98-7654-4321-8765-123456789abc'
const inputHash = 'a'.repeat(64)
const setHash = 'b'.repeat(64)
const conservativeHash = 'c'.repeat(64)
const marginHash = 'd'.repeat(64)

function candidate(candidateId, candidateHash, criterionId, margin, action) {
  return {
    candidate_id: candidateId,
    candidate_hash: candidateHash,
    contract_version: 'mpc-candidate.v2',
    criterion_id: criterionId,
    criterion_label: criterionId === 'SERVICE_CONSERVATIVE'
      ? 'Service first · minimum DC throughput' : 'Adjusted margin · service protected',
    rationale: 'Minimize service shortfall first, then apply this candidate criterion.',
    service: {
      reservation_feasible_count: 0,
      reservation_eligible_count: 0,
      reservation_count: 0,
      reservation_shortfall_kwh: 0,
      first_action_feasible: true,
    },
    plan: {
      input_version: 4,
      input_hash: inputHash,
      action: {
        packs: [{ pack_id: 'A', charge_kw: action === 'BUY' ? 1 : 0, discharge_kw: action === 'SELL' ? 1 : 0 }],
        import_kw: action === 'BUY' ? 1 : 0,
        export_kw: action === 'SELL' ? 1 : 0,
      },
      action_economics: {
        purchase_cost_brl: 0, sale_revenue_brl: 0, export_fees_brl: 0,
        synthetic_wear_brl: 0, net_margin_brl: margin,
      },
      horizon_economics: {
        purchase_cost_brl: 0, sale_revenue_brl: 0, export_fees_brl: 0,
        synthetic_wear_brl: 0, net_margin_brl: margin,
      },
      reservations: [],
    },
  }
}

const conservative = candidate(conservativeId, conservativeHash, 'SERVICE_CONSERVATIVE', 0, 'HOLD')
const adjustedMargin = candidate(marginId, marginHash, 'ADJUSTED_MARGIN', 0.2, 'SELL')
const candidateSet = {
  contract_version: 'mpc-candidate-set.v2',
  candidate_set_id: setId,
  candidate_ids: [conservativeId, marginId],
  candidate_count: 2,
  snapshot_version: 4,
  cursor: 0,
  virtual_time: '2026-01-01T17:00:00Z',
  input_hash: inputHash,
  candidate_hashes: { [conservativeId]: conservativeHash, [marginId]: marginHash },
  candidate_set_hash: setHash,
  profile_version: 'appendix-a-variant-synthetic-v2',
  strategy: 'deterministic-mpc',
  omissions: [],
  candidates: [conservative, adjustedMargin],
}
const selectedDecision = {
  contract_version: 'decision-agent.v2',
  source: 'LOCAL_DETERMINISTIC_POLICY',
  snapshot_version: 4,
  input_hash: inputHash,
  candidate_set_id: setId,
  candidate_ids: [conservativeId, marginId],
  candidate_set_hash: setHash,
  candidate_hash: marginHash,
  decision_id: '87654321-4321-4321-8765-abcdefabcdef',
  candidate_id: marginId,
  candidate_count: 2,
  status: 'OK',
  decision: 'QUOTE',
  recommended_action: 'SELL',
  preview_only: true,
  reason_codes: ['PHYSICAL_VALIDATED', 'SERVICE_PRIORITY', 'ADJUSTED_MARGIN', 'QUOTE_ONLY'],
  evidence: [
    { evidence_id: 'decision.snapshot.version', value: 4 },
    { evidence_id: `decision.candidate.${conservativeId}.physical`, value: true },
    { evidence_id: `decision.candidate.${conservativeId}.action`, value: 'HOLD' },
    { evidence_id: `decision.candidate.${conservativeId}.plan_hash`, value: conservativeHash },
    { evidence_id: `decision.candidate.${conservativeId}.margin_brl`, value: 0 },
    { evidence_id: `decision.candidate.${marginId}.physical`, value: true },
    { evidence_id: `decision.candidate.${marginId}.action`, value: 'SELL' },
    { evidence_id: `decision.candidate.${marginId}.plan_hash`, value: marginHash },
    { evidence_id: `decision.candidate.${marginId}.margin_brl`, value: 0.2 },
  ],
  fallback_code: 'NONE',
}

function render(decision, {
  decisionRunId = 'run-1', currentRunId = 'run-1', currentVersion = 4,
  currentCandidateSet = candidateSet, staleNotice = false,
} = {}) {
  return renderToStaticMarkup(createElement(DecisionAgentPanel, {
    decision,
    decisionRunId,
    currentRunId,
    currentVersion,
    candidateSet: currentCandidateSet,
    staleNotice,
  }))
}

test('shows a local preview-only quote bound to a selected member of one emitted set', () => {
  const html = render(selectedDecision)
  assert.equal(isValidDecision(selectedDecision, 'run-1', 'run-1', 4, candidateSet), true)
  assert.match(html, /LOCAL POLICY/)
  assert.match(html, /QUOTE · first validated action/)
  assert.match(html, />SELL</)
  assert.match(html, /QUOTE is preview only/i)
  assert.match(html, /Service first · minimum DC throughput|Adjusted margin · service protected/)
  assert.match(html, /No model call or free-form action is available/i)
  assert.match(html, /PHYSICAL_VALIDATED · SERVICE_PRIORITY · ADJUSTED_MARGIN · QUOTE_ONLY/)
  assert.match(html, new RegExp(setHash))
})

test('clears all prior candidate and evidence facts when run or snapshot changes', () => {
  for (const options of [
    { currentVersion: 5 },
    { currentRunId: 'run-2' },
    { staleNotice: true },
  ]) {
    const html = render(selectedDecision, options)
    assert.match(html, />STALE</)
    assert.match(html, /previous candidate and evidence details were cleared/i)
    assert.doesNotMatch(html, new RegExp(marginId))
    assert.doesNotMatch(html, new RegExp(inputHash))
    assert.doesNotMatch(html, new RegExp(setHash))
  }
})

test('shows an explicit unbound abstention when no plan set exists', () => {
  const noPlan = {
    ...selectedDecision,
    input_hash: null,
    candidate_set_id: null,
    candidate_ids: [],
    candidate_set_hash: null,
    candidate_hash: null,
    decision_id: null,
    candidate_id: null,
    candidate_count: 0,
    status: 'ABSTAIN',
    decision: 'ABSTAIN',
    recommended_action: null,
    reason_codes: ['PLAN_ABSENT'],
    evidence: [{ evidence_id: 'decision.snapshot.version', value: 4 }],
    fallback_code: 'PLAN_REQUIRED',
  }
  const html = render(noPlan, { currentCandidateSet: null })
  assert.equal(isValidDecision(noPlan, 'run-1', 'run-1', 4, null), true)
  assert.match(html, />ABSTAIN</)
  assert.match(html, /No plan candidate is available/i)
  assert.match(html, /PLAN_ABSENT/)
  assert.doesNotMatch(html, new RegExp(marginId))
})

test('fails closed on mismatched set IDs, selection, hashes, source, or evidence', () => {
  for (const invalid of [
    { ...selectedDecision, candidate_set_id: conservativeId },
    { ...selectedDecision, candidate_ids: [conservativeId] },
    { ...selectedDecision, candidate_id: conservativeId },
    { ...selectedDecision, candidate_hash: conservativeHash },
    { ...selectedDecision, source: 'REMOTE_MODEL' },
    { ...selectedDecision, evidence: [{ evidence_id: 'real.pack.command', value: true }] },
    { ...selectedDecision, evidence: [...selectedDecision.evidence, {
      evidence_id: `decision.candidate.${marginId}.unbounded_instruction`, value: 'export now',
    }] },
    { ...selectedDecision, evidence: selectedDecision.evidence.map((item) => item.evidence_id === 'decision.snapshot.version'
      ? { ...item, value: 5 } : item) },
    { ...selectedDecision, evidence: selectedDecision.evidence.map((item) => item.evidence_id.endsWith('.margin_brl')
      ? { ...item, value: 999 } : item) },
  ]) {
    const html = render(invalid)
    assert.match(html, />ABSTAIN</)
    assert.match(html, /No validated decision is available/i)
    assert.match(html, /INVALID_RESPONSE/)
    assert.doesNotMatch(html, /QUOTE · first validated action/)
  }
})

test('rejects stale, repeated, or duplicate-action candidate sets', () => {
  assert.equal(isValidDecision(selectedDecision, 'run-1', 'run-1', 5, candidateSet), false)
  assert.equal(isValidDecision(selectedDecision, 'run-1', 'run-1', 4, {
    ...candidateSet, candidate_ids: [marginId, marginId],
  }), false)
  assert.equal(isValidDecision(selectedDecision, 'run-1', 'run-1', 4, {
    ...candidateSet,
    candidates: [conservative, { ...adjustedMargin, plan: { ...adjustedMargin.plan, action: conservative.plan.action } }],
  }), false)
  assert.equal(isValidDecision(selectedDecision, 'run-1', 'run-1', 4, {
    ...candidateSet,
    candidates: [conservative, { ...adjustedMargin, plan: {
      ...adjustedMargin.plan,
      horizon_economics: { net_margin_brl: Number.NaN },
    } }],
  }), false)
})

test('all-infeasible response carries the complete set but no selected action', () => {
  const infeasible = {
    ...selectedDecision,
    candidate_hash: null,
    decision_id: null,
    candidate_id: null,
    candidate_count: 2,
    status: 'ABSTAIN',
    decision: 'ABSTAIN',
    recommended_action: null,
    reason_codes: ['ALL_CANDIDATES_INFEASIBLE'],
    evidence: [
      { evidence_id: 'decision.snapshot.version', value: 4 },
      { evidence_id: `decision.candidate.${conservativeId}.service`, value: false },
      { evidence_id: `decision.candidate.${marginId}.service`, value: false },
    ],
    fallback_code: 'ALL_CANDIDATES_INFEASIBLE',
  }
  const html = render(infeasible)
  assert.equal(isValidDecision(infeasible, 'run-1', 'run-1', 4, candidateSet), true)
  assert.match(html, />ABSTAIN</)
  assert.match(html, /Every candidate fails the service feasibility gate/i)
  assert.match(html, /No export is approved/i)
  assert.doesNotMatch(html, /first validated action/)
})
