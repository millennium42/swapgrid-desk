import { createElement as h } from 'react'

const riskLabels = {
  DEADLINE_PASSED: 'A queue deadline has passed',
  DEADLINE_AT_RISK: 'A queue deadline is within one interval',
  FAMILY_COMPATIBILITY_GAP: 'No dispatchable stock matches a queued family',
  DISPATCHABLE_STOCK_SHORTFALL: 'Dispatchable stock cannot cover the queued requirements',
}

const providerModels = {
  groq: 'openai/gpt-oss-20b',
  cloudflare: '@cf/openai/gpt-oss-20b',
  gemini: 'gemini-3.5-flash-lite',
}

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
  if (!assessment || assessment.contract_version !== 'service-assessment.v2'
      || assessment.snapshot_version !== currentVersion
      || typeof assessment.input_hash !== 'string'
      || !/^[0-9a-f]{64}$/.test(assessment.input_hash)
      || !['OK', 'DEGRADED', 'ABSTAIN'].includes(assessment.status)
      || !Array.isArray(assessment.risk_codes)
      || !Array.isArray(assessment.evidence_ids)
      || assessment.risk_codes.some((code) => !Object.hasOwn(riskLabels, code))
      || assessment.evidence_ids.some((id) => typeof id !== 'string')
      || assessment.risk_codes.length !== new Set(assessment.risk_codes).size
      || assessment.evidence_ids.length !== new Set(assessment.evidence_ids).size) return false

  if (assessment.status === 'ABSTAIN') {
    if (assessment.risk_codes.length || assessment.evidence_ids.length) return false
  } else if (!assessment.evidence_ids.length
      || (assessment.status === 'OK' && assessment.risk_codes.length)
      || (assessment.status === 'DEGRADED' && !assessment.risk_codes.length)) return false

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

export function ServiceAssessmentPanel({ assessment, currentVersion, onRequest, busy, disabled }) {
  const current = assessment && assessment.snapshot_version === currentVersion
  const valid = isValidatedAssessment(assessment, currentVersion)
  const live = Boolean(valid && assessment.availability === 'LIVE')
  const providerFallback = Boolean(valid && assessment.availability === 'PROVIDER_FALLBACK')
  const deterministic = Boolean(valid && assessment.availability === 'DETERMINISTIC')
  const sourceStatus = valid
    ? assessment.availability === 'PROVIDER_FALLBACK' ? 'PROVIDER FALLBACK' : assessment.availability
    : assessment ? 'UNAVAILABLE' : 'NOT REQUESTED'
  const sourceStatusClass = sourceStatus.toLowerCase().replaceAll(' ', '-')
  const assessmentStatus = valid ? assessment.status : 'ABSTAIN'
  const sourceLabel = deterministic ? 'Source' : providerFallback ? 'Provider fallback' : 'Provider'
  const sourceDetail = live || providerFallback
    ? `${assessment.provider} · ${assessment.model}`
    : deterministic
      ? `Local deterministic fallback: ${fallbackReasonLabels[assessment.fallback_reason]}.`
      : null

  return h('section', {
    className: 'panel service-advisor-panel',
    'aria-labelledby': 'service-advisor-title',
    'aria-busy': busy,
  },
  h('div', { className: 'service-advisor-heading' },
    h('div', null,
      h('p', { className: 'panel-eyebrow' }, 'SERVICE SPECIALIST'),
      h('h2', { id: 'service-advisor-title' }, 'Service assessment'),
      h('p', { className: 'service-advisor-copy' }, 'Read-only review of the active queue, deadlines, family compatibility, and dispatchable stock.'),
      h('p', { className: 'service-advisor-copy' }, 'The specialist can only flag risks and cite server evidence. It cannot change orders, reserve packs, accept delays, choose kW, dispatch, or commit.'),
      h('p', { className: 'service-advisor-copy' }, 'Provider calls are disabled by default. After API opt-in, this click sends only service queue and stock facts with snapshot and evidence metadata; it may use quota or incur charges depending on the provider account tier.'),
    ),
    h('button', {
      className: 'button button-secondary',
      type: 'button',
      onClick: onRequest,
      disabled: disabled || busy,
    }, busy ? 'Requesting assessment...' : 'Request service assessment'),
  ),
  h('div', { className: 'service-assessment-result', role: 'status', 'aria-live': 'polite' },
    h('div', { className: 'service-assessment-status' },
      h('div', null,
        h('span', null, sourceLabel),
        h('strong', { className: `service-status-tag service-status-${sourceStatusClass}` }, sourceStatus),
      ),
      h('div', null,
        h('span', null, 'Assessment'),
        h('strong', null, assessmentStatus),
      ),
      current && h('span', { className: 'service-assessment-version' }, `Snapshot ${assessment.snapshot_version}`),
    ),
    !assessment
      ? h('p', { className: 'service-assessment-empty' }, 'No assessment requested for this snapshot.')
      : !valid
        ? h('p', { className: 'service-assessment-empty' }, current
          ? 'No validated service assessment is available.'
          : 'The run changed after this request. No assessment is available for the current snapshot.')
        : assessment.status === 'ABSTAIN'
          ? h('p', { className: 'service-assessment-empty' }, live
            ? 'The provider abstained; no service risk was asserted.'
            : 'No validated service assessment is available.')
          : assessment.status === 'OK'
            ? h('p', { className: 'service-assessment-empty' }, 'No service risk was flagged from the available evidence.')
            : h('p', { className: 'service-assessment-codes' }, `Service risks: ${assessment.risk_codes.map((code) => riskLabels[code]).join('; ')}`),
    valid && sourceDetail ? h('p', { className: 'service-assessment-source' }, sourceDetail) : null,
    valid && assessment.status !== 'ABSTAIN' && assessment.evidence_ids.length > 0
      ? h('p', { className: 'service-assessment-evidence' }, `Evidence: ${assessment.evidence_ids.join(', ')}`)
      : null,
    valid ? h('small', null, assessment.contract_version) : null,
  ),
  )
}
