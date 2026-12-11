import type { EvaluationRound, EvaluationRoleAssessment, EvaluationRoleState } from './types'

const roleLabels: Record<EvaluationRoleState['role'], string> = {
  market: 'Market',
  service: 'Swap service',
  health_capacity: 'Health and capacity',
  decision: 'Decisor',
}

function assessmentDescription(assessment: EvaluationRoleAssessment) {
  if (assessment.contract_version === 'market-assessment.v2') return assessment.summary
  if (assessment.contract_version === 'service-assessment.v2') {
    return assessment.risk_codes.length ? assessment.risk_codes.join(' · ') : 'No service risk codes identified.'
  }
  if (assessment.contract_version === 'evaluation-decision.v1') {
    return assessment.decision === 'QUOTE' && assessment.recommended_action
      ? `Preview only: ${assessment.recommended_action} from ${assessment.candidate_count} validated planner candidates.`
      : `Safely abstained: ${assessment.reason_codes.join(' · ')}.`
  }
  if (assessment.contract_version === 'health-capacity-specialist.v1') {
    return assessment.risk_codes.length
      ? assessment.risk_codes.join(' · ')
      : 'No modeled capacity risks identified.'
  }
  return assessment.risk_codes.length
    ? assessment.risk_codes.join(' · ')
    : `${assessment.observations.length} pack observations; no capacity risks identified.`
}

function assessmentSource(assessment: EvaluationRoleAssessment) {
  if (
    assessment.contract_version === 'market-assessment.v2'
    || assessment.contract_version === 'service-assessment.v2'
    || assessment.contract_version === 'health-capacity-specialist.v1'
  ) {
    return assessment.availability === 'PROVIDER_FALLBACK' ? 'PROVIDER FALLBACK' : assessment.availability
  }
  return 'DETERMINISTIC'
}

export function EvaluationRoundPanel({
  round,
  currentRunId,
  currentVersion,
  onRequest,
  busy,
  disabled,
}: {
  round: EvaluationRound | null
  currentRunId: string
  currentVersion: number
  onRequest: () => void
  busy: boolean
  disabled: boolean
}) {
  const currentRound = round?.run_id === currentRunId && round.snapshot_version === currentVersion ? round : null
  return <section
    className="panel evaluation-round-panel"
    aria-labelledby="evaluation-round-title"
    aria-busy={busy}
  >
    <div className="evaluation-round-heading">
      <div>
        <p className="panel-eyebrow">PERSISTED EVALUATION CHECKPOINTS</p>
        <h2 id="evaluation-round-title">Coordinated evaluation round</h2>
      </div>
      <button className="button button-secondary" type="button" onClick={onRequest} disabled={busy || disabled}>
        {busy
          ? 'Evaluating roles…'
          : currentRound?.status === 'retry'
            ? 'Resume pending roles'
            : currentRound?.status === 'running'
              ? 'Check round progress'
              : currentRound?.status === 'complete'
                ? 'Reuse saved round'
                : 'Start evaluation round'}
      </button>
    </div>
    <p className="evaluation-round-copy">
      Market, service, health, and Decisor checks share this snapshot and cite only current-run evidence. The Decisor ranks validated planner candidates deterministically and saves a preview only; it cannot dispatch or change the ledger.
    </p>
    <div className="evaluation-round-state" role="status" aria-live="polite">
      {busy && <p>Saving each role checkpoint as it finishes. The run snapshot, ledger, and trace stay unchanged.</p>}
      {currentRound && <p>
        Round {currentRound.status} · snapshot v{currentRound.snapshot_version} · input <code>{currentRound.input_hash.slice(0, 12)}…</code>
        {currentRound.pending_roles.length > 0 && ` · pending: ${currentRound.pending_roles.map((role) => roleLabels[role]).join(', ')}`}
      </p>}
      {!busy && !currentRound && <p>No evaluation round is saved for the current snapshot.</p>}
    </div>
    {currentRound?.safety_fallback && <section className="notice notice-conflict" role="alert">
      <div>
        <strong>Model unavailable · HOLD at 0 kW export</strong>
        <p>{currentRound.safety_fallback.message} No quote or step is authorized.</p>
        <small>Validated fallback · {currentRound.safety_fallback.reason_code}</small>
      </div>
    </section>}
    {currentRound && <ul className="evaluation-role-list">
      {currentRound.roles.map((role) => <li className="evaluation-role-card" key={role.role}>
        <div className="evaluation-role-heading">
          <strong>{roleLabels[role.role]}</strong>
          <span className={`evaluation-role-status evaluation-role-${role.status}`}>{role.status}</span>
        </div>
        {role.brief ? <>
          <p className="evaluation-role-source">
            {assessmentSource(role.brief.assessment)} · {role.brief.assessment.contract_version} · {role.brief.assessment.status}
          </p>
          <p>{assessmentDescription(role.brief.assessment)}</p>
          {role.brief.routing && <small className="evaluation-routing-receipt">
            {role.brief.routing.provider && role.brief.routing.model
              ? `${role.brief.routing.provider} · ${role.brief.routing.model}`
              : 'No provider used'}
            {' · '}{role.brief.routing.latency_ms} ms
            {' · '}{role.brief.routing.usage.input_tokens ?? '—'} / {role.brief.routing.usage.output_tokens ?? '—'} tokens ({role.brief.routing.usage.basis})
            {' · '}{role.brief.routing.budget.attempts_used}/{role.brief.routing.budget.max_http_attempts} attempts
          </small>}
          {role.brief.assessment.contract_version === 'health-capacity-specialist.v1'
            && role.brief.assessment.availability === 'DETERMINISTIC'
            && role.brief.assessment.fallback_reason
            && <small className="evaluation-routing-receipt">Deterministic fallback · {role.brief.assessment.fallback_reason}</small>}
          <small>{role.brief.assessment.evidence_ids.length} allowlisted evidence references</small>
        </> : role.failure_code
          ? <p className="evaluation-role-failure">Will retry this role · {role.failure_code}</p>
          : <p>Waiting for a saved checkpoint.</p>}
      </li>)}
    </ul>}
  </section>
}
