import { createElement as h } from 'react'
import { isValidCandidateSet, isValidDecision } from './DecisionAgentPanel.mjs'

const brl = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'BRL' })
const amount = (value) => Number.isFinite(value) ? value.toFixed(2) : '—'

export function CandidateComparisonPanel({ candidateSet, decision, decisionRunId, currentRunId, currentVersion, stale = false }) {
  if (stale || !isValidCandidateSet(candidateSet, currentVersion)
      || candidateSet.candidates.length < 2) return null

  const selectedId = isValidDecision(
    decision, decisionRunId, currentRunId, currentVersion, candidateSet,
  ) && (decision.status === 'OK' || decision.status === 'DEGRADED')
    ? decision.candidate_id : null
  return h('section', {
    className: 'candidate-comparison',
    'aria-labelledby': 'candidate-comparison-title',
  },
  h('div', { className: 'candidate-comparison-heading' },
    h('div', null,
      h('p', { className: 'panel-eyebrow' }, `SAME SNAPSHOT · VERSION ${candidateSet.snapshot_version}`),
      h('h3', { id: 'candidate-comparison-title' }, 'MPC candidate comparison'),
    ),
    h('span', { className: 'count-chip' }, `${candidateSet.candidate_count} distinct first actions`),
  ),
  h('p', { className: 'candidate-comparison-note' }, 'Each candidate was independently revalidated from the same snapshot. Reservation limits are service guardrails; margin is synthetic first-step energy margin.'),
  h('ul', { className: 'candidate-comparison-list', 'aria-label': 'Validated MPC alternatives' },
    candidateSet.candidates.map((candidate) => {
      const action = candidate.plan.action
      const actionLabel = action.import_kw > 1e-9 ? 'BUY' : action.export_kw > 1e-9 ? 'SELL' : 'HOLD'
      const flowKw = Math.max(action.import_kw, action.export_kw)
      const chosen = selectedId === candidate.candidate_id
      return h('li', { key: candidate.candidate_id },
        h('article', {
          className: `candidate-comparison-card${chosen ? ' candidate-comparison-selected' : ''}`,
          'aria-labelledby': `candidate-${candidate.candidate_id}-title`,
        },
        h('div', { className: 'candidate-comparison-card-heading' },
          h('div', null,
            h('p', { className: 'panel-eyebrow' }, candidate.criterion_id.replaceAll('_', ' ')),
            h('h4', { id: `candidate-${candidate.candidate_id}-title` }, candidate.criterion_label),
          ),
          chosen && h('span', { className: 'candidate-selected-tag', role: 'status' }, 'DECISOR QUOTE'),
        ),
        h('p', { className: 'candidate-rationale' }, candidate.rationale),
        h('dl', { className: 'candidate-comparison-metrics' },
          h('div', null,
            h('dt', null, 'Firm reservations feasible by deadline'),
            h('dd', null, `${candidate.service.reservation_feasible_count} / ${candidate.service.reservation_count}`),
          ),
          h('div', null,
            h('dt', null, 'Assigned packs currently eligible'),
            h('dd', null, `${candidate.service.reservation_eligible_count} / ${candidate.service.reservation_count}`),
          ),
          h('div', null,
            h('dt', null, 'Reservation shortfall'),
            h('dd', null, `${amount(candidate.service.reservation_shortfall_kwh)} kWh`),
          ),
          h('div', null,
            h('dt', null, 'First-action service check'),
            h('dd', { className: candidate.service.first_action_feasible ? 'candidate-service-pass' : 'candidate-service-risk' },
              candidate.service.first_action_feasible ? 'Within current simulator limits' : 'At risk',
            ),
          ),
          h('div', null,
            h('dt', null, 'First-step adjusted energy margin'),
            h('dd', null, brl.format(candidate.plan.action_economics.net_margin_brl)),
          ),
          h('div', null,
            h('dt', null, 'First action and site power'),
            h('dd', null, `${actionLabel} · ${amount(flowKw)} kW AC`),
          ),
        ),
        h('details', { className: 'candidate-reservation-evidence' },
          h('summary', null, `Reservation evidence (${candidate.plan.reservations.length})`),
          candidate.plan.reservations.length
            ? h('ul', null, candidate.plan.reservations.map((item) => h('li', { key: item.reservation_id },
              h('strong', null, item.reservation_id),
              h('span', null, `Deadline step ${item.due_step} · required ${amount(item.required_energy_kwh)} kWh · projected ${amount(item.energy_at_deadline_kwh)} kWh · shortfall ${amount(item.shortfall_kwh)} kWh · ${item.feasible ? 'feasible' : 'at risk'}`),
            )))
            : h('p', null, 'No active firm reservations in this snapshot.'),
        ),
        ),
      )
    }),
  ),
  candidateSet.omissions.length > 0 && h('details', { className: 'candidate-omissions' },
    h('summary', null, `Omitted criteria (${candidateSet.omissions.length})`),
    h('ul', null, candidateSet.omissions.map((item) => h('li', { key: item.criterion_id },
      h('strong', null, `${item.criterion_id.replaceAll('_', ' ')} · ${item.reason_code.replaceAll('_', ' ')}`),
      h('span', null, item.detail),
    ))),
  ),
  )
}
