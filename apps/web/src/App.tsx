import { useEffect, useState, type ReactNode } from 'react'
import {
  addExampleReservation,
  advanceStep,
  ApiFailure,
  createRun,
  getReport,
  getRun,
  getScenarios,
  getTrace,
  planMpc,
  setPackAvailability,
} from './api'
import type { MpcCandidate, Pack, Reservation, RunSnapshot, Scenario, TraceEvent } from './types'

const brl = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'BRL' })
const energy = (value: number) => value.toFixed(2)

function friendlyError(error: ApiFailure) {
  if (error.code === 'api_unreachable') return 'The local API is not reachable. Start it on 127.0.0.1:8000 and try again.'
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
  if (item.type === 'pack.availability_changed') {
    const payload = (details.payload ?? {}) as Record<string, unknown>
    return `Pack ${String(payload.pack_id)} marked ${payload.available === false ? 'unavailable' : 'available'}.`
  }
  if (item.type === 'step.committed') {
    const virtualTime = details.virtual_time ? `${String(details.virtual_time)} · ` : ''
    return `${virtualTime}${String(details.mode)} · ${energy(Number(details.import_kwh ?? 0))} kWh imported · ${energy(Number(details.export_kwh ?? 0))} kWh exported · ${brl.format(Number(details.margin_brl ?? 0))} margin.`
  }
  return item.type
}

function App() {
  const [scenarios, setScenarios] = useState<Scenario[]>([])
  const [loadingScenarios, setLoadingScenarios] = useState(true)
  const [scenarioError, setScenarioError] = useState<ApiFailure | null>(null)
  const [runId, setRunId] = useState<string | null>(null)
  const [run, setRun] = useState<RunSnapshot | null>(null)
  const [mpcCandidate, setMpcCandidate] = useState<MpcCandidate | null>(null)
  const [trace, setTrace] = useState<TraceEvent[]>([])
  const [busy, setBusy] = useState<'start' | 'reservation' | 'availability' | 'step' | 'plan' | 'refresh' | 'report' | null>(null)
  const [failure, setFailure] = useState<ApiFailure | null>(null)
  const [notice, setNotice] = useState('')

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
    const [snapshot, tracePage] = await Promise.all([getRun(id), getTrace(id)])
    setRun(snapshot)
    setTrace(tracePage.items)
    if (snapshot.status === 'completed' || snapshot.status === 'committed') setMpcCandidate(null)
    return snapshot
  }

  async function startRun() {
    const scenario = scenarios[0]
    if (!scenario) return
    setBusy('start')
    setFailure(null)
    setNotice('')
    setMpcCandidate(null)
    try {
      const created = await createRun(scenario)
      setRunId(created.run_id)
      await syncRun(created.run_id)
      setNotice('Run created and stored by the local API.')
    } catch (error) {
      setFailure(error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'Could not start this run.'))
    } finally {
      setBusy(null)
    }
  }

  async function runCommand(kind: 'reservation' | 'availability' | 'step', action: () => Promise<unknown>, success: string) {
    if (!run) return
    setBusy(kind)
    setFailure(null)
    setNotice('')
    try {
      await action()
      setMpcCandidate(null)
      await syncRun(run.run_id)
      setNotice(success)
    } catch (error) {
      const apiError = error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'The action could not be completed.')
      setFailure(apiError)
      if (apiError.code === 'stale_candidate') setMpcCandidate(null)
      if (['version_conflict', 'already_committed', 'idempotency_conflict', 'stale_candidate'].includes(apiError.code)) {
        try {
          await syncRun(run.run_id)
        } catch {
          // Keep the conflict message visible if the follow-up refresh also fails.
        }
      }
    } finally {
      setBusy(null)
    }
  }

  async function planRun() {
    if (!run || runComplete) return
    setBusy('plan')
    setFailure(null)
    setNotice('')
    try {
      const candidate = await planMpc(run.run_id)
      const latest = await syncRun(run.run_id)
      if (latest.snapshot_version !== candidate.snapshot_version || latest.status === 'completed' || latest.status === 'committed') {
        throw new ApiFailure(409, 'stale_candidate', 'The run changed while the MPC plan was being prepared. Replan for the latest snapshot.')
      }
      setMpcCandidate(candidate)
      setNotice('MPC preview ready for 32 synthetic intervals. Only its first 15-minute action can be committed.')
    } catch (error) {
      const apiError = error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'Could not plan this run.')
      setMpcCandidate(null)
      setFailure(apiError)
      if (apiError.status === 409) {
        try {
          await syncRun(run.run_id)
        } catch {
          // Keep the planning conflict visible if the follow-up refresh also fails.
        }
      }
    } finally {
      setBusy(null)
    }
  }

  async function refreshRun() {
    if (!runId) return
    setBusy('refresh')
    try {
      await syncRun(runId)
      setFailure(null)
      setNotice('Run state refreshed from the local API.')
    } catch (error) {
      setFailure(error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'Could not refresh this run.'))
    } finally {
      setBusy(null)
    }
  }

  async function downloadReport() {
    if (!run) return
    setBusy('report')
    setFailure(null)
    try {
      const report = await getReport(run.run_id)
      const url = URL.createObjectURL(new Blob([JSON.stringify(report, null, 2)], { type: 'application/json' }))
      const link = document.createElement('a')
      link.href = url
      link.download = `swapgrid-report-${run.run_id.slice(0, 8)}.json`
      document.body.append(link)
      link.click()
      link.remove()
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
      setNotice('JSON report downloaded.')
    } catch (error) {
      setFailure(error instanceof ApiFailure ? error : new ApiFailure(0, 'unknown', 'Could not export this report.'))
    } finally {
      setBusy(null)
    }
  }

  const runComplete = run?.status === 'completed' || run?.status === 'committed'
  const ledger = run ? run.ledger[run.ledger.length - 1] : undefined
  const unavailableC = run?.packs.find((pack) => pack.id === 'C')?.available === false
  const exampleReservationAdded = run?.reservations.some((reservation) => reservation.id === 'swap-b') === true
  const executionStrategy = mpcCandidate?.strategy ?? run?.strategy ?? 'deterministic-baseline'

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
            <p className="intro-copy">Review pack readiness, apply the supported events, then commit one auditable 15-minute step.</p>
          </div>
          <div className="intro-actions">
            {(!run || runComplete) && scenarios.length > 0 && (
              <button className="button button-primary" type="button" onClick={() => void startRun()} disabled={busy !== null || loadingScenarios}>
                <span className="button-symbol" aria-hidden="true">{run ? '↻' : '▶'}</span>
                {busy === 'start' ? 'Starting run…' : run ? 'Start a new run' : 'Run the grid squeeze'}
              </button>
            )}
            {run && <button className="button button-quiet" type="button" onClick={() => void refreshRun()} disabled={busy !== null}>
              {busy === 'refresh' ? 'Refreshing…' : 'Refresh state'}
            </button>}
          </div>
        </section>

        <div className="run-strip" aria-live="polite">
          <div className="run-state">
            <span className={`state-light ${run ? runComplete ? 'state-complete' : 'state-open' : loadingScenarios ? 'state-loading' : 'state-ready'}`} />
            <span className="run-state-label">{loadingScenarios ? 'Connecting to local API' : run ? runComplete ? 'Run complete' : 'Run active' : scenarioError ? 'API unavailable' : 'Ready to run'}</span>
            {run && <span className="version-label">VERSION {run.snapshot_version}</span>}
          </div>
          {run && <span className="strategy-label">{executionStrategy}</span>}
          <span className="run-scope">24 HOUR REPLAY <span>·</span> 96 STEPS <span>·</span> SYNTHETIC DATA</span>
        </div>

        {scenarioError && !run && <section className="notice notice-error" role="alert">
          <div><strong>Could not connect to the scenario API</strong><p>{friendlyError(scenarioError)}</p></div>
          <button className="button button-quiet" type="button" onClick={() => { setLoadingScenarios(true); void loadScenarios() }} disabled={loadingScenarios}>Retry connection</button>
        </section>}

        {failure && <section className={`notice ${failure.code === 'version_conflict' || failure.code === 'stale_candidate' ? 'notice-conflict' : 'notice-error'}`} role="alert">
          <div><strong>{failure.code === 'stale_candidate' ? 'MPC preview is stale' : failure.code === 'version_conflict' ? 'Run version conflict' : failure.code === 'already_committed' ? 'Replay complete' : 'Action needs attention'}</strong>
            <p>{friendlyError(failure)}{failure.correlation_id && <span className="correlation"> Request {failure.correlation_id}</span>}</p>
          </div>
          {failure.code === 'stale_candidate' && run && !runComplete ?
            <button className="button button-secondary" type="button" onClick={() => void planRun()} disabled={busy !== null}>{busy === 'plan' ? 'Planning…' : 'Replan MPC'}</button> :
            runId && <button className="button button-quiet" type="button" onClick={() => void refreshRun()} disabled={busy !== null}>Refresh state</button>}
        </section>}

        {notice && <p className="success-message" role="status">{notice}</p>}

        <section className="metrics-grid" aria-label="Run metrics">
          <Metric label="AC imported" value={run ? energy(run.metrics.import_kwh) : '—'} unit="kWh" accent="blue" />
          <Metric label="AC exported" value={run ? energy(run.metrics.export_kwh) : '—'} unit="kWh" accent="teal" />
          <Metric label="Energy margin" value={run ? brl.format(run.metrics.margin_brl) : '—'} unit="BRL" accent="gold" />
        </section>

        {loadingScenarios && !run && <section className="empty-panel" aria-busy="true"><span className="loading-mark" aria-hidden="true" /><p>Loading the Appendix A scenario…</p></section>}

        {!loadingScenarios && !run && !scenarioError && <section className="empty-panel">
          <span className="empty-icon" aria-hidden="true">01</span>
          <div><h2>No run is active</h2><p>{scenarios.length ? scenarios[0].summary : 'No scenarios are available from the local API.'}</p></div>
          <span className="empty-callout">Start a run to inspect packs and reservations.</span>
        </section>}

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
                {run.reservations.length === 0 ? <p className="subtle-copy">No reservations are recorded for this run.</p> :
                  <ul className="reservation-list">{run.reservations.map((reservation) => <ReservationRow key={reservation.id} reservation={reservation} />)}</ul>}
              </section>
            </div>

            <div className="column-stack">
              <section className="panel control-panel" aria-labelledby="controls-title">
                <PanelHeading id="controls-title" eyebrow="TYPED ACTIONS" title="Dispatch controls" suffix={<span className="single-step-tag">15 MIN STEP</span>} />
                <div className="action-block">
                  <div className="action-icon reservation-icon" aria-hidden="true">+</div>
                  <div className="action-copy"><h3>Add the example reservation</h3><p>Family X · due 17:15 · 4.25 kWh minimum · ID swap-b</p></div>
                  <button className="button button-secondary" type="button" onClick={() => void runCommand('reservation', () => addExampleReservation(run.run_id, run.snapshot_version), 'Example X reservation added.')} disabled={runComplete || exampleReservationAdded || busy !== null}>
                    {busy === 'reservation' ? 'Adding…' : exampleReservationAdded ? 'Reservation added' : 'Add reservation'}
                  </button>
                </div>
                <div className="action-block">
                  <div className={`action-icon ${unavailableC ? 'unavailable-icon' : 'availability-icon'}`} aria-hidden="true">C</div>
                  <div className="action-copy"><h3>Pack C availability</h3><p>{unavailableC ? 'Unavailable · export from C is blocked.' : 'Available · eligible for dispatch if constraints allow.'}</p></div>
                  <button className={`button ${unavailableC ? 'button-secondary' : 'button-warning'}`} type="button" onClick={() => void runCommand('availability', () => setPackAvailability(run.run_id, run.snapshot_version, unavailableC), unavailableC ? 'Pack C marked available.' : 'Pack C marked unavailable.')} disabled={runComplete || busy !== null}>
                    {busy === 'availability' ? 'Updating…' : unavailableC ? 'Mark available' : 'Mark unavailable'}
                  </button>
                </div>
                {!runComplete && <section className="mpc-planning" aria-labelledby="mpc-title">
                  <div className="mpc-planning-heading">
                    <div><h3 id="mpc-title">Deterministic MPC preview</h3><p>Evaluate 32 known synthetic 15-minute intervals (8 hours).</p></div>
                    <button className="button button-secondary" type="button" onClick={() => void planRun()} disabled={busy !== null}>
                      {busy === 'plan' ? 'Planning…' : mpcCandidate ? 'Replan MPC' : 'Plan MPC'}
                    </button>
                  </div>
                  <p className="mpc-limit-note">Each commit applies only the first 15-minute action; the next plan uses the updated state.</p>
                  {mpcCandidate && <MpcPlanPreview candidate={mpcCandidate} stale={mpcCandidate.snapshot_version !== run.snapshot_version} />}
                </section>}
                <div className="service-check" aria-live="polite">
                  <div className="service-check-icon" aria-hidden="true">{ledger ? ledger.service_feasible ? '✓' : '!' : '…'}</div>
                  <div><span className="service-label">SERVICE CHECK</span><strong>{ledger ? ledger.service_feasible ? 'Feasible for this step' : 'At risk' : 'Awaiting committed step'}</strong><p>{ledger ? 'Recorded by the deterministic dispatch result.' : 'The API records service feasibility when the step is committed.'}</p></div>
                  {ledger && <span className={`service-pill ${ledger.service_feasible ? 'service-good' : 'service-risk'}`}>{ledger.service_feasible ? 'PASS' : 'RISK'}</span>}
                </div>
                <div className="commit-row">
                  <div><span className="service-label">COMMIT</span><p>{runComplete ? 'The replay has completed all 96 intervals.' : mpcCandidate ? 'Commit the MPC preview’s first action only.' : 'Commit one deterministic-baseline step.'}</p></div>
                  <button className="button button-primary commit-button" type="button" onClick={() => void runCommand('step', () => advanceStep(run.run_id, run.snapshot_version, mpcCandidate?.candidate_id), 'One 15-minute step committed to the ledger.')} disabled={runComplete || busy !== null}>
                    {busy === 'step' ? 'Committing…' : runComplete ? 'Replay complete' : mpcCandidate ? 'Commit MPC first action' : 'Commit baseline step'}
                  </button>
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

          <section className="panel trace-panel" aria-labelledby="trace-title">
            <div className="trace-heading">
              <PanelHeading id="trace-title" eyebrow="AUDIT TRAIL" title="Run trace" suffix={<span className="count-chip">{trace.length} EVENTS</span>} />
              <button className="button button-secondary export-button" type="button" onClick={() => void downloadReport()} disabled={busy !== null}>
                <span aria-hidden="true">↓</span>{busy === 'report' ? 'Preparing…' : 'Export report JSON'}
              </button>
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
        <span><span className="footer-dot" />LOCAL API · SQLITE-BACKED RUNS</span>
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

function MpcPlanPreview({ candidate, stale }: { candidate: MpcCandidate; stale: boolean }) {
  const action = candidate.plan.action
  const mode = action.import_kw > 0 ? 'Import' : action.export_kw > 0 ? 'Export' : 'Hold'
  const flowKwh = Math.max(action.import_kw, action.export_kw) * 0.25
  const activePacks = action.packs.filter((pack) => pack.charge_kw > 0 || pack.discharge_kw > 0)
  return <section className={`mpc-preview ${stale ? 'mpc-preview-stale' : ''}`} aria-label="MPC plan preview">
    {stale && <p className="mpc-stale-note" role="status">This preview is from version {candidate.snapshot_version}; the run is now at a newer version. Replan before committing.</p>}
    <div className="mpc-economics">
      <div className="mpc-first-action"><span>First action · 15 minutes</span><strong>{brl.format(candidate.plan.action_economics.net_margin_brl)}</strong><small>{mode} · {flowKwh.toFixed(2)} kWh AC</small></div>
      <div className="mpc-horizon"><span>Projected horizon · 32 intervals / 8 hours</span><strong>{brl.format(candidate.plan.horizon_economics.net_margin_brl)}</strong><small>Projection only · not written to the ledger</small></div>
    </div>
    <div className="mpc-action-detail"><strong>First action by pack</strong>
      {activePacks.length ? <ul>{activePacks.map((pack) => <li key={pack.pack_id}>Pack {pack.pack_id}: {pack.charge_kw > 0 ? `charge ${pack.charge_kw.toFixed(2)} kW` : `export ${pack.discharge_kw.toFixed(2)} kW`}</li>)}</ul> : <p>All packs hold for this interval.</p>}
    </div>
    <p className="mpc-profile">{candidate.profile_version} · commit applies only this first action.</p>
  </section>
}

function PanelHeading({ id, eyebrow, title, suffix }: { id: string; eyebrow: string; title: string; suffix: ReactNode }) {
  return <div className="panel-heading"><div><p className="panel-eyebrow">{eyebrow}</p><h2 id={id}>{title}</h2></div>{suffix}</div>
}

function PackCard({ pack, reservations }: { pack: Pack; reservations: Reservation[] }) {
  const reservation = reservations.find((item) => item.pack_id === pack.id)
  return <li className={`pack-card ${pack.available ? '' : 'pack-card-unavailable'}`}>
    <div className="pack-card-top"><span className="pack-id">{pack.id}</span><span className={`availability-label ${pack.available ? 'available' : 'unavailable'}`}><span className="availability-dot" />{pack.available ? 'Available' : 'Unavailable'}</span></div>
    <p className="pack-family">FAMILY <strong>{pack.family}</strong></p>
    <dl className="pack-details">
      <div><dt>Pack energy</dt><dd>{energy(pack.energy_kwh)} <small>kWh</small></dd></div>
      <div><dt>Residual floor</dt><dd>{energy(pack.min_residual_kwh)} <small>kWh</small></dd></div>
      <div><dt>Export limit</dt><dd>{energy(pack.max_export_kw)} <small>kW</small></dd></div>
    </dl>
    <p className={`pack-reserve ${reservation ? 'pack-reserved' : ''}`}>{reservation ? `Reserved · ${reservation.id}` : 'No active reservation'}</p>
  </li>
}

function ReservationRow({ reservation }: { reservation: Reservation }) {
  return <li className="reservation-row">
    <span className="reservation-symbol" aria-hidden="true">R</span>
    <div className="reservation-main"><strong>{reservation.id}</strong><span>Family {reservation.family} · due {reservation.due_at}</span></div>
    <div className="reservation-energy"><strong>{energy(reservation.min_energy_kwh)} kWh</strong><span>minimum</span></div>
    <span className="reservation-pack">{reservation.pack_id ? `Pack ${reservation.pack_id}` : 'Unassigned'}</span>
  </li>
}

export default App
