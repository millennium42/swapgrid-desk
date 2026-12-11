export interface TariffProfile {
  version: string
  start_at: string
  buy_prices_brl_per_kwh: number[]
  sell_prices_brl_per_kwh: number[]
  interval_minutes: number
  replay_intervals: number
}

export interface Scenario {
  id: string
  version: string
  summary: string
  pack_count: number
  max_events_per_run: number
  replay_intervals: number
  interval_minutes: number
  mpc_horizon_intervals: number
  mpc_tariff_profile: TariffProfile
}

export interface Pack {
  id: string
  family: string
  energy_kwh: number
  min_residual_kwh: number
  max_export_kw: number
  eta_discharge: number
  available: boolean
  max_charge_kw: number
  eta_charge: number
  max_energy_kwh: number | null
  quarantined: boolean
}

export interface Reservation {
  id: string
  family: string
  due_at: string
  min_energy_kwh: number
  pack_id: string | null
}

export interface LedgerEntry {
  version: number
  cursor?: number
  virtual_time?: string
  buy_price_brl_per_kwh?: number
  sell_price_brl_per_kwh?: number
  tariff_profile_version?: string
  mode: 'charge' | 'export' | 'hold'
  allocations: { pack_id: string; power_kw: number; export_kwh: number; energy_removed_kwh: number; energy_after_kwh: number }[]
  charge_allocations: { pack_id: string; power_kw: number; import_kwh: number; energy_added_kwh: number; energy_after_kwh: number }[]
  import_kw: number
  import_kwh: number
  export_kw: number
  export_kwh: number
  margin_brl: number
  service_feasible: boolean
}

export interface SwapLedgerEntry {
  version: number
  reservation_id: string
  family: string
  delivered_pack_id: string
  delivered_energy_kwh: number
  returned_pack_id: string
  returned_energy_kwh: number
  cursor: number
  virtual_time: string
}

export type ExecutionStrategy = 'deterministic-baseline' | 'deterministic-mpc'

export interface MpcEconomics {
  purchase_cost_brl: number
  sale_revenue_brl: number
  export_fees_brl: number
  synthetic_wear_brl: number
  net_margin_brl: number
}

export interface MpcCandidate {
  candidate_id: string
  candidate_hash: string
  contract_version: 'mpc-candidate.v2'
  criterion_id: 'SERVICE_CONSERVATIVE' | 'ADJUSTED_MARGIN'
  criterion_label: string
  rationale: string
  service: {
    reservation_feasible_count: number
    reservation_eligible_count: number
    reservation_count: number
    reservation_shortfall_kwh: number
    first_action_feasible: boolean
  }
  plan: {
    input_version: number
    input_hash: string
    action: {
      packs: { pack_id: string; charge_kw: number; discharge_kw: number }[]
      import_kw: number
      export_kw: number
    }
    action_economics: MpcEconomics
    horizon_economics: MpcEconomics
    reservations: {
      reservation_id: string
      pack_id: string
      due_step: number
      required_energy_kwh: number
      energy_at_deadline_kwh: number
      shortfall_kwh: number
      feasible: boolean
    }[]
    hold_reserves_feasible: boolean
    solver: string
    scipy_version: string
    highs_version: string
    solver_status: 'OPTIMAL'
    solver_solve_elapsed_ms: number[]
    solver_time_limit_ms: number
    solver_message: string
  }
}

export interface MpcCandidateSet {
  contract_version: 'mpc-candidate-set.v2'
  candidate_set_id: string
  candidate_ids: string[]
  candidate_count: number
  snapshot_version: number
  cursor: number
  virtual_time: string
  input_hash: string
  candidate_hashes: Record<string, string>
  candidate_set_hash: string
  profile_version: string
  strategy: 'deterministic-mpc'
  omissions: {
    criterion_id: string
    reason_code: 'DUPLICATE_FIRST_ACTION' | 'OBJECTIVE_UNAVAILABLE' | 'NO_STRESS_INPUTS'
    detail: string
  }[]
  candidates: MpcCandidate[]
}

export type DecisionRecommendedAction = 'BUY' | 'HOLD' | 'SELL'
export type DecisionReasonCode =
  | 'PHYSICAL_VALIDATED'
  | 'SERVICE_PRIORITY'
  | 'ADJUSTED_MARGIN'
  | 'LOWER_CYCLING_TIEBREAK'
  | 'FEWER_MODE_CHANGES_TIEBREAK'
  | 'SINGLE_CANDIDATE'
  | 'QUOTE_ONLY'
  | 'PLAN_ABSENT'
  | 'STALE_SNAPSHOT'
  | 'CANDIDATE_SET_INVALID'
  | 'CANDIDATE_NOT_EMITTED'
  | 'CANDIDATE_INVALID'
  | 'ALL_CANDIDATES_INFEASIBLE'
  | 'MODEL_UNAVAILABLE'

export type DecisionFallbackCode =
  | 'NONE'
  | 'PLAN_REQUIRED'
  | 'STALE_PLAN'
  | 'INVALID_CANDIDATE_SET'
  | 'CANDIDATE_NOT_EMITTED'
  | 'INVALID_PLAN'
  | 'ALL_CANDIDATES_INFEASIBLE'

export interface DecisionEvidence {
  evidence_id: string
  value: boolean | number | string
}

export interface DecisionAgentResponse {
  contract_version: 'decision-agent.v2'
  source: 'LOCAL_DETERMINISTIC_POLICY'
  snapshot_version: number
  input_hash: string | null
  candidate_set_id: string | null
  candidate_ids: string[]
  candidate_set_hash: string | null
  candidate_hash: string | null
  decision_id: string | null
  candidate_id: string | null
  candidate_count: number
  status: 'OK' | 'DEGRADED' | 'ABSTAIN'
  decision: 'QUOTE' | 'ABSTAIN'
  recommended_action: DecisionRecommendedAction | null
  preview_only: true
  reason_codes: DecisionReasonCode[]
  evidence: DecisionEvidence[]
  fallback_code: DecisionFallbackCode
}

export interface RunSnapshot {
  run_id: string
  scenario_id: string
  scenario_version: string
  created_at: string
  mode: 'baseline'
  strategy: ExecutionStrategy
  status: 'open' | 'running' | 'completed' | 'committed'
  snapshot_version: number
  cursor: number | null
  replay_intervals: number
  virtual_time: string | null
  tariff_profile_version?: string
  tariff_overrides?: Record<string, {
    buy_price_brl_per_kwh: number
    sell_price_brl_per_kwh: number
  }>
  step_hours: number
  site_export_kw: number
  effective_site_export_kw: number
  telemetry_expired: boolean
  fallback_reason: string | null
  packs: Pack[]
  reservations: Reservation[]
  ledger: LedgerEntry[]
  swap_ledger: SwapLedgerEntry[]
  metrics: { import_kwh: number; export_kwh: number; margin_brl: number }
}

export type AssessmentFallbackReason =
  | 'provider_disabled'
  | 'secret_missing'
  | 'eligibility_unconfirmed'
  | 'provider_unavailable'
  | 'invalid_response'
  | 'deadline_exceeded'
  | 'budget_exhausted'
  | 'live_quota_exhausted'
  | 'daily_quota_exhausted'
  | 'provider_daily_quota_exhausted'
  | 'live_concurrency_limited'

export type MarketAssessmentUnavailableReason = AssessmentFallbackReason | 'snapshot_changed' | 'no_market_data'
export type ServiceAssessmentUnavailableReason = AssessmentFallbackReason | 'snapshot_changed'

export interface MarketAssessment {
  contract_version: 'market-assessment.v2'
  snapshot_version: number
  input_hash: string
  status: 'OK' | 'DEGRADED' | 'ABSTAIN'
  summary: string
  risk_codes: ('GROSS_SPREAD_POSITIVE' | 'GROSS_SPREAD_NEGATIVE' | 'NO_FUTURE_PRICE_SIGNAL' | 'INSUFFICIENT_EVIDENCE')[]
  evidence_ids: string[]
  availability: 'LIVE' | 'PROVIDER_FALLBACK' | 'DETERMINISTIC' | 'UNAVAILABLE'
  provider: 'groq' | 'cloudflare' | 'gemini' | null
  model: 'openai/gpt-oss-20b' | '@cf/openai/gpt-oss-20b' | 'gemini-3.5-flash-lite' | null
  unavailable_reason: MarketAssessmentUnavailableReason | null
  fallback_reason: AssessmentFallbackReason | null
}

export interface ServiceAssessment {
  contract_version: 'service-assessment.v2'
  snapshot_version: number
  input_hash: string
  status: 'OK' | 'DEGRADED' | 'ABSTAIN'
  risk_codes: ('DEADLINE_PASSED' | 'DEADLINE_AT_RISK' | 'FAMILY_COMPATIBILITY_GAP' | 'DISPATCHABLE_STOCK_SHORTFALL')[]
  evidence_ids: string[]
  availability: 'LIVE' | 'PROVIDER_FALLBACK' | 'DETERMINISTIC' | 'UNAVAILABLE'
  provider: 'groq' | 'cloudflare' | 'gemini' | null
  model: 'openai/gpt-oss-20b' | '@cf/openai/gpt-oss-20b' | 'gemini-3.5-flash-lite' | null
  unavailable_reason: ServiceAssessmentUnavailableReason | null
  fallback_reason: AssessmentFallbackReason | null
}

export interface HealthCapacityPackObservation {
  pack_id: string
  availability_status: 'AVAILABLE' | 'UNAVAILABLE' | 'QUARANTINED'
  energy_kwh: number
  maximum_stored_energy_kwh: number | null
  minimum_reserve_kwh: number
  energy_above_reserve_kwh: number
  export_headroom_kwh: number
  configured_charge_limit_kw: number
  configured_export_limit_kw: number
  throughput_proxy_kwh: number
  evidence_ids: string[]
}

export interface HealthCapacityRecommendation {
  pack_id: string
  code: 'KEEP_UNAVAILABLE' | 'KEEP_QUARANTINED' | 'REDUCE_EXPORT_TO_ZERO'
  evidence_ids: string[]
}

export interface HealthCapacityAssessment {
  contract_version: 'health-capacity-assessment.v1'
  snapshot_version: number
  input_hash: string
  status: 'OK' | 'DEGRADED' | 'ABSTAIN'
  risk_codes: ('PACK_UNAVAILABLE' | 'PACK_QUARANTINED' | 'NO_EXPORT_HEADROOM')[]
  evidence_ids: string[]
  observations: HealthCapacityPackObservation[]
  recommendations: HealthCapacityRecommendation[]
  wear_proxy_method: 'CUMULATIVE_CHARGE_ADDED_PLUS_ENERGY_REMOVED_KWH'
  source: 'LOCAL_SYNTHETIC_RULES'
  abstain_reason: 'INVALID_SNAPSHOT' | 'INVALID_RESPONSE' | 'SNAPSHOT_CHANGED' | null
}

export interface HealthCapacitySpecialistAssessment {
  contract_version: 'health-capacity-specialist.v1'
  snapshot_version: number
  input_hash: string
  status: 'OK' | 'DEGRADED' | 'ABSTAIN'
  risk_codes: HealthCapacityAssessment['risk_codes']
  evidence_ids: string[]
  availability: 'LIVE' | 'PROVIDER_FALLBACK' | 'DETERMINISTIC'
  provider: 'groq' | 'cloudflare' | 'gemini' | null
  model: 'openai/gpt-oss-20b' | '@cf/openai/gpt-oss-20b' | 'gemini-3.5-flash-lite' | null
  fallback_reason: AssessmentFallbackReason | null
}

export interface EvaluationDecisionAssessment {
  contract_version: 'evaluation-decision.v1'
  source: 'LOCAL_DETERMINISTIC_POLICY'
  snapshot_version: number
  input_hash: string
  candidate_set_hash: string | null
  candidate_ids: string[]
  selected_candidate_id: string | null
  candidate_count: number
  status: 'OK' | 'DEGRADED' | 'ABSTAIN'
  decision: 'QUOTE' | 'ABSTAIN'
  recommended_action: DecisionRecommendedAction | null
  preview_only: true
  reason_codes: DecisionReasonCode[]
  evidence_ids: string[]
}

export type EvaluationRole = 'market' | 'service' | 'health_capacity' | 'decision'
export type EvaluationRoleStatus = 'pending' | 'running' | 'retry' | 'completed' | 'stale'
export type EvaluationRoleAssessment = MarketAssessment | ServiceAssessment | HealthCapacityAssessment | HealthCapacitySpecialistAssessment | EvaluationDecisionAssessment

export interface EvaluationRoutingReceipt {
  task_id: string
  input_version: number
  input_hash: string
  allowed_tools: string[]
  provider: 'groq' | 'cloudflare' | 'gemini' | null
  model: string | null
  usage: { input_tokens: number | null; output_tokens: number | null; basis: string }
  latency_ms: number
  status: string
  availability: 'LIVE' | 'PROVIDER_FALLBACK' | 'DETERMINISTIC'
  fallback_reason: string | null
  budget: {
    max_http_attempts: number
    attempts_used: number
    max_initial_calls: number
    max_continuations_per_role: number
    deadline_at: string
  }
}

export interface EvaluationBrief {
  role: EvaluationRole
  round_input_hash: string
  assessment: EvaluationRoleAssessment
  routing: EvaluationRoutingReceipt | null
}

export interface EvaluationRoleState {
  role: EvaluationRole
  status: EvaluationRoleStatus
  failure_code: string | null
  brief: EvaluationBrief | null
}

export interface EvaluationRound {
  contract_version: 'evaluation-round.v1'
  round_id: string
  run_id: string
  snapshot_version: number
  input_hash: string
  status: 'running' | 'retry' | 'complete' | 'stale'
  roles: EvaluationRoleState[]
  pending_roles: EvaluationRole[]
  safety_fallback: {
    mode: 'HOLD'
    effective_export_kw: 0
    reason_code: 'MODEL_UNAVAILABLE'
    message: string
  } | null
  created_at: string
  updated_at: string
}

export interface TraceEvent {
  seq: number
  type: string
  snapshot_version: number
  at: string
  details: Record<string, unknown>
}

export interface Report extends RunSnapshot {
  units: { energy: string; power: string; margin: string }
  trace_id: string
  trace: TraceEvent[]
}

export interface PolicyBenchmarkMetrics {
  imported_kwh: number
  exported_kwh: number
  net_energy_margin_brl: number
  margin_components_brl: {
    sale_revenue_brl: number
    purchase_cost_brl: number
    export_fees_brl: number
    synthetic_wear_brl: number
  }
  energy_balance_error_kwh: number
  swaps_on_time: number
  swaps_total: number
  terminal_stock_kwh_by_family: Record<string, number>
  terminal_dispatchable_kwh_by_family: Record<string, number>
  terminal_target_kwh_by_family: Record<string, number>
  terminal_target_shortfall_kwh_by_family: Record<string, number>
  fixed_stock_floor_kwh_by_family: Record<string, number>
  stock_floor_violations: number
  violations: number
  vetoes: number
  fallback_steps: number
  planner_failures: number
  validated_intervals: number
}

export interface PolicyBenchmarkPolicy {
  id: 'A' | 'B' | 'C'
  description: string
  input_sha256: string
  ledger_sha256: string
  initial_stock_kwh_by_family: Record<string, number>
  first_action: {
    mode: 'charge' | 'export' | 'hold'
    import_kw: number
    import_kwh: number
    export_kw: number
    export_kwh: number
    service_feasible: boolean
  }
  metrics: PolicyBenchmarkMetrics
}

export interface PolicyBenchmarkEpisode {
  episode_id: string
  description: string
  seed: number
  source_cursor: number
  intervals: number
  interval_minutes: number
  forecast_intervals: number
  profile_version: string
  input_sha256: string
  events: { cursor: number; source_cursor: number; virtual_time: string; type: string }[]
  policies: PolicyBenchmarkPolicy[]
}

export interface PolicyBenchmark {
  synthetic: true
  benchmark_version: string
  units: { energy: string; margin: string; tariff: string }
  comparison_note: string
  tie_break: string
  policies: { id: 'A' | 'B' | 'C'; description: string }[]
  episodes: PolicyBenchmarkEpisode[]
}
