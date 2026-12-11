import type { DecisionAgentResponse, EvaluationRound, MpcCandidateSet, PolicyBenchmark, Scenario, RunSnapshot, TraceEvent, Report, MarketAssessment, ServiceAssessment, HealthCapacityAssessment } from './types'

const apiBase = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')
const apiLocation = apiBase || (typeof window === 'undefined' ? 'the current origin' : window.location.origin)

type SolverFailureDetails = { status: string; elapsed_ms: number; time_limit_ms: number }
type ErrorBody = {
  code?: string
  message?: string
  retryable?: boolean
  correlation_id?: string
  details?: { solver?: SolverFailureDetails }
}

export type CommandState = {
  command_id: string
  run_id: string
  operation: 'step' | 'event'
  idempotency_key: string
  request_hash: string
  expected_version: number
  status: 'pending' | 'running' | 'retry' | 'applied' | 'rejected'
  attempt: number
  lease_until: string | null
  fencing_token: number
  receipt_status_code: number | null
  receipt: Record<string, unknown> | null
  last_error: ErrorBody | null
  created_at: string
  updated_at: string
}

export type CommandRequest = {
  runId: string
  endpoint: 'step' | 'events'
  idempotencyKey: string
  body: Record<string, unknown>
}

export class ApiFailure extends Error {
  readonly status: number
  readonly code: string
  readonly correlation_id?: string
  readonly retryable: boolean
  readonly solver?: SolverFailureDetails

  constructor(
    status: number,
    code: string,
    message: string,
    correlation_id?: string,
    retryable = false,
    solver?: SolverFailureDetails,
  ) {
    super(message)
    this.name = 'ApiFailure'
    this.status = status
    this.code = code
    this.correlation_id = correlation_id
    this.retryable = retryable
    this.solver = solver
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response
  try {
    response = await fetch(`${apiBase}${path}`, {
      ...init,
      credentials: 'include',
      headers: { Accept: 'application/json', ...(init?.headers ?? {}) },
    })
  } catch {
    throw new ApiFailure(0, 'api_unreachable', `The API at ${apiLocation} could not be reached.`)
  }

  let body: unknown
  try {
    body = await response.json()
  } catch {
    body = null
  }
  if (!response.ok) {
    const error = body && typeof body === 'object' ? body as ErrorBody : {}
    throw new ApiFailure(response.status, error.code ?? 'request_failed', error.message ?? `Request failed (${response.status}).`, error.correlation_id, error.retryable, error.details?.solver)
  }
  return body as T
}

async function requestText(path: string, accept: string, expectedMediaType: string): Promise<string> {
  let response: Response
  try {
    response = await fetch(`${apiBase}${path}`, {
      credentials: 'include',
      headers: { Accept: accept },
    })
  } catch {
    throw new ApiFailure(0, 'api_unreachable', `The API at ${apiLocation} could not be reached.`)
  }

  const body = await response.text()
  if (!response.ok) {
    let error: ErrorBody = {}
    try {
      error = JSON.parse(body) as ErrorBody
    } catch {
      // Keep the standard request-failure message when the API has no JSON error body.
    }
    throw new ApiFailure(response.status, error.code ?? 'request_failed', error.message ?? `Request failed (${response.status}).`, error.correlation_id, error.retryable, error.details?.solver)
  }

  const mediaType = response.headers.get('content-type')?.split(';', 1)[0].trim().toLowerCase()
  if (mediaType !== expectedMediaType) {
    throw new ApiFailure(502, 'invalid_response', `The local API did not return ${expectedMediaType}.`)
  }
  return body
}

function key() {
  return `web-${crypto.randomUUID()}`
}

export function createIdempotencyKey() {
  return key()
}

export function submitRunCommand(command: CommandRequest) {
  return request<CommandState>(`/v1/runs/${encodeURIComponent(command.runId)}/${command.endpoint}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(command.body),
  })
}

export function getRunCommand(runId: string, commandId: string) {
  return request<CommandState>(
    `/v1/runs/${encodeURIComponent(runId)}/commands/${encodeURIComponent(commandId)}`,
  )
}

export function getScenarios() {
  return request<{ items: Scenario[] }>('/v1/scenarios')
}

export function createRun(scenario: Scenario) {
  return request<{ run_id: string }>('/v1/runs', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ scenario_id: scenario.id, version: scenario.version }),
  })
}

export function getRun(runId: string) {
  return request<RunSnapshot>(`/v1/runs/${encodeURIComponent(runId)}`)
}

export function requestMarketAssessment(runId: string) {
  return request<MarketAssessment>(`/v1/runs/${encodeURIComponent(runId)}/market-assessment`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({}),
  })
}

export function requestServiceAssessment(runId: string) {
  return request<ServiceAssessment>(`/v1/runs/${encodeURIComponent(runId)}/service-assessment`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({}),
  })
}

export function requestHealthCapacityAssessment(runId: string) {
  return request<HealthCapacityAssessment>(`/v1/runs/${encodeURIComponent(runId)}/health-capacity-assessment`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({}),
  })
}

export function getEvaluationRound(runId: string) {
  return request<{ round: EvaluationRound | null }>(
    `/v1/runs/${encodeURIComponent(runId)}/evaluation-round`,
  )
}

export function requestEvaluationRound(runId: string) {
  return request<EvaluationRound>(`/v1/runs/${encodeURIComponent(runId)}/evaluation-round`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({}),
  })
}

export function getTrace(runId: string) {
  return request<{ items: TraceEvent[]; next_after: number }>(`/v1/runs/${encodeURIComponent(runId)}/trace`)
}

export function addExampleReservation(runId: string, expectedVersion: number, idempotencyKey = key()): CommandRequest {
  return { runId, endpoint: 'events', idempotencyKey, body: {
      type: 'reservation.created',
      expected_version: expectedVersion,
      idempotency_key: idempotencyKey,
      reservation_id: 'swap-b',
      family: 'X',
      due_at: '17:15',
      min_energy_kwh: 4.25,
    } }
}

export function reduceSiteExportLimit(
  runId: string,
  expectedVersion: number,
  siteExportKw: number,
  idempotencyKey = key(),
): CommandRequest {
  return { runId, endpoint: 'events', idempotencyKey, body: {
      type: 'site.export_limit_reduced',
      expected_version: expectedVersion,
      idempotency_key: idempotencyKey,
      site_export_kw: siteExportKw,
    } }
}

export function expireTelemetry(runId: string, expectedVersion: number, idempotencyKey = key()): CommandRequest {
  return { runId, endpoint: 'events', idempotencyKey, body: {
      type: 'telemetry.expired',
      expected_version: expectedVersion,
      idempotency_key: idempotencyKey,
    } }
}

export function setPackAvailability(runId: string, expectedVersion: number, available: boolean, idempotencyKey = key()): CommandRequest {
  return { runId, endpoint: 'events', idempotencyKey, body: {
      type: 'pack.availability_changed',
      expected_version: expectedVersion,
      idempotency_key: idempotencyKey,
      pack_id: 'C',
      available,
    } }
}

export function correctTariffForecast(
  runId: string,
  expectedVersion: number,
  startOffset: number,
  buyPriceBrlPerKwh: number,
  sellPriceBrlPerKwh: number,
  idempotencyKey = key(),
): CommandRequest {
  return { runId, endpoint: 'events', idempotencyKey, body: {
      type: 'forecast.corrected',
      expected_version: expectedVersion,
      idempotency_key: idempotencyKey,
      start_offset: startOffset,
      buy_prices_brl_per_kwh: [buyPriceBrlPerKwh],
      sell_prices_brl_per_kwh: [sellPriceBrlPerKwh],
    } }
}

export function withdrawReservation(
  runId: string,
  expectedVersion: number,
  reservationId: string,
  idempotencyKey = key(),
): CommandRequest {
  return { runId, endpoint: 'events', idempotencyKey, body: {
      type: 'reservation.withdrawn',
      expected_version: expectedVersion,
      idempotency_key: idempotencyKey,
      reservation_id: reservationId,
    } }
}

export function completeExampleSwap(runId: string, expectedVersion: number, reservationId: string, deliveredPackId: string, idempotencyKey = key()): CommandRequest {
  return { runId, endpoint: 'events', idempotencyKey, body: {
      type: 'swap.fulfilled',
      expected_version: expectedVersion,
      idempotency_key: idempotencyKey,
      reservation_id: reservationId,
      delivered_pack_id: deliveredPackId,
      returned_pack_id: `return-${reservationId}`,
      returned_energy_kwh: 1.5,
    } }
}

export function planMpc(runId: string) {
  return request<MpcCandidateSet>(`/v1/runs/${encodeURIComponent(runId)}/plan`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({}),
  })
}

export function requestDecision(runId: string, snapshotVersion: number, candidateSet?: MpcCandidateSet) {
  return request<DecisionAgentResponse>(`/v1/runs/${encodeURIComponent(runId)}/decision`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      snapshot_version: snapshotVersion,
      ...(candidateSet ? {
        candidate_set_id: candidateSet.candidate_set_id,
        candidate_ids: candidateSet.candidate_ids,
        candidate_hashes: candidateSet.candidate_hashes,
        input_hash: candidateSet.input_hash,
        candidate_set_hash: candidateSet.candidate_set_hash,
      } : {}),
    }),
  })
}

export function advanceStep(runId: string, expectedVersion: number, candidateId?: string, decisionId?: string, idempotencyKey = key()): CommandRequest {
  return { runId, endpoint: 'step', idempotencyKey, body: {
      expected_version: expectedVersion,
      idempotency_key: idempotencyKey,
      ...(candidateId ? { candidate_id: candidateId } : {}),
      ...(decisionId ? { decision_id: decisionId } : {}),
    } }
}

export function getReport(runId: string) {
  return request<Report>(`/v1/runs/${encodeURIComponent(runId)}/report`)
}

export function getReportCsv(runId: string) {
  return requestText(`/v1/runs/${encodeURIComponent(runId)}/report?format=csv`, 'text/csv', 'text/csv')
}

export function getPolicyBenchmark() {
  return request<PolicyBenchmark>('/v1/benchmarks/policy-comparison', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({}),
  })
}
