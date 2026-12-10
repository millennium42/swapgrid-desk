import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { ServiceAssessmentPanel } from './ServiceAssessmentPanel.mjs'

const baseAssessment = {
  contract_version: 'service-assessment.v2',
  snapshot_version: 4,
  input_hash: 'a'.repeat(64),
  status: 'DEGRADED',
  risk_codes: ['DEADLINE_AT_RISK'],
  evidence_ids: ['service.queue.slot_1'],
  availability: 'LIVE',
  provider: 'groq',
  model: 'openai/gpt-oss-20b',
  unavailable_reason: null,
  fallback_reason: null,
}

function render(assessment, currentVersion = 4, disabled = false) {
  return renderToStaticMarkup(createElement(ServiceAssessmentPanel, {
    assessment,
    currentVersion,
    onRequest() {},
    busy: false,
    disabled,
  }))
}

test('shows provider availability separately from assessment status and cites evidence', () => {
  const html = render(baseAssessment)
  assert.match(html, /Provider/)
  assert.match(html, /LIVE/)
  assert.match(html, /Assessment/)
  assert.match(html, /DEGRADED/)
  assert.match(html, /deadline is within one interval/i)
  assert.match(html, /service\.queue\.slot_1/)
})

test('labels a secondary provider as PROVIDER FALLBACK and names the provider that answered', () => {
  const html = render({
    ...baseAssessment,
    availability: 'PROVIDER_FALLBACK',
    provider: 'gemini',
    model: 'gemini-3.5-flash-lite',
  })
  assert.match(html, /Provider fallback/)
  assert.match(html, /PROVIDER FALLBACK/)
  assert.match(html, /service-status-provider-fallback/)
  assert.ok(html.includes('gemini'))
  assert.ok(html.includes('gemini-3.5-flash-lite'))
  assert.match(html, /service\.queue\.slot_1/)
})

test('accepts validated Cloudflare and Gemini provider metadata', () => {
  for (const [provider, model] of [
    ['cloudflare', '@cf/openai/gpt-oss-20b'],
    ['gemini', 'gemini-3.5-flash-lite'],
  ]) {
    const html = render({ ...baseAssessment, provider, model })
    assert.match(html, /LIVE/)
    assert.match(html, new RegExp(`${provider} · ${model.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`))
    assert.match(html, /service\.queue\.slot_1/)
  }
})

test('labels a validated local fallback separately from provider availability', () => {
  const html = render({
    ...baseAssessment,
    availability: 'DETERMINISTIC',
    provider: null,
    model: null,
    unavailable_reason: null,
    fallback_reason: 'provider_unavailable',
  })
  assert.match(html, /Source/)
  assert.match(html, /DETERMINISTIC/)
  assert.match(html, /Local deterministic fallback: configured providers were unavailable/i)
  assert.match(html, /service\.queue\.slot_1/)
  assert.doesNotMatch(html, />LIVE</)
})

test('accepts each supported provider and model pair only', () => {
  for (const [provider, model] of [
    ['groq', 'openai/gpt-oss-20b'],
    ['cloudflare', '@cf/openai/gpt-oss-20b'],
    ['gemini', 'gemini-3.5-flash-lite'],
  ]) {
    const html = render({ ...baseAssessment, provider, model })
    assert.match(html, />LIVE</)
    assert.ok(html.includes(provider))
    assert.ok(html.includes(model))
  }

  const mismatch = render({ ...baseAssessment, provider: 'cloudflare', model: 'gemini-3.5-flash-lite' })
  assert.match(mismatch, /UNAVAILABLE/)
  assert.doesNotMatch(mismatch, /service\.queue\.slot_1/)
})

test('does not show LIVE for a stale or malformed provider response', () => {
  const stale = render(baseAssessment, 5)
  assert.match(stale, /UNAVAILABLE/)
  assert.match(stale, /ABSTAIN/)
  assert.match(stale, /run changed after this request/i)
  assert.doesNotMatch(stale, /service\.queue\.slot_1/)
  assert.doesNotMatch(stale, />LIVE</)

  for (const invalid of [
    { ...baseAssessment, provider: null },
    { ...baseAssessment, model: null },
    { ...baseAssessment, provider: 'groq', model: 'gemini-3.5-flash-lite' },
    { ...baseAssessment, contract_version: 'service-assessment.v1' },
    { ...baseAssessment, input_hash: 'bad-hash' },
  ]) {
    const html = render(invalid)
    assert.match(html, /UNAVAILABLE/)
    assert.doesNotMatch(html, />LIVE</)
    assert.doesNotMatch(html, /service\.queue\.slot_1/)
  }
})

test('shows an unavailable provider separately from an abstaining assessment', () => {
  const html = render({
    ...baseAssessment,
    availability: 'UNAVAILABLE',
    status: 'ABSTAIN',
    provider: null,
    model: null,
    risk_codes: [],
    evidence_ids: [],
    unavailable_reason: 'provider_disabled',
    fallback_reason: null,
  })
  assert.match(html, /UNAVAILABLE/)
  assert.match(html, /ABSTAIN/)
  assert.doesNotMatch(html, /service-status-live/)
  assert.doesNotMatch(html, /service\.queue\.slot_1/)
})

test('shows the opt-in and cost notice and exposes a disabled request button', () => {
  const html = render(null, 4, true)
  assert.match(html, /disabled by default/i)
  assert.match(html, /may use quota or incur charges/i)
  assert.match(html, /Request service assessment/)
  assert.match(html, /disabled=""/)
  assert.match(html, /NOT REQUESTED/)
})
