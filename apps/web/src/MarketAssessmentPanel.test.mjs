import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MarketAssessmentPanel } from './MarketAssessmentPanel.mjs'

const baseAssessment = {
  contract_version: 'market-assessment.v1',
  snapshot_version: 4,
  input_hash: 'a'.repeat(64),
  status: 'OK',
  summary: 'Current gross spread is positive; net profitability is unassessed.',
  risk_codes: ['GROSS_SPREAD_POSITIVE'],
  evidence_ids: ['market.current_gross_spread'],
  availability: 'LIVE',
  provider: 'groq',
  model: 'openai/gpt-oss-20b',
  unavailable_reason: null,
}

function render(assessment, currentVersion = 4) {
  return renderToStaticMarkup(createElement(MarketAssessmentPanel, {
    assessment,
    currentVersion,
    onRequest() {},
    busy: false,
    disabled: false,
  }))
}

test('shows LIVE only for a validated current assessment and exposes evidence', () => {
  const html = render(baseAssessment)
  assert.match(html, /LIVE/)
  assert.match(html, /OK/)
  assert.match(html, /market\.current_gross_spread/)
})

test('shows UNAVAILABLE and ABSTAIN without displaying an assessment as live', () => {
  const html = render({
    ...baseAssessment,
    availability: 'UNAVAILABLE',
    status: 'ABSTAIN',
    provider: null,
    model: null,
    summary: 'No validated market assessment is available.',
    risk_codes: [],
    evidence_ids: [],
    unavailable_reason: 'secret_missing',
  })
  assert.match(html, /UNAVAILABLE/)
  assert.match(html, /ABSTAIN/)
  assert.doesNotMatch(html, /market-status-live/)
})

test('does not show a live result for a previous snapshot', () => {
  const html = render(baseAssessment, 5)
  assert.match(html, /UNAVAILABLE/)
  assert.match(html, /ABSTAIN/)
  assert.match(html, /run changed after this request/i)
  assert.doesNotMatch(html, /market\.current_gross_spread/)
})

test('warns that provider calls need opt-in and may incur charges', () => {
  const html = render(null)
  assert.match(html, /disabled by default/i)
  assert.match(html, /may use quota or incur charges/i)
})
