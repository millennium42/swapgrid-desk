import { createElement as h } from 'react'

const actions = ['BUY', 'HOLD', 'SELL']
const candidateEvidenceSuffixes = new Set([
  'action', 'physical', 'service', 'first_action_service', 'margin_brl',
  'cycling_dc_kwh', 'mode_changes', 'plan_hash',
])
const reasonCodes = [
  'PHYSICAL_VALIDATED', 'SERVICE_PRIORITY', 'ADJUSTED_MARGIN',
  'LOWER_CYCLING_TIEBREAK', 'FEWER_MODE_CHANGES_TIEBREAK', 'SINGLE_CANDIDATE',
  'QUOTE_ONLY', 'PLAN_ABSENT', 'STALE_SNAPSHOT', 'CANDIDATE_SET_INVALID',
  'CANDIDATE_NOT_EMITTED', 'CANDIDATE_INVALID', 'ALL_CANDIDATES_INFEASIBLE',
]
const fallbackMessages = {
  NONE: 'A validated candidate is quoted for review. No state change or dispatch was requested.',
  PLAN_REQUIRED: 'No plan candidate is available. Request a plan before reviewing a quote.',
  STALE_PLAN: 'The plan belongs to a stale snapshot. Replan before any step can be committed.',
  INVALID_CANDIDATE_SET: 'The candidate set or its hash did not match the emitted plan. No candidate was selected.',
  CANDIDATE_NOT_EMITTED: 'The requested candidate ID was not emitted for this run. No candidate was selected.',
  INVALID_PLAN: 'A stored candidate failed independent validation. No candidate was selected.',
  ALL_CANDIDATES_INFEASIBLE: 'Every candidate fails the service feasibility gate. No export is approved; replan after the state changes.',
}
const sha256 = /^[0-9a-f]{64}$/
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/

function actionFromCandidate(candidate) {
  const action = candidate?.plan?.action
  if (!action) return null
  if (action.import_kw > 1e-9) return 'BUY'
  if (action.export_kw > 1e-9) return 'SELL'
  return 'HOLD'
}

function sameIds(left, right) {
  return Array.isArray(left) && Array.isArray(right)
    && left.length === right.length && left.every((id, index) => id === right[index])
}

function close(left, right) {
  return Math.abs(left - right) <= Math.max(1e-7, 1e-8 * Math.max(Math.abs(left), Math.abs(right)))
}

function sameAction(left, right) {
  return close(left.import_kw, right.import_kw)
    && close(left.export_kw, right.export_kw)
    && left.packs.length === right.packs.length
    && left.packs.every((pack, index) => pack.pack_id === right.packs[index].pack_id
      && close(pack.charge_kw, right.packs[index].charge_kw)
      && close(pack.discharge_kw, right.packs[index].discharge_kw))
}

export function isValidCandidateSet(candidateSet, currentVersion = candidateSet?.snapshot_version) {
  if (!candidateSet || candidateSet.contract_version !== 'mpc-candidate-set.v2'
      || !uuid.test(candidateSet.candidate_set_id ?? '')
      || !Number.isInteger(candidateSet.snapshot_version)
      || candidateSet.snapshot_version !== currentVersion
      || !Number.isInteger(candidateSet.cursor) || candidateSet.cursor < 0
      || !sha256.test(candidateSet.input_hash ?? '')
      || !sha256.test(candidateSet.candidate_set_hash ?? '')
      || !Array.isArray(candidateSet.candidate_ids)
      || candidateSet.candidate_ids.length < 1 || candidateSet.candidate_ids.length > 3
      || candidateSet.candidate_count !== candidateSet.candidate_ids.length
      || new Set(candidateSet.candidate_ids).size !== candidateSet.candidate_ids.length
      || candidateSet.candidate_ids.some((id) => !uuid.test(id))
      || !Array.isArray(candidateSet.candidates)
      || candidateSet.candidates.length !== candidateSet.candidate_ids.length
      || candidateSet.candidates.some((item, index) => item?.candidate_id !== candidateSet.candidate_ids[index])
      || !candidateSet.candidate_hashes || typeof candidateSet.candidate_hashes !== 'object'
      || Object.keys(candidateSet.candidate_hashes).length !== candidateSet.candidate_ids.length
      || candidateSet.candidate_ids.some((id) => !sha256.test(candidateSet.candidate_hashes[id] ?? ''))
      || !Array.isArray(candidateSet.omissions)
      || candidateSet.strategy !== 'deterministic-mpc'
      || typeof candidateSet.profile_version !== 'string' || !candidateSet.profile_version) return false

  const actions = []
  const criteria = new Set()
  for (const candidate of candidateSet.candidates) {
    const action = candidate?.plan?.action
    const service = candidate?.service
    const plan = candidate?.plan
    const margin = plan?.action_economics?.net_margin_brl
    const horizon = plan?.horizon_economics
    if (candidate.contract_version !== 'mpc-candidate.v2'
        || !['SERVICE_CONSERVATIVE', 'ADJUSTED_MARGIN'].includes(candidate.criterion_id)
        || criteria.has(candidate.criterion_id)
        || !uuid.test(candidate.candidate_id ?? '')
        || candidate.candidate_hash !== candidateSet.candidate_hashes[candidate.candidate_id]
        || !sha256.test(candidate.candidate_hash ?? '')
        || typeof candidate.criterion_label !== 'string' || !candidate.criterion_label
        || typeof candidate.rationale !== 'string' || !candidate.rationale
        || candidate.plan?.input_version !== candidateSet.snapshot_version
        || candidate.plan?.input_hash !== candidateSet.input_hash
        || !action || !Array.isArray(action.packs)
        || !Number.isFinite(action.import_kw) || action.import_kw < 0
        || !Number.isFinite(action.export_kw) || action.export_kw < 0
        || !plan?.action_economics || !horizon
        || ['purchase_cost_brl', 'sale_revenue_brl', 'export_fees_brl', 'synthetic_wear_brl', 'net_margin_brl']
          .some((key) => !Number.isFinite(plan.action_economics[key]) || !Number.isFinite(horizon[key]))
        || action.packs.some((pack) => !pack || typeof pack.pack_id !== 'string'
          || !Number.isFinite(pack.charge_kw) || pack.charge_kw < 0
          || !Number.isFinite(pack.discharge_kw) || pack.discharge_kw < 0
          || (pack.charge_kw > 1e-9 && pack.discharge_kw > 1e-9))
        || new Set(action.packs.map((pack) => pack?.pack_id)).size !== action.packs.length
        || !close(action.import_kw, action.packs.reduce((total, pack) => total + pack.charge_kw, 0))
        || !close(action.export_kw, action.packs.reduce((total, pack) => total + pack.discharge_kw, 0))
        || (action.import_kw > 1e-9 && action.export_kw > 1e-9)
        || !Number.isFinite(margin)
        || !Array.isArray(candidate.plan.reservations)
        || !service || !Number.isInteger(service.reservation_feasible_count)
        || !Number.isInteger(service.reservation_eligible_count)
        || !Number.isInteger(service.reservation_count)
        || service.reservation_feasible_count < 0
        || service.reservation_eligible_count < 0
        || service.reservation_feasible_count > service.reservation_count
        || service.reservation_eligible_count > service.reservation_count
        || service.reservation_count !== candidate.plan.reservations.length
        || !Number.isFinite(service.reservation_shortfall_kwh)
        || service.reservation_shortfall_kwh < 0
        || typeof service.first_action_feasible !== 'boolean') return false
    if (candidate.plan.reservations.some((item) => !item
        || typeof item.reservation_id !== 'string' || !item.reservation_id
        || typeof item.pack_id !== 'string' || !item.pack_id
        || !Number.isInteger(item.due_step) || item.due_step < 1
        || !Number.isFinite(item.required_energy_kwh) || item.required_energy_kwh < 0
        || !Number.isFinite(item.energy_at_deadline_kwh) || item.energy_at_deadline_kwh < 0
        || !Number.isFinite(item.shortfall_kwh) || item.shortfall_kwh < 0
        || typeof item.feasible !== 'boolean')) return false
    criteria.add(candidate.criterion_id)
    if (actions.some((previous) => sameAction(previous, action))) return false
    actions.push(action)
  }
  return candidateSet.omissions.every((item) => item
    && typeof item.criterion_id === 'string'
    && ['DUPLICATE_FIRST_ACTION', 'OBJECTIVE_UNAVAILABLE', 'NO_STRESS_INPUTS'].includes(item.reason_code)
    && typeof item.detail === 'string' && item.detail.length > 0)
}

function evidenceBelongsToSet(evidenceId, candidateSet) {
  if (evidenceId === 'decision.snapshot.version') return true
  for (const candidate of candidateSet?.candidates ?? []) {
    const prefix = `decision.candidate.${candidate.candidate_id}.`
    if (!evidenceId.startsWith(prefix)) continue
    const suffix = evidenceId.slice(prefix.length)
    if (candidateEvidenceSuffixes.has(suffix)) return true
    const reservationEvidence = /^reservation\.([^.]+)\.(reachable_by_deadline|assigned_pack_eligible|shortfall_kwh)$/.exec(suffix)
    if (reservationEvidence && (candidate.plan?.reservations ?? []).some(
      (reservation) => reservation.reservation_id === reservationEvidence[1],
    )) return true
  }
  return false
}

export function isValidDecision(decision, decisionRunId, currentRunId, currentVersion, candidateSet) {
  if (!decision || decisionRunId !== currentRunId
      || decision.contract_version !== 'decision-agent.v2'
      || decision.source !== 'LOCAL_DETERMINISTIC_POLICY'
      || decision.snapshot_version !== currentVersion
      || !Number.isInteger(decision.snapshot_version) || decision.snapshot_version < 0
      || !['OK', 'DEGRADED', 'ABSTAIN'].includes(decision.status)
      || !['QUOTE', 'ABSTAIN'].includes(decision.decision)
      || decision.preview_only !== true
      || !Array.isArray(decision.reason_codes) || !decision.reason_codes.length
      || decision.reason_codes.some((code) => !reasonCodes.includes(code))
      || !Array.isArray(decision.candidate_ids)
      || new Set(decision.candidate_ids).size !== decision.candidate_ids.length
      || !Array.isArray(decision.evidence)
      || new Set(decision.evidence.map((item) => item?.evidence_id)).size !== decision.evidence.length
      || decision.evidence.some((item) => !item || typeof item.evidence_id !== 'string'
        || !['boolean', 'number', 'string'].includes(typeof item.value)
        || (typeof item.value === 'number' && !Number.isFinite(item.value)))) return false

  if (decision.evidence.some((item) => !evidenceBelongsToSet(item.evidence_id, candidateSet))) return false
  const evidenceById = new Map(decision.evidence.map((item) => [item.evidence_id, item.value]))
  if (evidenceById.get('decision.snapshot.version') !== currentVersion) return false

  if (decision.status !== 'ABSTAIN') {
    if (!isValidCandidateSet(candidateSet, currentVersion)) return false
    const selected = candidateSet.candidates.find((item) => item.candidate_id === decision.candidate_id)
    const margin = selected?.plan?.action_economics?.net_margin_brl
    const expectedStatus = typeof margin === 'number' && Number.isFinite(margin) && margin < -1e-9
      ? 'DEGRADED' : 'OK'
    return Boolean(selected)
      && decision.decision === 'QUOTE'
      && decision.status === expectedStatus
      && decision.fallback_code === 'NONE'
      && typeof decision.input_hash === 'string' && sha256.test(decision.input_hash)
      && typeof decision.candidate_set_hash === 'string' && sha256.test(decision.candidate_set_hash)
      && typeof decision.candidate_hash === 'string' && sha256.test(decision.candidate_hash)
      && typeof decision.decision_id === 'string' && uuid.test(decision.decision_id)
      && decision.candidate_set_id === candidateSet.candidate_set_id
      && sameIds(decision.candidate_ids, candidateSet.candidate_ids)
      && decision.candidate_count === candidateSet.candidate_ids.length
      && decision.input_hash === candidateSet.input_hash
      && decision.candidate_set_hash === candidateSet.candidate_set_hash
      && decision.candidate_hash === selected.candidate_hash
      && actions.includes(decision.recommended_action)
      && decision.recommended_action === actionFromCandidate(selected)
      && evidenceById.get(`decision.candidate.${decision.candidate_id}.physical`) === true
      && evidenceById.get(`decision.candidate.${decision.candidate_id}.action`) === decision.recommended_action
      && evidenceById.get(`decision.candidate.${decision.candidate_id}.plan_hash`) === decision.candidate_hash
      && evidenceById.get(`decision.candidate.${decision.candidate_id}.margin_brl`) === margin
  }

  const unboundAbstention = decision.candidate_set_id === null
    && decision.candidate_ids.length === 0 && decision.candidate_count === 0
    && decision.candidate_set_hash === null && decision.candidate_hash === null
  const boundAbstention = isValidCandidateSet(candidateSet, currentVersion)
    && decision.candidate_set_id === candidateSet.candidate_set_id
    && sameIds(decision.candidate_ids, candidateSet.candidate_ids)
    && decision.candidate_count === candidateSet.candidate_ids.length
    && decision.candidate_set_hash === candidateSet.candidate_set_hash
    && decision.input_hash === candidateSet.input_hash
  return decision.decision === 'ABSTAIN'
    && decision.decision_id === null
    && decision.candidate_id === null
    && decision.recommended_action === null
    && decision.fallback_code !== 'NONE'
    && Object.hasOwn(fallbackMessages, decision.fallback_code)
    && (unboundAbstention || boundAbstention)
}

function displayEvidenceValue(value) {
  if (typeof value === 'boolean') return value ? 'true' : 'false'
  if (typeof value === 'number') return Number.isInteger(value) ? String(value) : value.toFixed(6)
  return value
}

export function DecisionAgentPanel({ decision, decisionRunId, currentRunId, currentVersion, candidateSet, staleNotice = false }) {
  const belongsToCurrentSnapshot = decisionRunId === currentRunId
    && decision?.snapshot_version === currentVersion
  const stale = Boolean(staleNotice || (decision && !belongsToCurrentSnapshot)
    || decision?.fallback_code === 'STALE_PLAN')
  const valid = !stale && isValidDecision(decision, decisionRunId, currentRunId, currentVersion, candidateSet)
  const status = stale ? 'STALE' : valid ? decision.status : decision ? 'ABSTAIN' : 'NOT REQUESTED'
  const selected = decision?.candidate_id
    ? candidateSet?.candidates.find((item) => item.candidate_id === decision.candidate_id)
    : null

  return h('section', {
    className: `panel decision-agent-panel ${status === 'ABSTAIN' || status === 'STALE' || status === 'DEGRADED' ? 'decision-agent-attention' : ''}`,
    'aria-labelledby': 'decision-agent-title',
  },
  h('div', { className: 'decision-agent-heading' },
    h('div', null,
      h('p', { className: 'panel-eyebrow' }, 'DECISION AGENT · LOCAL POLICY'),
      h('h2', { id: 'decision-agent-title' }, 'Deterministic decision quote'),
      h('p', { className: 'decision-agent-copy' }, 'Read-only ranking of candidates emitted in one persisted set. No model call or free-form action is available.'),
    ),
    h('span', { className: `decision-agent-status decision-status-${status.toLowerCase()}`, role: 'status', 'aria-live': 'polite' }, status),
  ),
  stale
    ? h('p', { className: 'decision-agent-fallback' }, 'The run or snapshot changed. Previous candidate and evidence details were cleared; request a current plan.')
    : !decision
      ? h('p', { className: 'decision-agent-empty' }, 'No decision quote has been requested for this snapshot. Plan MPC preview to ask the local policy to rank the emitted candidate set.')
      : !valid
        ? h('div', null,
          h('p', { className: 'decision-agent-fallback' }, 'No validated decision is available for this snapshot. No candidate was approved.'),
          h('p', { className: 'decision-reason-codes' }, 'Client fallback · INVALID_RESPONSE'),
        )
        : decision.status === 'ABSTAIN'
          ? h('div', null,
            h('p', { className: 'decision-agent-fallback' }, fallbackMessages[decision.fallback_code]),
            h('p', { className: 'decision-reason-codes' }, `Reason code · ${decision.reason_codes.join(' · ')}`),
            decision.evidence.length > 0 && h('details', { className: 'decision-evidence-details' },
              h('summary', null, `Allowlisted fallback evidence (${decision.evidence.length})`),
              h('ul', null, decision.evidence.map((item) => h('li', { key: item.evidence_id },
                h('code', null, item.evidence_id), h('strong', null, displayEvidenceValue(item.value)),
              ))),
            ),
          )
          : h('div', null,
            h('div', { className: 'decision-quote-summary' },
              h('span', null, 'QUOTE · first validated action'),
              h('strong', null, decision.recommended_action),
              h('small', null, `Candidate ${decision.candidate_id} · snapshot ${decision.snapshot_version}`),
            ),
            h('p', { className: 'decision-agent-copy' }, 'QUOTE is preview only. The separate one-step control submits this selected candidate ID and the API rechecks its set, service, physics, and accounting before commit.'),
            selected && h('p', { className: 'decision-reason-codes' }, `Selected criterion · ${selected.criterion_label}`),
            h('p', { className: 'decision-reason-codes' }, `Single-use decision ID · ${decision.decision_id}`),
            h('p', { className: 'decision-reason-codes' }, `Reason codes · ${decision.reason_codes.join(' · ')}`),
            h('details', { className: 'decision-evidence-details' },
              h('summary', null, `Allowlisted decision evidence (${decision.evidence.length})`),
              h('ul', null, decision.evidence.map((item) => h('li', { key: item.evidence_id },
                h('code', null, item.evidence_id), h('strong', null, displayEvidenceValue(item.value)),
              ))),
            ),
            h('p', { className: 'decision-agent-hash' },
              h('span', null, 'Candidate set SHA-256'), h('code', null, decision.candidate_set_hash),
            ),
          ),
  )
}
