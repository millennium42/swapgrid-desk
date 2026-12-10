import { createElement as h } from 'react'

const providerModels = {
  groq: 'openai/gpt-oss-20b',
  cloudflare: '@cf/openai/gpt-oss-20b',
  gemini: 'gemini-3.5-flash-lite',
}

const riskCodes = new Set([
  'GROSS_SPREAD_POSITIVE',
  'GROSS_SPREAD_NEGATIVE',
  'NO_FUTURE_PRICE_SIGNAL',
  'INSUFFICIENT_EVIDENCE',
])

const fallbackReasons = new Set([
  'provider_disabled',
  'secret_missing',
  'eligibility_unconfirmed',
  'provider_unavailable',
  'invalid_response',
  'deadline_exceeded',
  'budget_exhausted',
  'live_quota_exhausted',
  'daily_quota_exhausted',
  'provider_daily_quota_exhausted',
  'live_concurrency_limited',
])

const fallbackReasonLabels = {
  provider_disabled: 'no provider was enabled',
  secret_missing: 'provider credentials are missing',
  eligibility_unconfirmed: 'provider eligibility was not confirmed',
  provider_unavailable: 'configured providers were unavailable',
  invalid_response: 'provider responses did not validate',
  deadline_exceeded: 'the 12-second live response deadline was reached',
  budget_exhausted: 'the round reached its HTTP attempt budget',
  live_quota_exhausted: 'this session reached its live round quota',
  daily_quota_exhausted: 'the demo reached its shared daily attempt quota',
  provider_daily_quota_exhausted: 'this provider reached its configured daily quota',
  live_concurrency_limited: 'both live round slots are in use',
}

function isValidatedAssessment(assessment, currentVersion) {
  if (!assessment || assessment.contract_version !== 'market-assessment.v2'
      || assessment.snapshot_version !== currentVersion
      || typeof assessment.input_hash !== 'string'
      || !/^[0-9a-f]{64}$/.test(assessment.input_hash)
      || !['OK', 'DEGRADED', 'ABSTAIN'].includes(assessment.status)
      || typeof assessment.summary !== 'string'
      || !assessment.summary.trim()
      || !Array.isArray(assessment.risk_codes)
      || !Array.isArray(assessment.evidence_ids)
      || assessment.risk_codes.some((code) => !riskCodes.has(code))
      || assessment.evidence_ids.some((id) => typeof id !== 'string')
      || assessment.risk_codes.length !== new Set(assessment.risk_codes).size
      || assessment.evidence_ids.length !== new Set(assessment.evidence_ids).size) return false

  if (assessment.status === 'ABSTAIN' && (assessment.risk_codes.length || assessment.evidence_ids.length)) return false
  if (assessment.status === 'OK' && assessment.risk_codes.length) return false
  if (assessment.status === 'DEGRADED' && !assessment.risk_codes.length) return false
  if (assessment.status !== 'ABSTAIN' && !assessment.evidence_ids.length) return false

  if (assessment.availability === 'LIVE' || assessment.availability === 'PROVIDER_FALLBACK') {
    return providerModels[assessment.provider] === assessment.model
      && assessment.unavailable_reason === null
      && assessment.fallback_reason === null
  }
  if (assessment.availability === 'DETERMINISTIC') {
    return assessment.status !== 'ABSTAIN'
      && assessment.provider === null
      && assessment.model === null
      && assessment.unavailable_reason === null
      && fallbackReasons.has(assessment.fallback_reason)
  }
  return assessment.availability === 'UNAVAILABLE'
    && assessment.status === 'ABSTAIN'
    && assessment.provider === null
    && assessment.model === null
    && typeof assessment.unavailable_reason === 'string'
    && assessment.fallback_reason === null
}

export function MarketAssessmentPanel({ assessment, currentVersion, onRequest, busy, disabled }) {
  const current = assessment && assessment.snapshot_version === currentVersion
  const valid = Boolean(current && isValidatedAssessment(assessment, currentVersion))
  const sourceStatus = valid
    ? assessment.availability === 'PROVIDER_FALLBACK' ? 'PROVIDER FALLBACK' : assessment.availability
    : assessment ? 'UNAVAILABLE' : 'NOT REQUESTED'
  const sourceStatusClass = sourceStatus.toLowerCase().replaceAll(' ', '-')
  const status = valid ? assessment.status : 'ABSTAIN'
  const summary = valid
    ? assessment.summary
    : current
      ? 'No validated market assessment is available for this snapshot.'
      : assessment
        ? 'The run changed after this request. No assessment is available for the current snapshot.'
        : 'No assessment requested for this snapshot.'
  const sourceDetail = valid && ['LIVE', 'PROVIDER_FALLBACK'].includes(assessment.availability)
    ? `${assessment.provider} · ${assessment.model}`
    : valid && assessment.availability === 'DETERMINISTIC'
      ? `Local deterministic fallback: ${fallbackReasonLabels[assessment.fallback_reason]}.`
      : null

  return h('section', {
    className: 'panel market-advisor-panel',
    'aria-labelledby': 'market-advisor-title',
    'aria-busy': busy,
  },
  h('div', { className: 'market-advisor-heading' },
    h('div', null,
      h('p', { className: 'panel-eyebrow' }, 'MARKET SPECIALIST'),
      h('h2', { id: 'market-advisor-title' }, 'Market assessment'),
      h('p', { className: 'market-advisor-copy' }, 'Read-only view of the current synthetic tariffs. It cannot plan or commit dispatch.'),
      h('p', { className: 'market-advisor-copy' }, 'Provider calls are disabled by default. After API opt-in, this click sends only current synthetic tariff facts with snapshot and evidence metadata; it may use quota or incur charges depending on the provider account tier.'),
    ),
    h('button', {
      className: 'button button-secondary',
      type: 'button',
      onClick: onRequest,
      disabled: disabled || busy,
    }, busy ? 'Requesting assessment...' : 'Request market assessment'),
  ),
  assessment
    ? h('div', { className: 'market-assessment-result', role: 'status', 'aria-live': 'polite' },
      h('div', { className: 'market-assessment-status' },
        h('span', { className: `market-status-tag market-status-${sourceStatusClass}` }, sourceStatus),
        h('strong', null, status),
        h('span', null, `Snapshot ${assessment.snapshot_version}`),
      ),
      h('p', null, summary),
      valid && sourceDetail ? h('p', { className: 'market-assessment-source' }, sourceDetail) : null,
      valid ? h('small', null, assessment.contract_version) : null,
      valid && status !== 'ABSTAIN' && assessment.risk_codes.length > 0
        ? h('p', { className: 'market-assessment-codes' }, `Risk codes: ${assessment.risk_codes.join(', ')}`)
        : null,
      valid && status !== 'ABSTAIN' && assessment.evidence_ids.length > 0
        ? h('p', { className: 'market-assessment-evidence' }, `Evidence: ${assessment.evidence_ids.join(', ')}`)
        : null,
    )
    : h('p', { className: 'market-assessment-empty', role: 'status', 'aria-live': 'polite' }, 'No assessment requested for this snapshot.'),
  )
}
