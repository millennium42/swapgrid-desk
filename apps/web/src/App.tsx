import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react'
import {
  addExampleReservation,
  advanceStep,
  ApiFailure,
  completeExampleSwap,
  correctTariffForecast,
  createIdempotencyKey,
  createRun,
  expireTelemetry,
  getReport,
  getReportCsv,
  getRun,
  getPolicyBenchmark,
  getScenarios,
  getRunCommand,
  getTrace,
  getEvaluationRound,
  planMpc,
  requestDecision,
  requestMarketAssessment,
  requestServiceAssessment,
  requestHealthCapacityAssessment,
  requestEvaluationRound,
  reduceSiteExportLimit,
  setPackAvailability,
  submitRunCommand,
  withdrawReservation,
  type CommandRequest,
  type CommandState,
} from './api'
import { MarketAssessmentPanel } from './MarketAssessmentPanel.mjs'
import { ServiceAssessmentPanel } from './ServiceAssessmentPanel.mjs'
import { HealthCapacityAssessmentPanel } from './HealthCapacityAssessmentPanel.mjs'
import { DecisionAgentPanel, isValidCandidateSet, isValidDecision } from './DecisionAgentPanel.mjs'
import { CandidateComparisonPanel } from './CandidateComparisonPanel.mjs'
import { EvaluationRoundPanel } from './EvaluationRoundPanel'
import type { DecisionAgentResponse, EvaluationRound, HealthCapacityAssessment, MarketAssessment, MpcCandidate, MpcCandidateSet, Pack, PolicyBenchmark, Reservation, RunSnapshot, Scenario, ServiceAssessment, TariffProfile, TraceEvent } from './types'

const brl = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'BRL' })
const energy = (value: number) => value.toFixed(2)
const tariff = (value: number) => brl.format(value)
const RUN_STORAGE_KEY = 'swapgrid-run-id'
const COMMAND_STORAGE_KEY = 'swapgrid-pending-command'

type PendingCommand = CommandRequest & {
  commandId?: string
  attempt?: number
  commandError?: string
  status: CommandState['status'] | 'recovering'
}

function readPendingCommandFromSession(): PendingCommand | null {
  try {
    const saved = sessionStorage.getItem(COMMAND_STORAGE_KEY)
    if (!saved) return null
    const command = JSON.parse(saved) as PendingCommand
    if (!command.runId || !command.idempotencyKey || !command.body || !['step', 'events'].includes(command.endpoint)) return null
    return { ...command, status: 'recovering' }
  } catch {
    return null
  }
}

function formatScenarioTime(date: Date, timeZone: string) {
  return new Intl.DateTimeFormat('en-US', {
    year: 'numeric', month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false, timeZone,
  }).format(date)
}

function friendlyError(error: ApiFailure) {
  if (error.code === 'api_unreachable') return 'The local API is not reachable. Start it on 127.0.0.1:8000 and try again.'
  if (error.solver) {
    return `The MPC planner is unavailable (${error.solver.status}; ${error.solver.elapsed_ms} ms measured against a configured ${error.solver.time_limit_ms} ms per-solve limit). This attempt stored no candidate or quote; the existing validated controls remain available, or retry planning.`
  }
  if (error.code === 'command_pending' || error.code === 'command_interrupted') return 'The command may still be running. Its idempotency key is retained; use Retry or recover to check the same receipt.'
  if (error.code === 'version_conflict') return 'This run changed after the displayed snapshot. The latest state was loaded; review it before continuing.'
  if (error.code === 'stale_candidate') return 'This MPC candidate is stale for the current snapshot. The latest state was loaded; replan before committing.'
  if (error.code === 'already_committed') return 'This replay has reached its final interval. The latest state was loaded.'
  return error.message
}

function traceSummary(item: TraceEvent) {
  const details = item.details
  if (item.type === 'run.created') return `Scenario ${String(details.scenario_id ?? 'Appendix A')} created.`
  if (item.type === 'reservation.created') {
    const payload = (details.payload ?? {}) as Record<string, unknown>
    return `${String(payload.reservation_id)} · family ${String(payload.family)} · due ${String(payload.due_at)} · ${String(payload.min_energy_kwh)} kWh minimum.`
  }
  if (item.type === 'reservation.withdrawn') {
    const payload = (details.payload ?? {}) as Record<string, unknown>
    return `Future reservation ${String(payload.reservation_id)} withdrawn; the earlier event remains in the trace.`
  }
  if (item.type === 'forecast.corrected') {
    const payload = (details.payload ?? {}) as Record<string, unknown>
    const buys = payload.buy_prices_brl_per_kwh as number[] | undefined
    const sells = payload.sell_prices_brl_per_kwh as number[] | undefined
    const firstBuy = buys?.[0]
    const firstSell = sells?.[0]
    const start = Number(details.absolute_start_interval ?? 0) + 1
    const count = Number(details.corrected_interval_count ?? buys?.length ?? 1)
    return `Synthetic forecast corrected from interval ${start} for ${count} interval${count === 1 ? '' : 's'} · buy ${brl.format(Number(firstBuy))}/kWh · sell ${brl.format(Number(firstSell))}/kWh.`
  }
  if (item.type === 'site.export_limit_reduced') {
    const payload = (details.payload ?? {}) as Record<string, unknown>
    return 'Maximum site export reduced to ' + String(payload.site_export_kw)
      + ' kW; new plans use this snapshot limit.'
  }
  if (item.type === 'telemetry.expired') {
    return 'Synthetic operator event marked telemetry expired; export fallback is 0 kW (reason: telemetry_expired).'
  }
  if (item.type === 'planner.unavailable') {
    const solver = (details.solver ?? {}) as Record<string, unknown>
    return `MPC planner unavailable - ${String(solver.status ?? 'unknown')} - ${String(solver.elapsed_ms ?? 'unknown')} ms measured - ${String(solver.time_limit_ms ?? 'unknown')} ms per-solve limit.`
  }
  if (item.type === 'pack.availability_changed') {
    const payload = (details.payload ?? {}) as Record<string, unknown>
    return `Pack ${String(payload.pack_id)} marked ${payload.available === false ? 'unavailable' : 'available'}.`
  }
  if (item.type === 'swap.fulfilled') {
    const payload = (details.payload ?? {}) as Record<string, unknown>
    return `${String(payload.reservation_id)} · family ${String(payload.family)} · Pack ${String(payload.delivered_pack_id)} delivered with ${energy(Number(payload.delivered_energy_kwh))} kWh; ${String(payload.returned_pack_id)} returned with ${energy(Number(payload.returned_energy_kwh))} kWh and quarantined for inspection.`
  }
  if (item.type === 'step.committed') {
    const virtualTime = details.virtual_time ? `${String(details.virtual_time)} · ` : ''
    return `${virtualTime}${String(details.mode)} · ${energy(Number(details.import_kwh ?? 0))} kWh imported · ${energy(Number(details.export_kwh ?? 0))} kWh exported · ${brl.format(Number(details.margin_brl ?? 0))} margin.`
  }
  return item.type
}

function canCompleteSwap(reservation: Reservation, packs: Pack[], profile: TariffProfile | undefined, cursor: number) {
  const pack = packs.find((item) => item.id === reservation.pack_id)
  if (!profile) return false
  const start = new Date(profile.start_at)
  const startMinutes = start.getUTCHours() * 60 + start.getUTCMinutes()
  const [dueHour, dueMinute] = reservation.due_at.split(':').map(Number)
  const deadlineCursor = ((dueHour * 60 + dueMinute - startMinutes + 1440) % 1440) / profile.interval_minutes
  return Boolean(Number.isInteger(deadlineCursor) && cursor <= deadlineCursor && pack && pack.available && !pack.quarantined && pack.family === reservation.family && pack.energy_kwh >= reservation.min_energy_kwh)
}

function canWithdrawReservation(reservation: Reservation, profile: TariffProfile | undefined, cursor: number) {
  if (!profile) return false
  const start = new Date(profile.start_at)
  const startMinutes = start.getUTCHours() * 60 + start.getUTCMinutes()
  const [dueHour, dueMinute] = reservation.due_at.split(':').map(Number)
  const deadlineCursor = ((dueHour * 60 + dueMinute - startMinutes + 1440) % 1440) / profile.interval_minutes
  return Number.isInteger(deadlineCursor) && cursor < deadlineCursor
}

function App() {
  const [scenarios, setScenarios] = useState<Scenario[]>([])
  const [loadingScenarios, setLoadingScenarios] = useState(true)
  const [scenarioError, setScenarioError] = useState<ApiFailure | null>(null)
  const [runId, setRunId] = useState<string | null>(() => sessionStorage.getItem(RUN_STORAGE_KEY))
  const [run, setRun] = useState<RunSnapshot | null>(null)
  const [mpcCandidate, setMpcCandidate] = useState<MpcCandidateSet | null>(null)
  const [decisionState, setDecisionState] = useState<{ runId: string; result: DecisionAgentResponse } | null>(null)
  const [decisionStale, setDecisionStale] = useState(false)
  const [trace, setTrace] = useState<TraceEvent[]>([])
  const [busy, setBusy] = useState<'start' | 'reservation' | 'withdrawal' | 'forecast' | 'export-limit' | 'telemetry' | 'availability' | 'swap' | 'step' | 'plan' | 'refresh' | 'report' | 'benchmark' | 'market' | 'service' | 'health' | 'round' | null>(null)
  const [failure, setFailure] = useState<ApiFailure | null>(null)
  const [notice, setNotice] = useState('')
  const [pendingCommand, setPendingCommand] = useState<PendingCommand | null>(readPendingCommandFromSession)
  const [dispatchMode, setDispatchMode] = useState<'baseline' | 'mpc'>('baseline')
  const [playback, setPlayback] = useState<'paused' | 'playing' | 'pausing'>('paused')
  const [lastMpcPlan, setLastMpcPlan] = useState<{ cursor: number; selected: MpcCandidate } | null>(null)
  const [benchmark, setBenchmark] = useState<PolicyBenchmark | null>(null)
  const [benchmarkError, setBenchmarkError] = useState('')
  const [marketAssessment, setMarketAssessment] = useState<MarketAssessment | null>(null)
  const [serviceAssessment, setServiceAssessment] = useState<ServiceAssessment | null>(null)
  const [healthCapacityAssessment, setHealthCapacityAssessment] = useState<{ runId: string; result: HealthCapacityAssessment } | null>(null)
  const [evaluationRound, setEvaluationRound] = useState<EvaluationRound | null>(null)
  const modelUnavailableHold = evaluationRound?.safety_fallback?.reason_code === 'MODEL_UNAVAILABLE'
  const [forecastOffset, setForecastOffset] = useState('0')
  const [forecastBuyPrice, setForecastBuyPrice] = useState('')
  const [forecastSellPrice, setForecastSellPrice] = useState('')
  const [siteExportLimitInput, setSiteExportLimitInput] = useState('2.00')
  const runIdRef = useRef<string | null>(sessionStorage.getItem(RUN_STORAGE_KEY))
  const runRef = useRef<RunSnapshot | null>(null)
  const candidateRef = useRef<MpcCandidateSet | null>(null)
  const decisionRef = useRef<{ runId: string; result: DecisionAgentResponse } | null>(null)
  const dispatchModeRef = useRef<'baseline' | 'mpc'>('baseline')
  const playbackRef = useRef(false)
  const stepInFlightRef = useRef(false)
  const pendingCommandRef = useRef<PendingCommand | null>(pendingCommand)
  const recoveryStartedRef = useRef(false)
  const replayLoopRef = useRef(false)
  const playbackDelayRef = useRef<{ id: number; resolve: () => void } | null>(null)
  const focusRestoreRef = useRef<HTMLElement | null>(null)
  const swapLedgerSectionRef = useRef<HTMLElement | null>(null)

  function rememberKeyboardFocus() {
    const active = document.activeElement
    focusRestoreRef.current = active instanceof HTMLElement && active.matches(':focus-visible') ? active : null
  }

  function restoreKeyboardFocus() {
    const remembered = focusRestoreRef.current
    focusRestoreRef.current = null
    const target = remembered?.isConnected
      ? remembered
      : document.querySelector<HTMLElement>('[data-command-focus-target]')
    if (!target?.isConnected) return
    const restore = (frame: number) => {
      if (!target.isConnected) return
      const active = document.activeElement
      const focusWasLost = active === document.body || active === target
      if (!focusWasLost) return
      if (target.matches(':disabled')) {
        if (frame < 6) window.requestAnimationFrame(() => restore(frame + 1))
        return
      }
      target.focus({ preventScroll: true })
    }
    window.requestAnimationFrame(() => restore(0))
  }

  function keepCandidate(candidate: MpcCandidateSet | null) {
    candidateRef.current = candidate
    setMpcCandidate(candidate)
  }

  function keepDecision(value: { runId: string; result: DecisionAgentResponse } | null) {
    decisionRef.current = value
    setDecisionState(value)
  }

  function keepSnapshot(snapshot: RunSnapshot) {
    if (runRef.current && (runRef.current.run_id !== snapshot.run_id || runRef.current.snapshot_version !== snapshot.snapshot_version)) {
      const hadDecision = Boolean(decisionRef.current || candidateRef.current)
      setMarketAssessment(null)
      setServiceAssessment(null)
      setHealthCapacityAssessment(null)
      setEvaluationRound(null)
      keepDecision(null)
      setDecisionStale(hadDecision)
    }
    runRef.current = snapshot
    setRun(snapshot)
    const candidate = candidateRef.current
    if (candidate && (candidate.snapshot_version !== snapshot.snapshot_version || candidate.cursor !== (snapshot.cursor ?? 0))) {
      keepCandidate(null)
    }
  }

  async function loadScenarios() {
    try {
      setScenarios((await getScenarios()).items)
      setScenarioError(null)
    } catch (error) {
      setScenarioError(error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'Could not load the scenario list.'))
    } finally {
      setLoadingScenarios(false)
    }
  }

  useEffect(() => {
    let active = true
    getScenarios().then(({ items }) => {
      if (active) {
        setScenarios(items)
        setScenarioError(null)
      }
    }).catch((error) => {
      if (active) setScenarioError(error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'Could not load the scenario list.'))
    }).finally(() => {
      if (active) setLoadingScenarios(false)
    })
    return () => { active = false }
  }, [])

  async function syncRun(id: string) {
    const [snapshot, tracePage, roundPage] = await Promise.all([
      getRun(id), getTrace(id), getEvaluationRound(id),
    ])
    if (runIdRef.current !== id) return snapshot
    keepSnapshot(snapshot)
    setTrace(tracePage.items)
    const savedRound = roundPage.round
    setEvaluationRound(
      savedRound?.run_id === id && savedRound.snapshot_version === snapshot.snapshot_version
        ? savedRound
        : null,
    )
    if (snapshot.status === 'completed' || snapshot.status === 'committed') keepCandidate(null)
    return snapshot
  }

  function keepPendingCommand(command: PendingCommand | null) {
    pendingCommandRef.current = command
    setPendingCommand(command)
    if (command) sessionStorage.setItem(COMMAND_STORAGE_KEY, JSON.stringify(command))
    else sessionStorage.removeItem(COMMAND_STORAGE_KEY)
  }

  async function executeDurableCommand(command: CommandRequest): Promise<Record<string, unknown>> {
    const existing = pendingCommandRef.current
    const record: PendingCommand = {
      ...command,
      ...(existing?.runId === command.runId && existing.idempotencyKey === command.idempotencyKey
        ? { commandId: existing.commandId } : {}),
      status: 'pending',
    }
    keepPendingCommand(record)
    let state: CommandState
    try {
      state = await submitRunCommand(command)
      record.commandId = state.command_id
      record.status = state.status
      record.attempt = state.attempt
      record.commandError = state.last_error?.message
      keepPendingCommand(record)
      let delay = 250
      for (let attempt = 0; attempt < 8 && !['applied', 'rejected'].includes(state.status); attempt += 1) {
        await new Promise((resolve) => window.setTimeout(resolve, delay))
        try {
          state = await getRunCommand(command.runId, state.command_id)
        } catch (error) {
          const transient = error instanceof ApiFailure
            && (error.retryable || error.status === 0 || error.status >= 500)
          if (!transient) throw error
        }
        record.status = state.status
        record.attempt = state.attempt
        record.commandError = state.last_error?.message
        keepPendingCommand(record)
        delay = Math.min(delay * 2, 5_000)
      }
      if (state.status === 'applied' && state.receipt) {
        keepPendingCommand(null)
        return state.receipt
      }
      if (state.status === 'rejected') {
        const receipt = state.receipt ?? {}
        keepPendingCommand(null)
        throw new ApiFailure(
          state.receipt_status_code ?? 409,
          typeof receipt.code === 'string' ? receipt.code : 'command_rejected',
          typeof receipt.message === 'string' ? receipt.message : 'The command was rejected.',
          typeof receipt.correlation_id === 'string' ? receipt.correlation_id : state.command_id,
        )
      }
      record.status = state.status
      keepPendingCommand(record)
      throw new ApiFailure(202, 'command_pending', 'The command is still pending. Retry or recover it with the same idempotency key.', state.command_id, true)
    } catch (error) {
      const apiError = error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'The command state could not be confirmed.')
      if (['invalid_request', 'idempotency_conflict'].includes(apiError.code)
          || (apiError.status >= 400 && apiError.status < 500 && !apiError.retryable)) {
        keepPendingCommand(null)
      } else {
        record.status = 'retry'
        keepPendingCommand(record)
      }
      throw apiError
    }
  }

  async function retryPendingCommand() {
    const command = pendingCommandRef.current
    if (!command || busy !== null || stepInFlightRef.current) return
    rememberKeyboardFocus()
    setBusy(command.endpoint === 'step' ? 'step'
      : command.body.type === 'swap.fulfilled' ? 'swap'
        : command.body.type === 'pack.availability_changed' ? 'availability'
          : command.body.type === 'forecast.corrected' ? 'forecast'
            : command.body.type === 'site.export_limit_reduced' ? 'export-limit'
              : command.body.type === 'telemetry.expired' ? 'telemetry'
                : command.body.type === 'reservation.withdrawn' ? 'withdrawal' : 'reservation')
    setFailure(null)
    setNotice('')
    try {
      await executeDurableCommand(command)
      keepCandidate(null)
      await syncRun(command.runId)
      setNotice('The saved command receipt was recovered; the run clock advanced only once.')
    } catch (error) {
      setFailure(error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'The command could not be recovered.'))
    } finally {
      setBusy(null)
      restoreKeyboardFocus()
    }
  }

  useEffect(() => {
    if (recoveryStartedRef.current) return
    recoveryStartedRef.current = true
    const savedRunId = sessionStorage.getItem(RUN_STORAGE_KEY)
    if (savedRunId) {
      runIdRef.current = savedRunId
      void Promise.resolve().then(() => syncRun(savedRunId)).catch((error) => {
        setFailure(error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'The saved run could not be restored.'))
      })
    }
    const pending = pendingCommandRef.current
    if (pending) {
      void Promise.resolve().then(() => executeDurableCommand(pending)).then(() => syncRun(pending.runId)).catch((error) => {
        setFailure(error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'The saved command could not be recovered.'))
      })
    }
  }, [])

  async function quoteCandidate(runId: string, snapshotVersion: number, candidate?: MpcCandidateSet) {
    const result = await requestDecision(runId, snapshotVersion, candidate)
    if (runIdRef.current === runId) {
      keepDecision({ runId, result })
      setDecisionStale(false)
    }
    return result
  }

  async function startRun() {
    const scenario = scenarios[0]
    if (!scenario || stepInFlightRef.current || pendingCommandRef.current) return
    rememberKeyboardFocus()
    playbackRef.current = false
    if (playbackDelayRef.current) {
      window.clearTimeout(playbackDelayRef.current.id)
      playbackDelayRef.current.resolve()
      playbackDelayRef.current = null
    }
    setPlayback('paused')
    setBusy('start')
    setFailure(null)
    setNotice('')
    keepCandidate(null)
    keepDecision(null)
    setDecisionStale(false)
    setLastMpcPlan(null)
    setMarketAssessment(null)
    setServiceAssessment(null)
    setHealthCapacityAssessment(null)
    setEvaluationRound(null)
    try {
      const created = await createRun(scenario)
      runIdRef.current = created.run_id
      setRunId(created.run_id)
      sessionStorage.setItem(RUN_STORAGE_KEY, created.run_id)
      await syncRun(created.run_id)
      setNotice('Run created and stored by the local API.')
    } catch (error) {
      setFailure(error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'Could not start this run.'))
    } finally {
      setBusy(null)
      restoreKeyboardFocus()
    }
  }

  function applySiteExportLimit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const currentRun = runRef.current
    const siteExportKw = Number(siteExportLimitInput)
    if (!currentRun || !Number.isFinite(siteExportKw)
        || siteExportKw < 0 || siteExportKw > currentRun.site_export_kw) {
      setFailure(new ApiFailure(
        422,
        'invalid_site_export_limit',
        'Enter a finite, non-negative export limit no higher than the current site limit.',
      ))
      return
    }
    void runCommand(
      'export-limit',
      (idempotencyKey) => reduceSiteExportLimit(
        currentRun.run_id, currentRun.snapshot_version, siteExportKw, idempotencyKey,
      ),
      'Site export limit reduced to ' + siteExportKw
        + ' kW. Previous MPC candidates and decisions were invalidated.',
    )
  }

  function applyForecastCorrection(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const currentRun = runRef.current
    const offset = Number(forecastOffset)
    const buy = Number(forecastBuyPrice)
    const sell = Number(forecastSellPrice)
    if (!currentRun || !Number.isInteger(offset) || offset < 0 || offset > 31
        || !Number.isFinite(buy) || !Number.isFinite(sell)) {
      setFailure(new ApiFailure(422, 'invalid_forecast', 'Enter a finite buy and sell tariff and an interval offset from 0 to 31.'))
      return
    }
    void runCommand(
      'forecast',
      (idempotencyKey) => correctTariffForecast(
        currentRun.run_id, currentRun.snapshot_version, offset, buy, sell, idempotencyKey,
      ),
      'Forecast correction applied to the uncommitted interval; earlier ledger rows remain unchanged.',
    )
  }

  function markSyntheticTelemetryExpired() {
    const currentRun = runRef.current
    if (!currentRun || currentRun.telemetry_expired) return
    void runCommand(
      'telemetry',
      (idempotencyKey) => expireTelemetry(
        currentRun.run_id, currentRun.snapshot_version, idempotencyKey,
      ),
      'Synthetic telemetry marked expired. Export fallback is active at 0 kW; reservation checks remain enabled.',
    )
  }

  async function runCommand(kind: 'reservation' | 'withdrawal' | 'forecast' | 'export-limit' | 'telemetry' | 'availability' | 'swap' | 'step', action: (idempotencyKey: string) => CommandRequest, success: string) {
    const currentRun = runRef.current
    if (!currentRun || stepInFlightRef.current || playbackRef.current || pendingCommandRef.current) return
    rememberKeyboardFocus()
    setBusy(kind)
    setFailure(null)
    setNotice('')
    try {
      await executeDurableCommand(action(createIdempotencyKey()))
      keepCandidate(null)
      const latest = await syncRun(currentRun.run_id)
      if (kind === 'swap' && !latest.reservations.some((reservation) => canCompleteSwap(reservation, latest.packs, profile, latest.cursor ?? latest.ledger.length))) {
        focusRestoreRef.current = swapLedgerSectionRef.current
      }
      setNotice(success)
    } catch (error) {
      const apiError = error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'The action could not be completed.')
      setFailure(apiError)
      if (apiError.code === 'stale_candidate') keepCandidate(null)
      if (['version_conflict', 'already_committed', 'idempotency_conflict', 'stale_candidate'].includes(apiError.code)) {
        try {
          await syncRun(currentRun.run_id)
        } catch {
          // Keep the conflict message visible if the follow-up refresh also fails.
        }
      }
    } finally {
      setBusy(null)
      restoreKeyboardFocus()
    }
  }

  async function planRun() {
    const currentRun = runRef.current
    if (!currentRun || currentRun.cursor === currentRun.replay_intervals || stepInFlightRef.current || playbackRef.current) return
    rememberKeyboardFocus()
    dispatchModeRef.current = 'mpc'
    setDispatchMode('mpc')
    setBusy('plan')
    setFailure(null)
    setNotice('')
    try {
      const candidate = await planMpc(currentRun.run_id)
      const latest = await syncRun(currentRun.run_id)
      if (latest.snapshot_version !== candidate.snapshot_version || (latest.cursor ?? 0) !== candidate.cursor || latest.status === 'completed' || latest.status === 'committed') {
        await quoteCandidate(currentRun.run_id, candidate.snapshot_version, candidate)
        keepCandidate(null)
        setFailure(new ApiFailure(409, 'stale_candidate', 'The run changed while the MPC plan was being prepared. The Decisor abstained; replan for the latest snapshot.'))
        return
      }
      keepCandidate(candidate)
      const decision = await quoteCandidate(currentRun.run_id, candidate.snapshot_version, candidate)
      const validDecision = isValidDecision(
        decision, currentRun.run_id, currentRun.run_id, latest.snapshot_version, candidate,
      )
      if (validDecision && decision.status !== 'ABSTAIN' && candidate.candidate_ids.includes(decision.candidate_id ?? '')) {
        setNotice('The local Decisor compared the emitted options and returned a preview-only quote. Only the selected option’s validated first 15-minute action is eligible for the one-step control.')
      } else if (!validDecision) {
        setNotice('The Decisor response did not validate against this run, snapshot, candidate, hashes, action, or evidence. No candidate was approved.')
      } else {
        setNotice(`The Decisor abstained (${decision.fallback_code}). No candidate was approved for a step.`)
      }
    } catch (error) {
      const apiError = error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'Could not plan this run.')
      keepCandidate(null)
      keepDecision(null)
      if (apiError.status === 409) {
        try {
          await syncRun(currentRun.run_id)
        } catch {
          // Keep the planning conflict visible if the follow-up refresh also fails.
        }
      }
      setFailure(apiError)
    } finally {
      setBusy(null)
      restoreKeyboardFocus()
    }
  }

  async function refreshRun() {
    const id = runIdRef.current
    if (!id || stepInFlightRef.current || playbackRef.current) return
    rememberKeyboardFocus()
    setBusy('refresh')
    try {
      await syncRun(id)
      setFailure(null)
      setNotice('Run state refreshed from the local API.')
    } catch (error) {
      setFailure(error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'Could not refresh this run.'))
    } finally {
      setBusy(null)
      restoreKeyboardFocus()
    }
  }

  async function downloadReport(format: 'json' | 'csv') {
    const currentRun = runRef.current
    if (!currentRun) return
    rememberKeyboardFocus()
    const reportFocusTarget = focusRestoreRef.current
    setBusy('report')
    setFailure(null)
    let downloadTriggered = false
    try {
      const content = format === 'json'
        ? JSON.stringify(await getReport(currentRun.run_id), null, 2)
        : await getReportCsv(currentRun.run_id)
      const mediaType = format === 'json' ? 'application/json' : 'text/csv;charset=utf-8'
      const url = URL.createObjectURL(new Blob([content], { type: mediaType }))
      const link = document.createElement('a')
      link.href = url
      link.download = `swapgrid-report-${currentRun.run_id.slice(0, 8)}.${format}`
      document.body.append(link)
      link.click()
      downloadTriggered = true
      link.remove()
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
      setNotice(`${format.toUpperCase()} report downloaded.`)
    } catch (error) {
      setFailure(error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'Could not export this report.'))
    } finally {
      setBusy(null)
      restoreKeyboardFocus()
      if (downloadTriggered && reportFocusTarget?.isConnected) {
        window.setTimeout(() => {
          if (document.activeElement === document.body
            && reportFocusTarget.isConnected
            && !reportFocusTarget.matches(':disabled')) {
            reportFocusTarget.focus({ preventScroll: true })
          }
        }, 100)
      }
    }
  }

  async function runPolicyBenchmark() {
    rememberKeyboardFocus()
    setBusy('benchmark')
    setFailure(null)
    setBenchmarkError('')
    try {
      setBenchmark(await getPolicyBenchmark())
      setNotice('Synthetic S01/S02 comparison finished. No winner is declared.')
    } catch (error) {
      setBenchmarkError(error instanceof ApiFailure ? friendlyError(error) : 'The policy comparison could not be completed.')
    } finally {
      setBusy(null)
      restoreKeyboardFocus()
    }
  }

  async function assessMarket() {
    const currentRun = runRef.current
    if (!currentRun || busy !== null || stepInFlightRef.current || playbackRef.current) return
    rememberKeyboardFocus()
    setBusy('market')
    setFailure(null)
    setNotice('')
    try {
      const assessment = await requestMarketAssessment(currentRun.run_id)
      const latest = await getRun(currentRun.run_id)
      keepSnapshot(latest)
      setMarketAssessment(assessment.snapshot_version === latest.snapshot_version ? assessment : {
        ...assessment,
        status: 'ABSTAIN',
        summary: 'The run changed after this request. No assessment is available for the current snapshot.',
        risk_codes: [],
        evidence_ids: [],
        availability: 'UNAVAILABLE',
        provider: null,
        model: null,
        unavailable_reason: 'snapshot_changed',
        fallback_reason: null,
      })
    } catch (error) {
      setFailure(error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'The market assessment could not be completed.'))
    } finally {
      setBusy(null)
      restoreKeyboardFocus()
    }
  }

  async function assessService() {
    const currentRun = runRef.current
    if (!currentRun || busy !== null || stepInFlightRef.current || playbackRef.current) return
    const requestedVersion = currentRun.snapshot_version
    rememberKeyboardFocus()
    setBusy('service')
    setFailure(null)
    setNotice('')
    try {
      const assessment = await requestServiceAssessment(currentRun.run_id)
      const latest = await getRun(currentRun.run_id)
      keepSnapshot(latest)
      if (latest.snapshot_version !== requestedVersion || assessment.snapshot_version !== requestedVersion) {
        setServiceAssessment(null)
        setNotice('The run changed while the service assessment was being prepared. Request a new assessment for the current snapshot.')
      } else {
        setServiceAssessment(assessment)
      }
    } catch (error) {
      setFailure(error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'The service assessment could not be completed.'))
    } finally {
      setBusy(null)
      restoreKeyboardFocus()
    }
  }

  async function assessHealthCapacity() {
    const currentRun = runRef.current
    if (!currentRun || busy !== null || stepInFlightRef.current || playbackRef.current) return
    const requestedRunId = currentRun.run_id
    const requestedVersion = currentRun.snapshot_version
    rememberKeyboardFocus()
    setBusy('health')
    setFailure(null)
    setNotice('')
    try {
      const assessment = await requestHealthCapacityAssessment(requestedRunId)
      const latest = await getRun(requestedRunId)
      if (runIdRef.current !== requestedRunId) return
      keepSnapshot(latest)
      if (latest.snapshot_version !== requestedVersion || assessment.snapshot_version !== requestedVersion) {
        setHealthCapacityAssessment(null)
        setNotice('The run changed while health and capacity facts were being assessed. Request a new assessment for the current snapshot.')
      } else {
        setHealthCapacityAssessment({ runId: requestedRunId, result: assessment })
      }
    } catch (error) {
      setFailure(error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'The health and capacity assessment could not be completed.'))
    } finally {
      setBusy(null)
      restoreKeyboardFocus()
    }
  }

  async function runEvaluationRound() {
    const currentRun = runRef.current
    if (!currentRun || busy !== null || stepInFlightRef.current || playbackRef.current) return
    const requestedRunId = currentRun.run_id
    const requestedVersion = currentRun.snapshot_version
    rememberKeyboardFocus()
    setBusy('round')
    setFailure(null)
    setNotice('')
    let monitoring = true
    const monitorRound = async () => {
      let delay = 250
      while (monitoring) {
        try {
          const current = await getEvaluationRound(requestedRunId)
          if (monitoring && runIdRef.current === requestedRunId) {
            const value = current.round?.run_id === requestedRunId
              && current.round.snapshot_version === requestedVersion
              ? current.round
              : null
            setEvaluationRound(value)
          }
        } catch {
          // The POST result remains authoritative if progress polling is interrupted.
        }
        await new Promise((resolve) => window.setTimeout(resolve, delay))
        delay = Math.min(delay * 2, 2000)
      }
    }
    const monitor = monitorRound()
    try {
      const result = await requestEvaluationRound(requestedRunId)
      monitoring = false
      const [latest, tracePage] = await Promise.all([
        getRun(requestedRunId), getTrace(requestedRunId),
      ])
      if (runIdRef.current !== requestedRunId) return
      keepSnapshot(latest)
      setTrace(tracePage.items)
      if (latest.snapshot_version !== requestedVersion || result.snapshot_version !== requestedVersion) {
        setEvaluationRound(null)
        setNotice('The run changed while this round was running. Its old briefs were discarded for the current snapshot.')
      } else {
        setEvaluationRound(result.run_id === requestedRunId ? result : null)
        if (result.safety_fallback) {
          keepCandidate(null)
          keepDecision(null)
          setLastMpcPlan(null)
          setDecisionStale(false)
        }
        setNotice(result.safety_fallback
          ? 'Model unavailable. Validated HOLD at 0 kW export; no quote or step is authorized.'
          : result.status === 'retry'
          ? 'Completed evaluation checkpoints were saved. Resume will run only the pending roles.'
          : result.status === 'running'
            ? 'This round is still running in another worker. Refresh its progress before retrying.'
            : result.status === 'stale'
              ? 'The snapshot changed during this round; its result was discarded.'
              : `The evaluation round was saved for snapshot v${result.snapshot_version}.`)
      }
    } catch (error) {
      setFailure(error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'The evaluation round could not be completed.'))
    } finally {
      monitoring = false
      await monitor
      setBusy(null)
      restoreKeyboardFocus()
    }
  }

  async function commitOneStep(automatic: boolean): Promise<boolean> {
    const id = runIdRef.current
    if (!id || stepInFlightRef.current || pendingCommandRef.current) return false
    stepInFlightRef.current = true
    setFailure(null)
    setNotice('')
    let committedCursor = 0
    try {
      const snapshot = await getRun(id)
      keepSnapshot(snapshot)
      committedCursor = snapshot.cursor ?? snapshot.ledger.length
      if (committedCursor >= snapshot.replay_intervals || snapshot.status === 'completed') {
        await syncRun(id)
        return false
      }

      const mode = dispatchModeRef.current
      let candidate: MpcCandidateSet | null = null
      let selectedCandidateId: string | undefined
      let selectedDecisionId: string | undefined
      if (mode === 'mpc') {
        setBusy('plan')
        const cached = !automatic ? candidateRef.current : null
        candidate = cached && cached.snapshot_version === snapshot.snapshot_version && cached.cursor === committedCursor
          ? cached
          : await planMpc(id)
        const latest = await getRun(id)
        keepSnapshot(latest)
        if (latest.snapshot_version !== candidate.snapshot_version || (latest.cursor ?? 0) !== candidate.cursor) {
          await quoteCandidate(id, candidate.snapshot_version, candidate)
          throw new ApiFailure(409, 'stale_candidate', 'The run changed while MPC was planning. Replan for the latest cursor and version.')
        }

        const priorDecision = decisionRef.current
        const cachedDecision = priorDecision?.runId === id
          && priorDecision.result.status !== 'ABSTAIN'
          && priorDecision.result.snapshot_version === snapshot.snapshot_version
          && priorDecision.result.input_hash === candidate.input_hash
          && priorDecision.result.candidate_set_id === candidate.candidate_set_id
          && priorDecision.result.candidate_set_hash === candidate.candidate_set_hash
          ? priorDecision.result : null
        const decision = cachedDecision ?? await quoteCandidate(id, snapshot.snapshot_version, candidate)
        const validDecision = isValidDecision(
          decision, id, id, snapshot.snapshot_version, candidate,
        )
        const selected = candidate.candidates.find((item) => item.candidate_id === decision.candidate_id)
        const action = selected?.plan.action
        const expectedAction = action
          ? action.import_kw > 1e-9 ? 'BUY' : action.export_kw > 1e-9 ? 'SELL' : 'HOLD'
          : null
        if (!validDecision || decision.status === 'ABSTAIN' || !selected
            || decision.recommended_action !== expectedAction || !decision.decision_id) {
          keepCandidate(candidate)
          setNotice(validDecision
            ? `The Decisor abstained (${decision.fallback_code}) or returned a mismatched candidate. No step was committed.`
            : 'The Decisor response failed current run, snapshot, candidate, hash, action, or evidence checks. No step was committed.')
          return false
        }
        if (automatic && !playbackRef.current) {
          keepCandidate(candidate)
          return false
        }
        selectedCandidateId = decision.candidate_id ?? undefined
        selectedDecisionId = decision.decision_id
      }

      setBusy('step')
      await executeDurableCommand(advanceStep(
        id, snapshot.snapshot_version, selectedCandidateId, selectedDecisionId, createIdempotencyKey(),
      ))
      if (candidate && selectedCandidateId) {
        const selected = candidate.candidates.find((item) => item.candidate_id === selectedCandidateId)
        if (selected) setLastMpcPlan({ cursor: candidate.cursor, selected })
      }
      keepCandidate(null)
      await syncRun(id)
      setNotice(`Interval ${committedCursor + 1} committed using deterministic-${mode}.`)
      return true
    } catch (error) {
      const apiError = error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'The replay step could not be completed.')
      setFailure(apiError)
      if (apiError.code === 'stale_candidate') keepCandidate(null)
      if (['version_conflict', 'already_committed', 'idempotency_conflict', 'stale_candidate'].includes(apiError.code)) {
        try {
          await syncRun(id)
        } catch {
          // Preserve the conflict message if the refresh also fails.
        }
      }
      if (automatic) playbackRef.current = false
      return false
    } finally {
      stepInFlightRef.current = false
      setBusy(null)
      if (!automatic) restoreKeyboardFocus()
    }
  }

  function pauseReplay() {
    playbackRef.current = false
    if (playbackDelayRef.current) {
      window.clearTimeout(playbackDelayRef.current.id)
      playbackDelayRef.current.resolve()
      playbackDelayRef.current = null
    }
    setPlayback(stepInFlightRef.current ? 'pausing' : 'paused')
  }

  function playReplay() {
    const snapshot = runRef.current
    if (!snapshot || pendingCommandRef.current || (snapshot.cursor ?? snapshot.ledger.length) >= snapshot.replay_intervals) return
    playbackRef.current = true
    setPlayback('playing')
    if (replayLoopRef.current) return
    replayLoopRef.current = true
    void (async () => {
      try {
        while (playbackRef.current) {
          const advanced = await commitOneStep(true)
          if (!advanced || !playbackRef.current) break
          await new Promise<void>((resolve) => {
            const id = window.setTimeout(() => {
              playbackDelayRef.current = null
              resolve()
            }, 350)
            playbackDelayRef.current = { id, resolve }
          })
        }
      } finally {
        replayLoopRef.current = false
        playbackRef.current = false
        setPlayback('paused')
      }
    })()
  }

  function togglePlayback() {
    if (playbackRef.current) pauseReplay()
    else playReplay()
  }

  function selectDispatchMode(mode: 'baseline' | 'mpc') {
    dispatchModeRef.current = mode
    setDispatchMode(mode)
    keepCandidate(null)
    keepDecision(null)
    setDecisionStale(false)
  }

  function stepOnce() {
    if (playback !== 'paused' || stepInFlightRef.current || busy !== null) return
    rememberKeyboardFocus()
    void commitOneStep(false)
  }

  const runComplete = run?.status === 'completed' || run?.status === 'committed'
  const ledger = run ? run.ledger[run.ledger.length - 1] : undefined
  const unavailableC = run?.packs.find((pack) => pack.id === 'C')?.available === false
  const exampleReservationAdded = run?.reservations.some((reservation) => reservation.id === 'swap-b') === true || run?.swap_ledger.some((swap) => swap.reservation_id === 'swap-b') === true
  const executionStrategy = dispatchMode === 'mpc' ? 'deterministic-mpc' : 'deterministic-baseline'
  const activeScenario = scenarios.find((scenario) => scenario.id === run?.scenario_id) ?? scenarios[0]
  const profile = activeScenario?.mpc_tariff_profile
  const cursor = run ? run.cursor ?? run.ledger.length : 0
  const swappableReservation = run?.reservations.find((reservation) => canCompleteSwap(reservation, run.packs, profile, cursor))
  const swappablePack = run?.packs.find((pack) => pack.id === swappableReservation?.pack_id)
  const virtualTime = profile ? new Date(Date.parse(profile.start_at) + cursor * profile.interval_minutes * 60_000) : null
  const localTimeZone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'local time'
  const currentTariffOverride = run?.tariff_overrides?.[String(cursor)]
  const cursorBuy = profile && cursor < profile.replay_intervals
    ? currentTariffOverride?.buy_price_brl_per_kwh ?? profile.buy_prices_brl_per_kwh[cursor]
    : undefined
  const cursorSell = profile && cursor < profile.replay_intervals
    ? currentTariffOverride?.sell_price_brl_per_kwh ?? profile.sell_prices_brl_per_kwh[cursor]
    : undefined

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="brand-lockup">
          <span className="brand-mark" aria-hidden="true"><span /></span>
          <span className="brand-name">SwapGrid <strong>Desk</strong><small>LOCAL DISPATCH WORKSPACE</small></span>
        </div>
        <div className="mode-tags" aria-label="Simulation mode">
          <span className="tag tag-simulation"><span className="tag-dot" />SIMULATION</span>
          <span className="tag tag-deterministic">DETERMINISTIC</span>
        </div>
      </header>

      <main>
        <section className="intro" aria-labelledby="page-title">
          <div>
            <p className="eyebrow"><span className="eyebrow-line" />CONTROL ROOM <span>/</span> APPENDIX A</p>
            <h1 id="page-title">Dispatch control</h1>
            <p className="intro-copy">Run a 24-hour synthetic dispatch, inspect each 15-minute decision, and compare baseline with rolling MPC.</p>
          </div>
          <div className="intro-actions">
            {scenarios.length > 0 && <button className="button button-primary" type="button" onClick={() => void startRun()} disabled={busy !== null || pendingCommand !== null || loadingScenarios || playback !== 'paused'}>
              <span className="button-symbol" aria-hidden="true">{run ? '↻' : '▶'}</span>
              {busy === 'start' ? 'Starting run…' : run ? 'Reset · start a new run' : 'Run the grid squeeze'}
            </button>}
            {run && <button className="button button-quiet" type="button" onClick={() => void refreshRun()} disabled={busy !== null}>
              {busy === 'refresh' ? 'Refreshing…' : 'Refresh state'}
            </button>}
          </div>
        </section>

        <div className="run-strip" aria-live="polite">
          <div className="run-state">
            <span className={`state-light ${run ? runComplete ? 'state-complete' : 'state-open' : loadingScenarios ? 'state-loading' : 'state-ready'}`} />
            <span className="run-state-label">{loadingScenarios ? 'Connecting to local API' : run ? runComplete ? 'Replay complete' : playback === 'playing' ? 'Replay running' : playback === 'pausing' ? 'Pausing after current request' : `Run ${run.status}` : scenarioError ? 'API unavailable' : 'Ready to run'}</span>
            {run && <span className="version-label">VERSION {run.snapshot_version}</span>}
          </div>
          {run && <span className="strategy-label">NEXT STEP · {executionStrategy}</span>}
          <span className="run-scope">24 HOUR REPLAY <span>·</span> 96 STEPS <span>·</span> SYNTHETIC DATA</span>
        </div>

        {run?.telemetry_expired && <section className="notice notice-conflict telemetry-fallback" role="status" aria-live="polite">
          <div>
            <strong>Telemetry expired · synthetic export fallback</strong>
            <p>Export is capped at {run.effective_site_export_kw.toFixed(2)} kW because the operator marked this scenario input expired ({run.fallback_reason}). Reservation and service checks remain active; no age threshold or physical telemetry is inferred.</p>
          </div>
        </section>}

        {scenarioError && !run && <section className="notice notice-error" role="alert">
          <div><strong>Could not connect to the scenario API</strong><p>{friendlyError(scenarioError)}</p></div>
          <button className="button button-quiet" type="button" onClick={() => { setLoadingScenarios(true); void loadScenarios() }} disabled={loadingScenarios}>Retry connection</button>
        </section>}

        {failure && <section className={`notice ${failure.code === 'version_conflict' || failure.code === 'stale_candidate' ? 'notice-conflict' : 'notice-error'}`} role="alert">
          <div><strong>{failure.code === 'solver_budget_exceeded' ? 'Solver budget reached' : failure.code === 'stale_candidate' ? 'MPC preview is stale' : failure.code === 'version_conflict' ? 'Run version conflict' : failure.code === 'already_committed' ? 'Replay complete' : 'Action needs attention'}</strong>
            <p>{friendlyError(failure)}{failure.correlation_id && <span className="correlation"> Request {failure.correlation_id}</span>}</p>
          </div>
          {failure.code === 'stale_candidate' && run && !runComplete ?
            <button className="button button-secondary" type="button" onClick={() => void planRun()} disabled={busy !== null}>{busy === 'plan' ? 'Planning…' : 'Replan MPC'}</button> :
            runId && <button className="button button-quiet" type="button" onClick={() => void refreshRun()} disabled={busy !== null}>Refresh state</button>}
        </section>}

        {pendingCommand && <section className="notice notice-conflict" role="status" aria-live="polite">
          <div>
            <strong>{pendingCommand.status === 'running' ? 'Command is running' : pendingCommand.status === 'applied' ? 'Command applied' : pendingCommand.status === 'recovering' ? 'Recovering saved command' : 'Command is awaiting recovery'}</strong>
            <p>The same idempotency key is retained. Status: {pendingCommand.status}; attempt {pendingCommand.attempt ?? 0}.{pendingCommand.commandError ? ` ${pendingCommand.commandError}` : ''}</p>
          </div>
          <button className="button button-secondary" type="button" onClick={() => void retryPendingCommand()} disabled={busy !== null}>
            {busy ? 'Checking command…' : 'Retry or recover'}
          </button>
        </section>}

        {notice && <p className="success-message" role="status">{notice}</p>}

        <section className="metrics-grid" aria-label="Run metrics">
          <Metric label="AC imported" value={run ? energy(run.metrics.import_kwh) : '—'} unit="kWh" accent="blue" />
          <Metric label="AC exported" value={run ? energy(run.metrics.export_kwh) : '—'} unit="kWh" accent="teal" />
          <Metric label="Energy margin" value={run ? brl.format(run.metrics.margin_brl) : '—'} unit="BRL" accent="gold" />
        </section>

        {run && profile && virtualTime && <section className="replay-grid" aria-label="24-hour replay controls and tariff chart">
          <section className="panel replay-panel" aria-labelledby="replay-title">
            <PanelHeading id="replay-title" eyebrow="VIRTUAL CLOCK" title="24-hour replay" suffix={<span className="count-chip">{profile.interval_minutes} MIN / STEP</span>} />
            <div className="cursor-progress">
              <div className="cursor-progress-label"><span>CURSOR</span><strong><output>{cursor}</output> / {run.replay_intervals}</strong></div>
              <progress value={Math.min(cursor, run.replay_intervals)} max={run.replay_intervals} aria-label={`Replay cursor ${cursor} of ${run.replay_intervals} intervals`} />
            </div>
            <div className="virtual-clock">
              <div><span>SCENARIO TIME · UTC</span><time dateTime={virtualTime.toISOString()}>{formatScenarioTime(virtualTime, 'UTC')} UTC</time></div>
              <div><span>LOCAL TIME · {localTimeZone}</span><time dateTime={virtualTime.toISOString()}>{formatScenarioTime(virtualTime, localTimeZone)}</time></div>
            </div>
            <div className="cursor-tariffs" aria-label="Tariffs for the current uncommitted interval">
              <div><span>BUY TARIFF · BRL/kWh</span><strong>{cursorBuy === undefined ? 'Complete' : tariff(cursorBuy)}<small>{cursorBuy === undefined ? '' : ' / kWh'}</small></strong></div>
              <div><span>SELL TARIFF · BRL/kWh</span><strong>{cursorSell === undefined ? 'Complete' : tariff(cursorSell)}<small>{cursorSell === undefined ? '' : ' / kWh'}</small></strong></div>
              {cursorBuy !== undefined && <p>Prices are synthetic · {profile.version}</p>}
            </div>
            {!runComplete && <form className="forecast-correction" onSubmit={applyForecastCorrection} aria-label="Correct synthetic tariff forecast">
              <div>
                <h3>Correct synthetic forecast</h3>
                <p>Offset 0 is the next uncommitted interval. Only a committed step enters the energy ledger; zero and negative tariffs are valid.</p>
              </div>
              <div className="forecast-correction-fields">
                <label>Interval offset (0–31)
                  <input aria-label="Forecast interval offset" type="number" min="0" max="31" step="1" required value={forecastOffset} onChange={(event) => setForecastOffset(event.target.value)} />
                </label>
                <label>Buy tariff (BRL/kWh)
                  <input aria-label="Buy tariff (BRL/kWh)" type="number" step="any" required value={forecastBuyPrice} onChange={(event) => setForecastBuyPrice(event.target.value)} />
                </label>
                <label>Sell tariff (BRL/kWh)
                  <input aria-label="Sell tariff (BRL/kWh)" type="number" step="any" required value={forecastSellPrice} onChange={(event) => setForecastSellPrice(event.target.value)} />
                </label>
              </div>
              <button className="button button-secondary" type="submit" disabled={busy !== null || pendingCommand !== null || playback !== 'paused'}>
                {busy === 'forecast' ? 'Applying correction…' : 'Apply forecast correction'}
              </button>
            </form>}
            <fieldset className="dispatch-mode" disabled={busy !== null || playback !== 'paused' || modelUnavailableHold}>
              <legend>Dispatch strategy</legend>
              <label className={dispatchMode === 'baseline' ? 'strategy-option strategy-selected' : 'strategy-option'}>
                <input type="radio" name="dispatch-strategy" value="baseline" checked={dispatchMode === 'baseline'} onChange={() => selectDispatchMode('baseline')} />
                <span><strong>Baseline</strong><small>Deterministic reference policy</small></span>
              </label>
              <label className={dispatchMode === 'mpc' ? 'strategy-option strategy-selected' : 'strategy-option'}>
                <input type="radio" name="dispatch-strategy" value="mpc" checked={dispatchMode === 'mpc'} onChange={() => selectDispatchMode('mpc')} />
                <span><strong>Rolling MPC</strong><small>Plan the current state; commit one step</small></span>
              </label>
            </fieldset>
            <div className="replay-actions">
              <button className="button button-secondary" type="button" data-command-focus-target onClick={stepOnce} disabled={busy !== null || pendingCommand !== null || playback !== 'paused' || runComplete || modelUnavailableHold}>
                {busy === 'plan' ? 'Planning…' : busy === 'step' ? 'Committing…' : 'Advance one step'}
              </button>
              <button className="button button-primary" type="button" onClick={togglePlayback} disabled={!run || runComplete || pendingCommand !== null || modelUnavailableHold || (playback === 'paused' && busy !== null)} aria-label={playback === 'playing' ? 'Pause replay' : playback === 'pausing' ? 'Resume replay' : cursor === 0 ? 'Start replay' : 'Resume replay'}>
                {playback === 'playing' ? 'Pause replay' : playback === 'pausing' ? 'Resume replay' : cursor === 0 ? 'Start replay' : 'Resume replay'}
              </button>
              {dispatchMode === 'mpc' && <button className="button button-quiet" type="button" onClick={() => void planRun()} disabled={busy !== null || playback !== 'paused' || runComplete || modelUnavailableHold}>
                {busy === 'plan' ? 'Planning…' : mpcCandidate ? 'Replan preview' : 'Plan MPC preview'}
              </button>}
            </div>
            <p className="playback-status" role="status" aria-live="polite">{playback === 'playing' ? 'Replay advances serially and refreshes the snapshot after each commit.' : playback === 'pausing' ? 'Waiting for the current API request to finish; no next step will start.' : `Paused at interval ${cursor} of ${run.replay_intervals}.`}</p>
            <p className="synthetic-note">All prices and results are synthetic. MPC evaluates 32 known intervals (8 hours), but only the current 15-minute action enters this ledger; the other 31 projected steps are not committed.</p>
             {mpcCandidate && <CandidateComparisonPanel
               candidateSet={mpcCandidate}
               decision={decisionState?.runId === run.run_id ? decisionState.result : null}
               decisionRunId={decisionState?.runId ?? null}
               currentRunId={run.run_id}
               currentVersion={run.snapshot_version}
               stale={mpcCandidate.snapshot_version !== run.snapshot_version || mpcCandidate.cursor !== cursor}
             />}
             {mpcCandidate && <MpcPlanPreview
               candidate={mpcCandidate}
               decision={decisionState?.runId === run.run_id ? decisionState.result : null}
               decisionRunId={decisionState?.runId ?? null}
               currentRunId={run.run_id}
               currentVersion={run.snapshot_version}
               stale={mpcCandidate.snapshot_version !== run.snapshot_version || mpcCandidate.cursor !== cursor}
             />}
            {dispatchMode === 'mpc' && <DecisionAgentPanel
              decision={decisionState?.result ?? null}
              decisionRunId={decisionState?.runId ?? null}
              currentRunId={run.run_id}
              currentVersion={run.snapshot_version}
              candidateSet={mpcCandidate}
              staleNotice={decisionStale}
            />}
            {lastMpcPlan && !mpcCandidate && <p className="horizon-receipt">Last MPC projection from interval {lastMpcPlan.cursor}: {brl.format(lastMpcPlan.selected.plan.horizon_economics.net_margin_brl)} over 32 synthetic intervals. Projection only; actual committed results appear below.</p>}
            <p className="reset-note">Reset creates a new persisted run. Earlier runs remain stored in the local API history.</p>
          </section>
          <TariffChart profile={profile} cursor={cursor} overrides={run.tariff_overrides ?? {}} />
        </section>}

        {loadingScenarios && !run && <section className="empty-panel" aria-busy="true"><span className="loading-mark" aria-hidden="true" /><p>Loading the Appendix A scenario…</p></section>}

        {!loadingScenarios && !run && !scenarioError && <section className="empty-panel">
          <span className="empty-icon" aria-hidden="true">01</span>
          <div><h2>No run is active</h2><p>{scenarios.length ? scenarios[0].summary : 'No scenarios are available from the local API.'}</p></div>
          <span className="empty-callout">Start a run to inspect packs and reservations.</span>
        </section>}

        {run && <MarketAssessmentPanel
          assessment={marketAssessment}
          currentVersion={run.snapshot_version}
          onRequest={() => void assessMarket()}
          busy={busy === 'market'}
          disabled={busy !== null || playback !== 'paused' || runComplete}
        />}

        {run && <ServiceAssessmentPanel
          assessment={serviceAssessment}
          currentVersion={run.snapshot_version}
          onRequest={() => void assessService()}
          busy={busy === 'service'}
          disabled={busy !== null || playback !== 'paused'}
        />}

        {run && <HealthCapacityAssessmentPanel
          assessment={healthCapacityAssessment?.result ?? null}
          assessmentRunId={healthCapacityAssessment?.runId ?? null}
          currentRunId={run.run_id}
          currentVersion={run.snapshot_version}
          onRequest={() => void assessHealthCapacity()}
          busy={busy === 'health'}
          disabled={busy !== null || playback !== 'paused'}
        />}

        {run && <EvaluationRoundPanel
          round={evaluationRound}
          currentRunId={run.run_id}
          currentVersion={run.snapshot_version}
          onRequest={() => void runEvaluationRound()}
          busy={busy === 'round'}
          disabled={busy !== null || playback !== 'paused'}
        />}

        <section className="panel benchmark-panel" aria-labelledby="benchmark-title" aria-busy={busy === 'benchmark'}>
          <div className="benchmark-panel-heading">
            <PanelHeading id="benchmark-title" eyebrow="PAIRED POLICY BENCHMARK" title="Compare synthetic policies" suffix={<span className="count-chip">S01 · S02</span>} />
            <button className="button button-secondary" type="button" onClick={() => void runPolicyBenchmark()} disabled={busy !== null || playback !== 'paused'}>
              {busy === 'benchmark' ? 'Comparing…' : benchmark ? 'Run comparison again' : 'Run policy comparison'}
            </button>
          </div>
          <p className="benchmark-intro" id="benchmark-note">A holds its initial family targets fixed at X 9.00 kWh and Y 3.00 kWh, charging below target when physical capacity permits, and never exports. B buys at or below R$0.35/kWh and sells at or above R$0.60/kWh; it keeps one dispatchable pack per family at fixed floors of X 4.25 kWh and Y 2.50 kWh. C is the current rolling MPC. Energy margin excludes swap revenue. Each 32-step episode uses the same profile inputs, initial state, and synthetic swap event for all three policies.</p>
          {benchmarkError && <p className="benchmark-error" role="alert">{benchmarkError}</p>}
          {benchmark && <div className="benchmark-episodes" aria-live="polite">
            {benchmark.episodes.map((episode) => <section className="benchmark-episode" key={episode.episode_id} aria-labelledby={`benchmark-${episode.episode_id}`}>
              <div className="benchmark-episode-heading">
                <div><p className="panel-eyebrow">{episode.episode_id} · {episode.intervals} × {episode.interval_minutes} MIN · SEED {episode.seed}</p><h3 id={`benchmark-${episode.episode_id}`}>{episode.description}</h3></div>
                <code title={episode.input_sha256}>INPUT SHA256 · {episode.input_sha256.slice(0, 16)}</code>
              </div>
              <div className="benchmark-policy-grid">
                {episode.policies.map((policy) => <article className="benchmark-policy" key={policy.id}>
                  <h4>Policy {policy.id}</h4>
                  <p>{policy.description}</p>
                  <dl className="benchmark-metrics">
                    <div><dt>AC imported</dt><dd>{energy(policy.metrics.imported_kwh)} kWh</dd></div>
                    <div><dt>AC exported</dt><dd>{energy(policy.metrics.exported_kwh)} kWh</dd></div>
                    <div><dt>Net energy margin</dt><dd>{brl.format(policy.metrics.net_energy_margin_brl)}</dd></div>
                    <div><dt>Swaps on time / total</dt><dd>{policy.metrics.swaps_on_time} / {policy.metrics.swaps_total}</dd></div>
                    <div><dt>Family X stock</dt><dd>{energy(policy.metrics.terminal_stock_kwh_by_family.X ?? 0)} kWh</dd></div>
                    <div><dt>Family Y stock</dt><dd>{energy(policy.metrics.terminal_stock_kwh_by_family.Y ?? 0)} kWh</dd></div>
                    <div><dt>Violations / vetoes</dt><dd>{policy.metrics.violations} / {policy.metrics.vetoes}</dd></div>
                    <div><dt>Fallback steps</dt><dd>{policy.metrics.fallback_steps}</dd></div>
                  </dl>
                  <details className="benchmark-audit"><summary>Stock target and accounting</summary>
                    <p>Fixed target · X {energy(policy.metrics.terminal_target_kwh_by_family.X ?? 0)} kWh · Y {energy(policy.metrics.terminal_target_kwh_by_family.Y ?? 0)} kWh · B ready-pack floors · X {energy(policy.metrics.fixed_stock_floor_kwh_by_family.X ?? 0)} kWh · Y {energy(policy.metrics.fixed_stock_floor_kwh_by_family.Y ?? 0)} kWh</p>
                    <p>Terminal target shortfall · X {energy(policy.metrics.terminal_target_shortfall_kwh_by_family.X ?? 0)} kWh · Y {energy(policy.metrics.terminal_target_shortfall_kwh_by_family.Y ?? 0)} kWh</p>
                    <p>B ready-pack floor violations · {policy.metrics.stock_floor_violations}</p>
                    <p>Dispatchable stock · X {energy(policy.metrics.terminal_dispatchable_kwh_by_family.X ?? 0)} kWh · Y {energy(policy.metrics.terminal_dispatchable_kwh_by_family.Y ?? 0)} kWh</p>
                    <p>Energy balance error · {policy.metrics.energy_balance_error_kwh.toExponential(2)} kWh</p>
                    <p>Validated intervals · {policy.metrics.validated_intervals} · planner failures · {policy.metrics.planner_failures}</p>
                  </details>
                </article>)}
              </div>
            </section>)}
            <p className="benchmark-caveat">{benchmark.comparison_note} All prices, stock values, limits, and results are synthetic.</p>
          </div>}
        </section>

        {run && <>
          <div className="work-grid">
            <div className="column-stack">
              <section className="panel" aria-labelledby="packs-title">
                <PanelHeading id="packs-title" eyebrow="STATION ASSETS" title="Pack inventory" suffix={<span className="count-chip">{run.packs.length} PACKS</span>} />
                <ul className="pack-grid">
                  {run.packs.map((pack) => <PackCard key={pack.id} pack={pack} reservations={run.reservations} />)}
                </ul>
                <p className="panel-footnote">Energy values are pack-side kWh. Residual limits are shown as configured; no state-of-charge is inferred.</p>
              </section>

              <section className="panel reservations-panel" aria-labelledby="reservations-title">
                <PanelHeading id="reservations-title" eyebrow="SERVICE COMMITMENTS" title="Reservations" suffix={<span className="count-chip">{run.reservations.length} ACTIVE</span>} />
                {run.reservations.length === 0 ? <p className="subtle-copy">No active reservations remain.</p> :
                  <ul className="reservation-list">{run.reservations.map((reservation) => <ReservationRow
                    key={reservation.id}
                    reservation={reservation}
                    canWithdraw={canWithdrawReservation(reservation, profile, cursor)}
                    busy={busy === 'withdrawal'}
                    disabled={runComplete || busy !== null || pendingCommand !== null || playback !== 'paused'}
                    onWithdraw={() => void runCommand(
                      'withdrawal',
                      (idempotencyKey) => withdrawReservation(
                        run.run_id, run.snapshot_version, reservation.id, idempotencyKey,
                      ),
                      `Future reservation ${reservation.id} withdrawn; the original trace entry remains.`,
                    )}
                  />)}</ul>}
              </section>

              <section className="panel swap-panel" aria-labelledby="swap-ledger-title" tabIndex={-1} ref={swapLedgerSectionRef}>
                <PanelHeading id="swap-ledger-title" eyebrow="SERVICE HISTORY" title="Swap ledger" suffix={<span className="count-chip">{run.swap_ledger.length} SWAPS</span>} />
                {run.swap_ledger.length === 0 ? <p className="subtle-copy">Completed swaps are recorded separately from energy margin.</p> :
                  <ol className="swap-list" aria-label="Completed synthetic swaps">{run.swap_ledger.map((swap) => <li className="swap-entry" key={`${swap.reservation_id}-${swap.version}`}>
                    <div><strong>{swap.reservation_id} · Family {swap.family}</strong><span>Version {swap.version} · {swap.virtual_time}</span></div>
                    <p>Delivered Pack {swap.delivered_pack_id} · {energy(swap.delivered_energy_kwh)} kWh</p>
                    <p>Returned Pack {swap.returned_pack_id} · {energy(swap.returned_energy_kwh)} kWh · quarantine pending inspection</p>
                  </li>)}</ol>}
              </section>
            </div>

            <div className="column-stack">
              <section className="panel control-panel" aria-labelledby="controls-title">
                <PanelHeading id="controls-title" eyebrow="TYPED ACTIONS" title="Dispatch controls" suffix={<span className="single-step-tag">15 MIN STEP</span>} />
                <div className="action-block">
                  <div className="action-icon reservation-icon" aria-hidden="true">+</div>
                  <div className="action-copy"><h3>Add the example reservation</h3><p>Family X · due 17:15 · 4.25 kWh minimum · ID swap-b</p></div>
                  <button className="button button-secondary" type="button" onClick={() => void runCommand('reservation', (idempotencyKey) => addExampleReservation(run.run_id, run.snapshot_version, idempotencyKey), 'Example X reservation added.')} disabled={runComplete || exampleReservationAdded || busy !== null || pendingCommand !== null}>
                    {busy === 'reservation' ? 'Adding…' : exampleReservationAdded ? 'Reservation added' : 'Add reservation'}
                  </button>
                </div>
                <div className="action-block">
                  <div className="action-icon reservation-icon" aria-hidden="true">↔</div>
                  <div className="action-copy"><h3>Complete a synthetic swap</h3><p>{swappableReservation && swappablePack ? `${swappableReservation.id} · Pack ${swappablePack.id} leaves stock; a distinct return enters quarantine with 1.50 kWh.` : 'No assigned compatible pack is ready before its reservation deadline.'}</p></div>
                  <button className="button button-secondary" type="button" onClick={() => { if (swappableReservation && swappablePack) void runCommand('swap', (idempotencyKey) => completeExampleSwap(run.run_id, run.snapshot_version, swappableReservation.id, swappablePack.id, idempotencyKey), `Swap ${swappableReservation.id} completed; the returned pack is quarantined for inspection.`) }} disabled={runComplete || !swappableReservation || !swappablePack || busy !== null || pendingCommand !== null}>
                    {busy === 'swap' ? 'Completing…' : 'Complete synthetic swap'}
                  </button>
                </div>
                <div className="action-block">
                  <div className={`action-icon ${unavailableC ? 'unavailable-icon' : 'availability-icon'}`} aria-hidden="true">C</div>
                  <div className="action-copy"><h3>Pack C availability</h3><p>{unavailableC ? 'Unavailable · export from C is blocked.' : 'Available · eligible for dispatch if constraints allow.'}</p></div>
                  <button className={`button ${unavailableC ? 'button-secondary' : 'button-warning'}`} type="button" onClick={() => void runCommand('availability', (idempotencyKey) => setPackAvailability(run.run_id, run.snapshot_version, unavailableC, idempotencyKey), unavailableC ? 'Pack C marked available.' : 'Pack C marked unavailable.')} disabled={runComplete || busy !== null || pendingCommand !== null}>
                    {busy === 'availability' ? 'Updating…' : unavailableC ? 'Mark available' : 'Mark unavailable'}
                  </button>
                </div>
                {!runComplete && <form className="site-export-limit-form" onSubmit={applySiteExportLimit} aria-label="Lower site export limit">
                  <div className="action-copy">
                    <h3>Site export limit</h3>
                    <p>Current maximum · <strong>{run.site_export_kw.toFixed(2)} kW</strong>. A lower limit invalidates earlier MPC candidates and decisions.</p>
                  </div>
                  <label>New maximum export (kW)
                    <input
                      aria-label="New maximum site export power (kW)"
                      type="number"
                      min="0"
                      max={run.site_export_kw}
                      step="any"
                      required
                      value={siteExportLimitInput}
                      onChange={(event) => setSiteExportLimitInput(event.target.value)}
                    />
                  </label>
                  <button className="button button-secondary" type="submit" disabled={busy !== null || pendingCommand !== null || playback !== 'paused'}>
                    {busy === 'export-limit' ? 'Lowering…' : 'Lower export limit'}
                  </button>
                </form>}
                {!runComplete && !run.telemetry_expired && <div className="action-block telemetry-expiry-control">
                  <div className="action-icon" aria-hidden="true">T</div>
                  <div className="action-copy"><h3>Synthetic telemetry status</h3><p>Record an explicit operator scenario event. No telemetry age threshold is assumed.</p></div>
                  <button className="button button-warning" type="button" onClick={markSyntheticTelemetryExpired} disabled={busy !== null || pendingCommand !== null || playback !== 'paused'} aria-label="Mark synthetic telemetry expired">
                    {busy === 'telemetry' ? 'Marking…' : 'Mark expired'}
                  </button>
                </div>}
                <div className="service-check" aria-live="polite">
                  <div className="service-check-icon" aria-hidden="true">{ledger ? ledger.service_feasible ? '✓' : '!' : '…'}</div>
                  <div><span className="service-label">SERVICE CHECK</span><strong>{ledger ? ledger.service_feasible ? 'Feasible for this step' : 'At risk' : 'Awaiting committed step'}</strong><p>{ledger ? 'Recorded by the deterministic dispatch result.' : 'The API records service feasibility when the step is committed.'}</p></div>
                  {ledger && <span className={`service-pill ${ledger.service_feasible ? 'service-good' : 'service-risk'}`}>{ledger.service_feasible ? 'PASS' : 'RISK'}</span>}
                </div>
              </section>

              <section className="panel result-panel" aria-labelledby="result-title">
                <PanelHeading id="result-title" eyebrow="EXECUTION RESULT" title="Step outcome" suffix={ledger ? <span className="count-chip">{ledger.mode.toUpperCase()}</span> : null} />
                {ledger ? <div className="result-content">
                  <div><span>AC import</span><strong>{energy(ledger.import_kwh)} <small>kWh</small></strong></div>
                  <div><span>AC export</span><strong>{energy(ledger.export_kwh)} <small>kWh</small></strong></div>
                  <div><span>Net margin</span><strong>{brl.format(ledger.margin_brl)}</strong></div>
                  <p>One deterministic 15-minute result. Values are synthetic and uncalibrated.</p>
                </div> : <p className="subtle-copy">The committed ledger will appear here after the step completes.</p>}
              </section>
            </div>
          </div>

          <section className="panel ledger-panel" aria-labelledby="ledger-title">
            <PanelHeading id="ledger-title" eyebrow="COMMITTED STEPS" title="Dispatch ledger" suffix={<span className="count-chip">{run.ledger.length} / {run.replay_intervals} INTERVALS</span>} />
            {run.ledger.length === 0 ? <p className="subtle-copy">Each committed interval will be recorded here with its synthetic tariff, AC energy, and margin.</p> :
              <ol className="ledger-list" aria-label="Committed replay intervals">
                {run.ledger.map((entry, index) => {
                  const entryCursor = entry.cursor ?? index
                  const entryTime = new Date(entry.virtual_time ?? Date.parse(profile?.start_at ?? '') + entryCursor * (profile?.interval_minutes ?? 15) * 60_000)
                  return <li className="ledger-entry" key={`${entryCursor}-${entry.version}`}>
                    <div className="ledger-entry-heading"><strong>Interval {entryCursor + 1} · {entry.mode}</strong><time dateTime={entryTime.toISOString()}>{formatScenarioTime(entryTime, 'UTC')} UTC</time></div>
                    <div className="ledger-fields">
                      <LedgerField label="Buy tariff" value={entry.buy_price_brl_per_kwh === undefined ? '—' : tariff(entry.buy_price_brl_per_kwh)} unit="R$/kWh" />
                      <LedgerField label="Sell tariff" value={entry.sell_price_brl_per_kwh === undefined ? '—' : tariff(entry.sell_price_brl_per_kwh)} unit="R$/kWh" />
                      <LedgerField label="AC import" value={energy(entry.import_kwh)} unit="kWh" />
                      <LedgerField label="AC export" value={energy(entry.export_kwh)} unit="kWh" />
                      <LedgerField label="Margin" value={brl.format(entry.margin_brl)} unit="BRL" />
                    </div>
                  </li>
                })}
              </ol>}
          </section>

          <section className="panel trace-panel" aria-labelledby="trace-title">
            <div className="trace-heading">
              <PanelHeading id="trace-title" eyebrow="AUDIT TRAIL" title="Run trace" suffix={<span className="count-chip">{trace.length} EVENTS</span>} />
              <div className="export-actions" role="group" aria-label="Download run report">
                <button className="button button-secondary export-button" type="button" onClick={() => void downloadReport('json')} disabled={busy !== null}>
                  <span aria-hidden="true">↓</span>{busy === 'report' ? 'Preparing…' : 'Export report JSON'}
                </button>
                <button className="button button-secondary export-button" type="button" onClick={() => void downloadReport('csv')} disabled={busy !== null}>
                  <span aria-hidden="true">↓</span>{busy === 'report' ? 'Preparing…' : 'Export report CSV'}
                </button>
              </div>
            </div>
            {trace.length === 0 ? <p className="subtle-copy">Trace events will appear as the API records this run.</p> :
              <ol className="trace-list">{trace.map((item) => <li className="trace-item" key={item.seq}>
                <span className="trace-seq">{String(item.seq).padStart(2, '0')}</span>
                <div className="trace-item-body"><div className="trace-item-top"><strong>{item.type.replaceAll('.', ' ')}</strong><time dateTime={item.at}>{new Date(item.at).toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit', second: '2-digit' })}</time></div>
                  <p>{traceSummary(item)}</p><span className="trace-version">SNAPSHOT V{item.snapshot_version}</span>
                </div>
              </li>)}</ol>}
          </section>
        </>}
      </main>

      <footer className="footer">
        <span><span className="footer-dot" />LOCAL API · PERSISTED RUNS</span>
        <span>ILLUSTRATIVE VALUES · NO LIVE CONTROL</span>
      </footer>
    </div>
  )
}

function Metric({ label, value, unit, accent }: { label: string; value: string; unit: string; accent: string }) {
  return <article className={`metric-card metric-${accent}`}>
    <span className="metric-label">{label}</span>
    <div className="metric-value">{value}<small>{unit}</small></div>
    <span className="metric-note">{value === '—' ? 'Run required' : 'Current run total'}</span>
  </article>
}

function MpcPlanPreview({ candidate, decision, decisionRunId, currentRunId, currentVersion, stale }: {
  candidate: MpcCandidateSet
  decision: DecisionAgentResponse | null
  decisionRunId: string | null
  currentRunId: string
  currentVersion: number
  stale: boolean
}) {
  if (stale) return <section className="mpc-preview mpc-preview-stale" aria-label="MPC plan preview">
    <p className="mpc-stale-note" role="status">This preview is from version {candidate.snapshot_version}; the run is now at a newer version. Replan before committing.</p>
  </section>
  if (!isValidCandidateSet(candidate, currentVersion)) return null
  const validDecision = isValidDecision(decision, decisionRunId, currentRunId, currentVersion, candidate)
  const quoted = validDecision && decision?.status !== 'ABSTAIN'
    ? candidate.candidates.find((item) => item.candidate_id === decision?.candidate_id) : null
  const option = quoted ?? (candidate.candidates.length === 1 ? candidate.candidates[0] : null)
  if (!option) return null
  const selectedByQuote = Boolean(quoted)
  const action = option.plan.action
  const mode = action.import_kw > 0 ? 'Import' : action.export_kw > 0 ? 'Export' : 'Hold'
  const flowKwh = Math.max(action.import_kw, action.export_kw) * 0.25
  const activePacks = action.packs.filter((pack) => pack.charge_kw > 0 || pack.discharge_kw > 0)
  return <section className={`mpc-preview ${stale ? 'mpc-preview-stale' : ''}`} aria-label="MPC plan preview">
    <p className="mpc-profile">{selectedByQuote ? 'Quoted candidate' : 'Only one distinct first action was available'} · {option.criterion_label} · same persisted snapshot.</p>
    <article className="mpc-candidate-option">
      <div className="mpc-candidate-heading"><strong>{option.criterion_label}</strong><span>{option.criterion_id}</span></div>
      <p>{option.rationale}</p>
      <div className="mpc-economics">
        <div className="mpc-first-action"><span>First action · 15 minutes</span><strong>{brl.format(option.plan.action_economics.net_margin_brl)}</strong><small>{mode} · {flowKwh.toFixed(2)} kWh AC</small></div>
        <div className="mpc-horizon"><span>Projected horizon · 32 intervals / 8 hours</span><strong>{brl.format(option.plan.horizon_economics.net_margin_brl)}</strong><small>Projection only · not written to the ledger</small></div>
      </div>
      <div className="mpc-action-detail"><strong>First action by pack</strong>
        {activePacks.length ? <ul>{activePacks.map((pack) => <li key={pack.pack_id}>Pack {pack.pack_id}: {pack.charge_kw > 0 ? `charge ${pack.charge_kw.toFixed(2)} kW` : `export ${pack.discharge_kw.toFixed(2)} kW`}</li>)}</ul> : <p>All packs hold for this interval.</p>}
      </div>
    </article>
    <p className="mpc-profile">{candidate.profile_version} · the one-step control applies only this first action.</p>
  </section>
}

function TariffChart({ profile, cursor, overrides }: {
  profile: TariffProfile
  cursor: number
  overrides: NonNullable<RunSnapshot['tariff_overrides']>
}) {
  const intervals = profile.replay_intervals
  const buy = profile.buy_prices_brl_per_kwh.slice(0, intervals).map((value, index) =>
    overrides[String(index)]?.buy_price_brl_per_kwh ?? value,
  )
  const sell = profile.sell_prices_brl_per_kwh.slice(0, intervals).map((value, index) =>
    overrides[String(index)]?.sell_price_brl_per_kwh ?? value,
  )
  const prices = [...buy, ...sell]
  const minimum = Math.min(...prices)
  const maximum = Math.max(...prices)
  const range = Math.max(maximum - minimum, 0.1)
  const left = 58
  const top = 20
  const width = 638
  const height = 168
  const x = (index: number) => left + (index / intervals) * width
  const y = (price: number) => top + ((maximum - price) / range) * height
  const path = (values: number[]) => values.map((value, index) => `${index === 0 ? 'M' : 'L'} ${x(index).toFixed(1)} ${y(value).toFixed(1)}`).join(' ')
  const current = Math.min(Math.max(cursor, 0), intervals)
  const ticks = [0, 1, 2, 3].map((tick) => minimum + range * tick / 3)

  return <section className="panel tariff-panel" aria-labelledby="tariff-title">
    <PanelHeading id="tariff-title" eyebrow="SCENARIO PROFILE" title="Synthetic tariffs · 24 hours" suffix={<span className="count-chip">{profile.version}</span>} />
    <div className="chart-legend" aria-label="Tariff series">
      <span><i className="legend-buy" />Buy · R$/kWh</span>
      <span><i className="legend-sell" />Sell · R$/kWh</span>
      <span><i className="legend-cursor" />Current cursor</span>
    </div>
    <figure className="tariff-figure">
      <svg viewBox="0 0 720 232" role="img" aria-labelledby="tariff-chart-title tariff-chart-description">
        <title id="tariff-chart-title">Buy and sell tariffs for the 24-hour replay</title>
        <desc id="tariff-chart-description">Synthetic Brazilian real per kilowatt-hour tariffs from scenario profile {profile.version}, including corrected future estimates. The vertical line marks cursor {current} of {intervals}.</desc>
        <g aria-hidden="true">
          {ticks.map((value, index) => <g key={index}>
            <line x1={left} x2={left + width} y1={y(value)} y2={y(value)} className="chart-gridline" />
            <text x={left - 9} y={y(value) + 4} textAnchor="end" className="chart-axis-label">{tariff(value)}</text>
          </g>)}
          <path d={path(buy)} className="chart-line chart-buy" />
          <path d={path(sell)} className="chart-line chart-sell" />
          <line x1={x(current)} x2={x(current)} y1={top - 4} y2={top + height + 8} className="chart-cursor-line" />
          {current < intervals && <>
            <circle cx={x(current)} cy={y(buy[current])} r="4.5" className="chart-dot chart-dot-buy" />
            <circle cx={x(current)} cy={y(sell[current])} r="4.5" className="chart-dot chart-dot-sell" />
          </>}
          {[0, 24, 48, 72, 96].map((step, index) => <text key={step} x={x(step)} y={top + height + 28} textAnchor={index === 0 ? 'start' : index === 4 ? 'end' : 'middle'} className="chart-axis-label">+{index * 6} h</text>)}
        </g>
      </svg>
      <figcaption>Hours are elapsed from the scenario start. The 96 replay prices come from the scenario API; 31 additional values support MPC planning only. Corrected future estimates stay out of the ledger until their interval is committed.</figcaption>
    </figure>
  </section>
}

function LedgerField({ label, value, unit }: { label: string; value: string; unit: string }) {
  return <div className="ledger-field"><span>{label}</span><strong>{value}</strong><small>{unit}</small></div>
}

function PanelHeading({ id, eyebrow, title, suffix }: { id: string; eyebrow: string; title: string; suffix: ReactNode }) {
  return <div className="panel-heading"><div><p className="panel-eyebrow">{eyebrow}</p><h2 id={id}>{title}</h2></div>{suffix}</div>
}

function PackCard({ pack, reservations }: { pack: Pack; reservations: Reservation[] }) {
  const reservation = reservations.find((item) => item.pack_id === pack.id)
  return <li className={`pack-card ${pack.quarantined ? 'pack-card-quarantined' : pack.available ? '' : 'pack-card-unavailable'}`}>
    <div className="pack-card-top"><span className="pack-id">{pack.id}</span><span className={`availability-label ${pack.available ? 'available' : 'unavailable'}`}><span className="availability-dot" />{pack.quarantined ? 'Quarantine' : pack.available ? 'Available' : 'Unavailable'}</span></div>
    <p className="pack-family">FAMILY <strong>{pack.family}</strong></p>
    <dl className="pack-details">
      <div><dt>Pack energy</dt><dd>{energy(pack.energy_kwh)} <small>kWh</small></dd></div>
      <div><dt>Residual floor</dt><dd>{energy(pack.min_residual_kwh)} <small>kWh</small></dd></div>
      <div><dt>Export limit</dt><dd>{energy(pack.max_export_kw)} <small>kW</small></dd></div>
    </dl>
    <p className={`pack-reserve ${reservation ? 'pack-reserved' : pack.quarantined ? 'pack-quarantined' : ''}`}>{reservation ? `Reserved · ${reservation.id}` : pack.quarantined ? 'Pending inspection · not dispatchable' : 'No active reservation'}</p>
  </li>
}

function ReservationRow({ reservation, canWithdraw, busy, disabled, onWithdraw }: {
  reservation: Reservation
  canWithdraw: boolean
  busy: boolean
  disabled: boolean
  onWithdraw: () => void
}) {
  return <li className="reservation-row">
    <span className="reservation-symbol" aria-hidden="true">R</span>
    <div className="reservation-main"><strong>{reservation.id}</strong><span>Family {reservation.family} · due {reservation.due_at}</span></div>
    <div className="reservation-energy"><strong>{energy(reservation.min_energy_kwh)} kWh</strong><span>minimum</span></div>
    <span className="reservation-pack">{reservation.pack_id ? `Pack ${reservation.pack_id}` : 'Unassigned'}</span>
    <button className="button button-quiet reservation-withdraw" type="button"
      aria-label={`Withdraw future reservation ${reservation.id}`}
      onClick={onWithdraw} disabled={disabled || !canWithdraw}>
      {busy ? 'Withdrawing…' : 'Withdraw future reservation'}
    </button>
  </li>
}

export default App
