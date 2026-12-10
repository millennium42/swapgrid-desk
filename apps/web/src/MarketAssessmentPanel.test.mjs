import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MarketAssessmentPanel } from './MarketAssessmentPanel.mjs'

const baseAssessment = {
  contract_version: 'market-assessment.v2',
  snapshot_version: 4,
  input_hash: 'a'.repeat(64),
  status: 'DEGRADED',
  summary: 'Current gross spread is positive; net profitability is unassessed.',
  risk_codes: ['GROSS_SPREAD_POSITIVE', 'NO_FUTURE_PRICE_SIGNAL'],
  evidence_ids: ['market.current_gross_spread', 'market.price_scope'],
  availability: 'LIVE',
  provider: 'groq',
  model: 'openai/gpt-oss-20b',
  unavailable_reason: null,
  fallback_reason: null,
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
  assert.match(html, /DEGRADED/)
  assert.match(html, /market\.current_gross_spread/)
})

test('rejects an OK result with risks or a degraded result without risks', () => {
  for (const invalid of [
    { ...baseAssessment, status: 'OK' },
    { ...baseAssessment, risk_codes: [] },
  ]) {
    const html = render(invalid)
    assert.match(html, /UNAVAILABLE/)
    assert.match(html, /ABSTAIN/)
    assert.doesNotMatch(html, /market\.current_gross_spread/)
  }
})

test('labels an alternate provider as PROVIDER FALLBACK and names the provider that answered', () => {
  const html = render({
    ...baseAssessment,
    availability: 'PROVIDER_FALLBACK',
    provider: 'cloudflare',
    model: '@cf/openai/gpt-oss-20b',
  })
  assert.match(html, /PROVIDER FALLBACK/)
  assert.match(html, /market-status-provider-fallback/)
  assert.ok(html.includes('cloudflare'))
  assert.ok(html.includes('@cf/openai/gpt-oss-20b'))
  assert.match(html, /market\.current_gross_spread/)
})

test('labels a validated local fallback as DETERMINISTIC and shows its evidence', () => {
  const html = render({
    ...baseAssessment,
    status: 'DEGRADED',
    risk_codes: ['GROSS_SPREAD_POSITIVE', 'NO_FUTURE_PRICE_SIGNAL'],
    availability: 'DETERMINISTIC',
    provider: null,
    model: null,
    unavailable_reason: null,
    fallback_reason: 'provider_disabled',
  })
  assert.match(html, /DETERMINISTIC/)
  assert.match(html, /Local deterministic fallback: no provider was enabled/i)
  assert.match(html, /market\.current_gross_spread/)
  assert.doesNotMatch(html, />LIVE</)
  assert.match(html, /market-status-deterministic/)
})

test('accepts only the supported provider and model pairs', () => {
  for (const [provider, model] of [
    ['groq', 'openai/gpt-oss-20b'],
    ['cloudflare', '@cf/openai/gpt-oss-20b'],
    ['gemini', 'gemini-3.5-flash-lite'],
  ]) {
    const html = render({ ...baseAssessment, provider, model })
    assert.match(html, /LIVE/)
    assert.ok(html.includes(provider))
    assert.ok(html.includes(model))
  }

  const mismatch = render({ ...baseAssessment, provider: 'groq', model: 'gemini-3.5-flash-lite' })
  assert.match(mismatch, /UNAVAILABLE/)
  assert.equal(mismatch.includes('market.current_gross_spread'), false)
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
    fallback_reason: null,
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

test('rejects the previous contract version without exposing assessment evidence', () => {
  const html = render({ ...baseAssessment, contract_version: 'market-assessment.v1' })
  assert.match(html, /UNAVAILABLE/)
  assert.match(html, /ABSTAIN/)
  assert.doesNotMatch(html, /market\.current_gross_spread/)
})

test('rejects a deterministic fallback without a closed fallback reason', () => {
  const html = render({
    ...baseAssessment,
    availability: 'DETERMINISTIC',
    provider: null,
    model: null,
    unavailable_reason: null,
    fallback_reason: 'unknown_reason',
  })
  assert.match(html, /UNAVAILABLE/)
  assert.match(html, /ABSTAIN/)
  assert.doesNotMatch(html, /market\.current_gross_spread/)
})

test('warns that provider calls need opt-in and may incur charges', () => {
  const html = render(null)
  assert.match(html, /disabled by default/i)
  assert.match(html, /may use quota or incur charges/i)
})
