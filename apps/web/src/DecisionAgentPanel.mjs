import { createElement as h } from 'react'

const actions = ['BUY', 'HOLD', 'SELL']
const candidateEvidenceSuffixes = new Set([
  'action', 'physical', 'service', 'first_action_service', 'margin_brl',
  'cycling_dc_kwh', 'mode_changes',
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
  INVALID_PLAN: 'The stored candidate failed validation. No candidate was selected.',
  ALL_CANDIDATES_INFEASIBLE: 'Every candidate fails the service feasibility gate. No export is approved; replan after the state changes.',
}

function actionFromCandidate(candidate) {
  const action = candidate?.plan?.action
  if (!action) return null
  if (action.import_kw > 1e-9) return 'BUY'
  if (action.export_kw > 1e-9) return 'SELL'
  return 'HOLD'
}

function evidenceBelongsToSet(evidenceId, candidate) {
  if (evidenceId === 'decision.snapshot.version') return true
  const candidateIds = candidate?.candidate_ids ?? []
  for (const id of candidateIds) {
    const prefix = `decision.candidate.${id}.`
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

export function isValidDecision(decision, decisionRunId, currentRunId, currentVersion, candidate) {
  if (!decision || decisionRunId !== currentRunId
      || decision.contract_version !== 'decision-agent.v1'
      || decision.source !== 'LOCAL_DETERMINISTIC_POLICY'
      || decision.snapshot_version !== currentVersion
      || !Number.isInteger(decision.snapshot_version) || decision.snapshot_version < 0
      || !['OK', 'DEGRADED', 'ABSTAIN'].includes(decision.status)
      || !['QUOTE', 'ABSTAIN'].includes(decision.decision)
      || decision.preview_only !== true
      || !Array.isArray(decision.reason_codes) || !decision.reason_codes.length
      || decision.reason_codes.some((code) => !reasonCodes.includes(code))
      || !Array.isArray(decision.evidence)
      || new Set(decision.evidence.map((item) => item?.evidence_id)).size !== decision.evidence.length
      || decision.evidence.some((item) => !item || typeof item.evidence_id !== 'string'
        || !['boolean', 'number', 'string'].includes(typeof item.value)
        || (typeof item.value === 'number' && !Number.isFinite(item.value)))) return false

  const candidateIds = candidate?.candidate_ids ?? []
  if (candidateIds.some((id) => typeof id !== 'string')
      || decision.evidence.some((item) => !evidenceBelongsToSet(item.evidence_id, candidate))) return false

  const evidenceById = new Map(decision.evidence.map((item) => [item.evidence_id, item.value]))
  if (evidenceById.get('decision.snapshot.version') !== currentVersion) return false

  if (decision.status !== 'ABSTAIN') {
    if (!candidate || candidate.snapshot_version !== currentVersion) return false
    const margin = candidate?.plan?.action_economics?.net_margin_brl
    const expectedStatus = typeof margin === 'number' && Number.isFinite(margin) && margin < -1e-9
      ? 'DEGRADED' : 'OK'
    return decision.decision === 'QUOTE'
      && decision.status === expectedStatus
      && decision.fallback_code === 'NONE'
      && typeof decision.input_hash === 'string' && /^[0-9a-f]{64}$/.test(decision.input_hash)
      && typeof decision.candidate_set_hash === 'string' && /^[0-9a-f]{64}$/.test(decision.candidate_set_hash)
      && decision.candidate_id === candidate?.candidate_id
      && candidateIds.includes(decision.candidate_id)
      && decision.candidate_count === candidateIds.length
      && decision.input_hash === candidate.input_hash
      && decision.candidate_set_hash === candidate.candidate_set_hash
      && actions.includes(decision.recommended_action)
      && decision.recommended_action === actionFromCandidate(candidate)
      && evidenceById.get(`decision.candidate.${decision.candidate_id}.physical`) === true
      && evidenceById.get(`decision.candidate.${decision.candidate_id}.action`) === decision.recommended_action
      && evidenceById.get(`decision.candidate.${decision.candidate_id}.margin_brl`) === margin
  }

  return decision.decision === 'ABSTAIN'
    && decision.candidate_id === null
    && decision.recommended_action === null
    && decision.fallback_code !== 'NONE'
    && Object.hasOwn(fallbackMessages, decision.fallback_code)
}

function displayEvidenceValue(value) {
  if (typeof value === 'boolean') return value ? 'true' : 'false'
  if (typeof value === 'number') return Number.isInteger(value) ? String(value) : value.toFixed(6)
  return value
}

export function DecisionAgentPanel({ decision, decisionRunId, currentRunId, currentVersion, candidate, staleNotice = false }) {
  const belongsToCurrentSnapshot = decisionRunId === currentRunId
    && decision?.snapshot_version === currentVersion
  const stale = Boolean(staleNotice || (decision && !belongsToCurrentSnapshot)
    || decision?.fallback_code === 'STALE_PLAN')
  const valid = !stale && isValidDecision(decision, decisionRunId, currentRunId, currentVersion, candidate)
  const status = stale ? 'STALE' : valid ? decision.status : decision ? 'ABSTAIN' : 'NOT REQUESTED'

  return h('section', {
    className: `panel decision-agent-panel ${status === 'ABSTAIN' || status === 'STALE' || status === 'DEGRADED' ? 'decision-agent-attention' : ''}`,
    'aria-labelledby': 'decision-agent-title',
  },
  h('div', { className: 'decision-agent-heading' },
    h('div', null,
      h('p', { className: 'panel-eyebrow' }, 'DECISION AGENT · LOCAL POLICY'),
      h('h2', { id: 'decision-agent-title' }, 'Deterministic decision quote'),
      h('p', { className: 'decision-agent-copy' }, 'Read-only ranking of planner-issued candidate IDs. No model call, commit, or free-form action is available.'),
    ),
    h('span', { className: `decision-agent-status decision-status-${status.toLowerCase()}`, role: 'status', 'aria-live': 'polite' }, status),
  ),
  stale
    ? h('p', { className: 'decision-agent-fallback' }, 'The run or snapshot changed. Previous candidate and evidence details were cleared; request a current plan.')
    : !decision
      ? h('p', { className: 'decision-agent-empty' }, 'No decision quote has been requested for this snapshot. Plan MPC preview to ask the local policy to rank the emitted candidate.')
      : !valid
        ? h('div', null,
          h('p', { className: 'decision-agent-fallback' }, 'No validated decision is available for this snapshot. The candidate was not approved.'),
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
            h('p', { className: 'decision-agent-copy' }, 'This quote is preview only. The existing one-step control can submit this candidate, and the API validates its ID and first action again before committing.'),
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
