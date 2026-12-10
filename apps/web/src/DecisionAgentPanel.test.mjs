import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { DecisionAgentPanel } from './DecisionAgentPanel.mjs'

const candidateId = '12345678-1234-4234-8234-123456789abc'
const inputHash = 'a'.repeat(64)
const candidateSetHash = 'b'.repeat(64)
const candidate = {
  candidate_id: candidateId,
  candidate_ids: [candidateId],
  snapshot_version: 4,
  cursor: 0,
  virtual_time: '2026-01-01T17:00:00Z',
  input_hash: inputHash,
  candidate_set_hash: candidateSetHash,
  profile_version: 'appendix-a-variant-synthetic-v2',
  strategy: 'deterministic-mpc',
  plan: {
    action: { packs: [], import_kw: 0, export_kw: 1 },
    action_economics: { net_margin_brl: 0.2 },
  },
}
const selectedDecision = {
  contract_version: 'decision-agent.v1',
  source: 'LOCAL_DETERMINISTIC_POLICY',
  snapshot_version: 4,
  input_hash: inputHash,
  candidate_set_hash: candidateSetHash,
  candidate_id: candidateId,
  candidate_count: 1,
  status: 'OK',
  decision: 'QUOTE',
  recommended_action: 'SELL',
  preview_only: true,
  reason_codes: ['PHYSICAL_VALIDATED', 'SERVICE_PRIORITY', 'ADJUSTED_MARGIN', 'SINGLE_CANDIDATE', 'QUOTE_ONLY'],
  evidence: [
    { evidence_id: 'decision.snapshot.version', value: 4 },
    { evidence_id: `decision.candidate.${candidateId}.physical`, value: true },
    { evidence_id: `decision.candidate.${candidateId}.action`, value: 'SELL' },
    { evidence_id: `decision.candidate.${candidateId}.margin_brl`, value: 0.2 },
  ],
  fallback_code: 'NONE',
}

function render(decision, {
  decisionRunId = 'run-1', currentRunId = 'run-1', currentVersion = 4,
  currentCandidate = candidate, staleNotice = false,
} = {}) {
  return renderToStaticMarkup(createElement(DecisionAgentPanel, {
    decision,
    decisionRunId,
    currentRunId,
    currentVersion,
    candidate: currentCandidate,
    staleNotice,
  }))
}

test('shows a local read-only quote bound to the emitted candidate and evidence', () => {
  const html = render(selectedDecision)
  assert.match(html, /LOCAL POLICY/)
  assert.match(html, /QUOTE · first validated action/)
  assert.match(html, />SELL</)
  assert.match(html, /preview only/i)
  assert.match(html, /No model call, commit, or free-form action is available/i)
  assert.match(html, /PHYSICAL_VALIDATED · SERVICE_PRIORITY · ADJUSTED_MARGIN/)
  assert.match(html, /decision\.candidate\..*\.physical/)
  assert.match(html, new RegExp(candidateSetHash))
})

test('clears candidate facts when the run or snapshot changes', () => {
  for (const options of [
    { currentVersion: 5 },
    { currentRunId: 'run-2' },
    { staleNotice: true },
  ]) {
    const html = render(selectedDecision, options)
    assert.match(html, />STALE</)
    assert.match(html, /previous candidate and evidence details were cleared/i)
    assert.doesNotMatch(html, new RegExp(candidateId))
    assert.doesNotMatch(html, new RegExp(inputHash))
    assert.doesNotMatch(html, new RegExp(candidateSetHash))
  }
})

test('shows a visible ABSTAIN and explicit fallback when no plan exists', () => {
  const html = render({
    ...selectedDecision,
    input_hash: null,
    candidate_set_hash: null,
    candidate_id: null,
    candidate_count: 0,
    status: 'ABSTAIN',
    decision: 'ABSTAIN',
    recommended_action: null,
    reason_codes: ['PLAN_ABSENT'],
    evidence: [{ evidence_id: 'decision.snapshot.version', value: 4 }],
    fallback_code: 'PLAN_REQUIRED',
  }, { currentCandidate: null })
  assert.match(html, />ABSTAIN</)
  assert.match(html, /No plan candidate is available/i)
  assert.match(html, /PLAN_ABSENT/)
  assert.doesNotMatch(html, new RegExp(candidateId))
})

test('fails closed on a mismatched candidate, unknown source, or non-allowlisted evidence', () => {
  for (const invalid of [
    { ...selectedDecision, candidate_id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa' },
    { ...selectedDecision, source: 'GROQ' },
    { ...selectedDecision, evidence: [{ evidence_id: 'real.pack.command', value: true }] },
    { ...selectedDecision, evidence: [...selectedDecision.evidence, {
      evidence_id: `decision.candidate.${candidateId}.unbounded_instruction`, value: 'export now',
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

test('fails closed when the candidate belongs to a different snapshot', () => {
  const html = render(selectedDecision, {
    currentCandidate: { ...candidate, snapshot_version: 3 },
  })
  assert.match(html, />ABSTAIN</)
  assert.match(html, /No validated decision is available/i)
  assert.doesNotMatch(html, /QUOTE Â· first validated action/)
})

test('all-infeasible fallback makes no action or export promise', () => {
  const html = render({
    ...selectedDecision,
    input_hash: null,
    candidate_set_hash: candidateSetHash,
    candidate_id: null,
    candidate_count: 1,
    status: 'ABSTAIN',
    decision: 'ABSTAIN',
    recommended_action: null,
    reason_codes: ['ALL_CANDIDATES_INFEASIBLE'],
    evidence: [
      { evidence_id: 'decision.snapshot.version', value: 4 },
      { evidence_id: `decision.candidate.${candidateId}.service`, value: false },
    ],
    fallback_code: 'ALL_CANDIDATES_INFEASIBLE',
  })
  assert.match(html, />ABSTAIN</)
  assert.match(html, /Every candidate fails the service feasibility gate/i)
  assert.match(html, /No export is approved/i)
  assert.doesNotMatch(html, /first validated action/)
})
