import { createElement as h } from 'react'

const riskLabels = {
  PACK_UNAVAILABLE: 'Simulation marks the pack unavailable',
  PACK_QUARANTINED: 'Pack is in simulated quarantine',
  NO_EXPORT_HEADROOM: 'No energy remains above the modeled reserve',
}

const recommendationLabels = {
  KEEP_UNAVAILABLE: 'Keep the pack unavailable',
  KEEP_QUARANTINED: 'Keep the pack quarantined pending simulated inspection',
  REDUCE_EXPORT_TO_ZERO: 'Conservatively reduce this pack’s export capacity to zero for this snapshot',
}

const recommendationRisks = {
  KEEP_UNAVAILABLE: 'PACK_UNAVAILABLE',
  KEEP_QUARANTINED: 'PACK_QUARANTINED',
  REDUCE_EXPORT_TO_ZERO: 'NO_EXPORT_HEADROOM',
}

function isNonNegativeFinite(value) {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0
}

function isValidatedAssessment(assessment, assessmentRunId, currentRunId, currentVersion) {
  if (!assessment || assessmentRunId !== currentRunId
      || assessment.contract_version !== 'health-capacity-assessment.v1'
      || assessment.snapshot_version !== currentVersion
      || typeof assessment.input_hash !== 'string'
      || !/^[0-9a-f]{64}$/.test(assessment.input_hash)
      || !['OK', 'DEGRADED', 'ABSTAIN'].includes(assessment.status)
      || assessment.source !== 'LOCAL_SYNTHETIC_RULES'
      || assessment.wear_proxy_method !== 'CUMULATIVE_CHARGE_ADDED_PLUS_ENERGY_REMOVED_KWH'
      || !Array.isArray(assessment.risk_codes)
      || !Array.isArray(assessment.evidence_ids)
      || !Array.isArray(assessment.observations)
      || !Array.isArray(assessment.recommendations)
      || new Set(assessment.risk_codes).size !== assessment.risk_codes.length
      || new Set(assessment.evidence_ids).size !== assessment.evidence_ids.length
      || assessment.risk_codes.some((code) => !Object.hasOwn(riskLabels, code))
      || assessment.evidence_ids.some((id) => typeof id !== 'string')) return false

  if (assessment.status === 'ABSTAIN') {
    return ['INVALID_SNAPSHOT', 'INVALID_RESPONSE', 'SNAPSHOT_CHANGED'].includes(assessment.abstain_reason)
      && assessment.risk_codes.length === 0
      && assessment.evidence_ids.length === 0
      && assessment.observations.length === 0
      && assessment.recommendations.length === 0
  }

  if (assessment.abstain_reason !== null || assessment.observations.length === 0
      || assessment.evidence_ids.length === 0
      || (assessment.status === 'OK' && (assessment.risk_codes.length > 0 || assessment.recommendations.length > 0))
      || (assessment.status === 'DEGRADED' && assessment.risk_codes.length === 0)) return false

  const evidenceIds = new Set(assessment.evidence_ids)
  const packIds = new Set()
  for (const pack of assessment.observations) {
    if (!pack || typeof pack.pack_id !== 'string' || packIds.has(pack.pack_id)
        || !['AVAILABLE', 'UNAVAILABLE', 'QUARANTINED'].includes(pack.availability_status)
        || !['energy_kwh', 'minimum_reserve_kwh', 'energy_above_reserve_kwh', 'export_headroom_kwh',
          'configured_charge_limit_kw', 'configured_export_limit_kw', 'throughput_proxy_kwh'].every((key) => isNonNegativeFinite(pack[key]))
        || (pack.maximum_stored_energy_kwh !== null && !isNonNegativeFinite(pack.maximum_stored_energy_kwh))
        || !Array.isArray(pack.evidence_ids) || pack.evidence_ids.length !== 3
        || pack.evidence_ids.some((id) => !evidenceIds.has(id))) return false
    packIds.add(pack.pack_id)
  }

  for (const recommendation of assessment.recommendations) {
    if (!recommendation || !packIds.has(recommendation.pack_id)
        || !Object.hasOwn(recommendationLabels, recommendation.code)
        || !assessment.risk_codes.includes(recommendationRisks[recommendation.code])
        || !Array.isArray(recommendation.evidence_ids)
        || recommendation.evidence_ids.length !== 1
        || recommendation.evidence_ids.some((id) => !evidenceIds.has(id))) return false
  }
  return true
}

function formatEnergy(value) {
  return `${value.toFixed(2)} kWh`
}

export function HealthCapacityAssessmentPanel({ assessment, assessmentRunId, currentRunId, currentVersion, onRequest, busy, disabled }) {
  const current = assessment && assessmentRunId === currentRunId && assessment.snapshot_version === currentVersion
  const valid = isValidatedAssessment(assessment, assessmentRunId, currentRunId, currentVersion)
  const status = valid ? assessment.status : assessment ? 'ABSTAIN' : 'NOT REQUESTED'
  const hasCurrentResult = Boolean(valid && assessment.status !== 'ABSTAIN')

  return h('section', {
    className: 'panel health-capacity-panel',
    'aria-labelledby': 'health-capacity-title',
    'aria-busy': busy,
  },
  h('div', { className: 'health-capacity-heading' },
    h('div', null,
      h('p', { className: 'panel-eyebrow' }, 'HEALTH & CAPACITY SPECIALIST'),
      h('h2', { id: 'health-capacity-title' }, 'Health & capacity assessment'),
      h('p', { className: 'health-capacity-copy' }, 'Read-only review of synthetic pack availability, modeled energy limits, and ledger throughput.'),
      h('p', { className: 'health-capacity-copy' }, 'Pack-level export headroom is a physical upper bound before service matching; it is not a dispatch plan.'),
      h('p', { className: 'health-capacity-copy' }, 'No sensor telemetry is modeled. The throughput proxy is not SoH, remaining life, or a real diagnosis.'),
      h('p', { className: 'health-capacity-copy' }, 'This panel uses local deterministic rules. Provider review in the coordinated round is separately opt-in and off by default.'),
      h('p', { className: 'health-capacity-copy' }, 'Both are read-only: no limit changes, quarantine release, real diagnosis, or pack commands.'),
    ),
    h('button', {
      className: 'button button-secondary',
      type: 'button',
      onClick: onRequest,
      disabled: disabled || busy,
    }, busy ? 'Assessing synthetic facts…' : 'Assess health & capacity'),
  ),
  h('div', { className: 'health-assessment-result' },
    h('div', { className: 'health-assessment-status', role: 'status', 'aria-live': 'polite' },
      h('div', null,
        h('span', null, 'Source'),
        h('strong', { className: 'health-source-tag' }, 'LOCAL SYNTHETIC'),
      ),
      h('div', null,
        h('span', null, 'Assessment'),
        h('strong', null, status),
      ),
      current && h('span', { className: 'health-assessment-version' }, `Snapshot ${assessment.snapshot_version}`),
    ),
    !assessment
      ? h('p', { className: 'health-assessment-empty' }, 'No health and capacity assessment requested for this run.')
      : !current
        ? h('p', { className: 'health-assessment-empty' }, 'The run or snapshot changed. No previous assessment is available for the current state.')
        : !valid
          ? h('p', { className: 'health-assessment-empty' }, 'No validated health and capacity assessment is available.')
          : assessment.status === 'ABSTAIN'
            ? h('p', { className: 'health-assessment-empty' }, `The specialist abstained (${assessment.abstain_reason}). No risk or recommendation was asserted.`)
            : assessment.status === 'OK'
              ? h('p', { className: 'health-assessment-empty' }, 'No synthetic risk flags were found. OK is limited to the modeled facts and is not a health clearance.')
              : h('p', { className: 'health-assessment-risks' }, `Synthetic risks: ${assessment.risk_codes.map((code) => riskLabels[code]).join('; ')}`),
    hasCurrentResult && assessment.recommendations.length > 0
      ? h('div', { className: 'health-assessment-recommendations' },
        h('h3', null, 'Conservative recommendations · no changes applied'),
        h('ul', null, assessment.recommendations.map((item) => h('li', { key: `${item.pack_id}-${item.code}` },
          h('strong', null, `Pack ${item.pack_id}: `), recommendationLabels[item.code],
          h('small', null, ` Evidence: ${item.evidence_ids.join(', ')}`),
        ))),
      )
      : null,
    hasCurrentResult
      ? h('ul', { className: 'health-pack-list', 'aria-label': 'Synthetic pack health and capacity observations' },
        assessment.observations.map((pack) => h('li', { className: 'health-pack-card', key: pack.pack_id },
          h('div', { className: 'health-pack-heading' },
            h('strong', null, `Pack ${pack.pack_id}`),
            h('span', { className: `health-pack-state health-pack-state-${pack.availability_status.toLowerCase()}` }, pack.availability_status),
          ),
          h('dl', { className: 'health-pack-facts' },
            h('div', null, h('dt', null, 'Energy / reserve'), h('dd', null, `${formatEnergy(pack.energy_kwh)} / ${formatEnergy(pack.minimum_reserve_kwh)}`)),
            h('div', null, h('dt', null, 'Energy above reserve'), h('dd', null, formatEnergy(pack.energy_above_reserve_kwh))),
            h('div', null, h('dt', null, 'Pack-level export headroom'), h('dd', null, formatEnergy(pack.export_headroom_kwh))),
            h('div', null, h('dt', null, 'Configured charge / export'), h('dd', null, `${pack.configured_charge_limit_kw.toFixed(2)} / ${pack.configured_export_limit_kw.toFixed(2)} kW`)),
            h('div', null, h('dt', null, 'Maximum stored energy'), h('dd', null, pack.maximum_stored_energy_kwh === null ? 'Not modeled' : formatEnergy(pack.maximum_stored_energy_kwh))),
            h('div', null, h('dt', null, 'Throughput proxy'), h('dd', null, formatEnergy(pack.throughput_proxy_kwh))),
          ),
        )),
      )
      : null,
    hasCurrentResult && h('details', { className: 'health-evidence-details' },
      h('summary', null, `Allowlisted evidence references (${assessment.evidence_ids.length})`),
      h('ul', null, assessment.evidence_ids.map((id) => h('li', { key: id }, id))),
    ),
    hasCurrentResult && h('p', { className: 'health-wear-note' }, 'Wear proxy method: cumulative pack-side energy added by charging plus energy removed by export. It indicates simulated throughput exposure only; it is not a measured degradation or remaining-life estimate.'),
    valid && h('small', { className: 'health-assessment-contract' }, `${assessment.contract_version} · ${assessment.input_hash}`),
  ),
  )
}
