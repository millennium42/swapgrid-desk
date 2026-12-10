import { createElement as h } from 'react'

export function MarketAssessmentPanel({ assessment, currentVersion, onRequest, busy, disabled }) {
  const current = assessment && assessment.snapshot_version === currentVersion
  const live = Boolean(current && assessment.availability === 'LIVE')
  const status = live ? assessment.status : 'ABSTAIN'
  const summary = live
    ? assessment.summary
    : current
      ? assessment?.summary ?? ''
      : 'The run changed after this request. No assessment is available for the current snapshot.'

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
    }, busy ? 'Requesting assessment…' : 'Request market assessment'),
  ),
  assessment
    ? h('div', { className: 'market-assessment-result', role: 'status', 'aria-live': 'polite' },
      h('div', { className: 'market-assessment-status' },
        h('span', { className: `market-status-tag ${live ? 'market-status-live' : 'market-status-unavailable'}` }, live ? 'LIVE' : 'UNAVAILABLE'),
        h('strong', null, status),
        h('span', null, `Snapshot ${assessment.snapshot_version}`),
      ),
      h('p', null, summary),
      h('small', null, assessment.contract_version),
      live && assessment.risk_codes.length > 0
        ? h('p', { className: 'market-assessment-codes' }, `Risk codes: ${assessment.risk_codes.join(', ')}`)
        : null,
      live && assessment.evidence_ids.length > 0
        ? h('p', { className: 'market-assessment-evidence' }, `Evidence: ${assessment.evidence_ids.join(', ')}`)
        : null,
    )
    : h('p', { className: 'market-assessment-empty', role: 'status', 'aria-live': 'polite' }, 'No assessment requested for this snapshot.'),
  )
}
