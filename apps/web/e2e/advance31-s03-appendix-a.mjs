import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium } from 'playwright-core'

const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const repoDir = path.resolve(webDir, '..', '..')
const evidenceDir = path.resolve(
  process.env.SWAPGRID_E2E_EVIDENCE_DIR
    ?? path.join(repoDir, 'docs', 'validation', 'advance31-s03-e2e'),
)
const browserCandidates = [
  process.env.SWAPGRID_BROWSER_PATH,
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
].filter(Boolean)
const browserPath = browserCandidates.find((candidate) => existsSync(candidate))
assert.ok(browserPath, 'Set SWAPGRID_BROWSER_PATH to an installed Edge or Chrome executable.')

const isolatedEnvironment = {
  PATH: process.env.PATH ?? process.env.Path ?? '',
  SystemRoot: process.env.SystemRoot ?? process.env.SYSTEMROOT ?? '',
  WINDIR: process.env.WINDIR ?? process.env.SystemRoot ?? '',
  TEMP: process.env.TEMP ?? os.tmpdir(),
  TMP: process.env.TMP ?? os.tmpdir(),
  PATHEXT: process.env.PATHEXT ?? '.COM;.EXE;.BAT;.CMD',
  COMSPEC: process.env.COMSPEC ?? '',
  APP_PROFILE: 'sqlite',
  PYTHONUTF8: '1',
  LIVE_PROVIDER_OPT_IN: 'false',
  LIVE_PROVIDERS_ENABLED: 'false',
}
const vitePath = path.join(webDir, 'node_modules', 'vite', 'bin', 'vite.js')
assert.ok(existsSync(vitePath), 'Install the existing apps/web dependencies before running this E2E.')
mkdirSync(evidenceDir, { recursive: true })
const temporaryRoot = mkdtempSync(path.join(os.tmpdir(), 'swapgrid-advance31-s03-'))
const databasePath = path.join(temporaryRoot, 'runs.sqlite3')

async function freePort() {
  const server = net.createServer()
  await new Promise((resolve, reject) => {
    server.once('error', reject)
    server.listen(0, '127.0.0.1', resolve)
  })
  const address = server.address()
  assert.ok(address && typeof address === 'object')
  await new Promise((resolve, reject) => server.close((error) => error ? reject(error) : resolve()))
  return address.port
}

async function portIsOpen(port) {
  return new Promise((resolve) => {
    const socket = net.createConnection({ host: '127.0.0.1', port })
    socket.once('connect', () => { socket.destroy(); resolve(true) })
    socket.once('error', () => resolve(false))
  })
}

async function waitForHttp(url, children) {
  let lastError = 'not ready'
  for (let attempt = 0; attempt < 100; attempt += 1) {
    for (const child of children) {
      if (child.exitCode !== null) {
        throw new Error(`Temporary service exited early (${child.exitCode}): ${child.taskName}`)
      }
    }
    try {
      const response = await fetch(url)
      if (response.ok) return response
      lastError = `HTTP ${response.status}`
    } catch (error) {
      lastError = error instanceof Error ? error.message : String(error)
    }
    await new Promise((resolve) => setTimeout(resolve, 150))
  }
  throw new Error(`Local endpoint did not become ready: ${url} (${lastError})`)
}

function launch(taskName, command, args, options) {
  const child = spawn(command, args, { ...options, stdio: ['ignore', 'pipe', 'pipe'] })
  child.taskName = taskName
  child.recentOutput = ''
  for (const stream of [child.stdout, child.stderr]) {
    stream.on('data', (chunk) => {
      child.recentOutput = `${child.recentOutput}${chunk.toString()}`.slice(-6000)
    })
  }
  return child
}

async function stopChild(child) {
  if (child.exitCode !== null || child.signalCode !== null) return
  const exited = new Promise((resolve) => child.once('exit', resolve))
  child.kill()
  await Promise.race([exited, new Promise((resolve) => setTimeout(resolve, 5000))])
}

async function focusWithKeyboard(page, locator) {
  await page.evaluate(() => {
    if (document.activeElement instanceof HTMLElement) document.activeElement.blur()
  })
  for (let index = 0; index < 220; index += 1) {
    await page.keyboard.press('Tab')
    if (await locator.evaluate((element) => element === document.activeElement)) {
      return locator.evaluate((element) => ({
        visible: element.matches(':focus-visible'),
        outlineStyle: getComputedStyle(element).outlineStyle,
        outlineWidth: getComputedStyle(element).outlineWidth,
        outlineColor: getComputedStyle(element).outlineColor,
      }))
    }
  }
  throw new Error('The target control was not reachable with Tab.')
}

async function measureOverflow(page) {
  return page.evaluate(() => ({
    viewport: { width: innerWidth, height: innerHeight },
    documentClientWidth: document.documentElement.clientWidth,
    documentScrollWidth: document.documentElement.scrollWidth,
    bodyClientWidth: document.body.clientWidth,
    bodyScrollWidth: document.body.scrollWidth,
    horizontalOverflow: document.documentElement.scrollWidth > document.documentElement.clientWidth
      || document.body.scrollWidth > document.body.clientWidth,
  }))
}

async function readRunAndTrace(page, apiOrigin) {
  return page.evaluate(async (base) => {
    const runId = sessionStorage.getItem('swapgrid-run-id')
    if (!runId) throw new Error('The UI did not persist the active run ID.')
    const [runResponse, traceResponse] = await Promise.all([
      fetch(`${base}/v1/runs/${runId}`, { credentials: 'include' }),
      fetch(`${base}/v1/runs/${runId}/trace`, { credentials: 'include' }),
    ])
    if (!runResponse.ok || !traceResponse.ok) {
      throw new Error(`Local run/trace read failed: ${runResponse.status}/${traceResponse.status}`)
    }
    return { run: await runResponse.json(), trace: await traceResponse.json() }
  }, apiOrigin)
}

function candidateSummary(candidateSet) {
  return candidateSet.candidates.map((candidate) => ({
    candidate_id: candidate.candidate_id,
    criterion_id: candidate.criterion_id,
    action: candidate.plan.action,
    action_economics: candidate.plan.action_economics,
  }))
}

function assertExclusivePlanModes(planSet) {
  assert.ok(Array.isArray(planSet.candidates) && planSet.candidates.length > 0)
  for (const candidate of planSet.candidates) {
    const action = candidate.plan.action
    assert.equal(action.import_kw > 0 && action.export_kw > 0, false)
    for (const pack of action.packs) {
      assert.equal(pack.charge_kw > 0 && pack.discharge_kw > 0, false)
    }
  }
}

async function planThroughUi(page) {
  const planResponsePromise = page.waitForResponse((response) => {
    const url = new URL(response.url())
    return url.pathname.endsWith('/plan')
      && response.request().method() === 'POST'
      && response.ok()
  })
  const decisionResponsePromise = page.waitForResponse((response) => {
    const url = new URL(response.url())
    return url.pathname.endsWith('/decision')
      && response.request().method() === 'POST'
      && response.ok()
  })
  await page.getByRole('button', { name: /Plan MPC preview|Replan preview/ }).click()
  const [planResponse, decisionResponse] = await Promise.all([
    planResponsePromise,
    decisionResponsePromise,
  ])
  await page.locator('.mpc-preview').waitFor({ state: 'visible' })
  const [planSet, decision] = await Promise.all([
    planResponse.json(),
    decisionResponse.json(),
  ])
  assertExclusivePlanModes(planSet)
  assert.equal(decision.decision, 'QUOTE')
  assert.ok(planSet.candidate_ids.includes(decision.candidate_id))
  return { planSet, decision }
}

async function issueOldDecision(page, apiOrigin, runId, planSet) {
  return page.evaluate(async ({ base, id, plan }) => {
    const response = await fetch(`${base}/v1/runs/${id}/decision`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        snapshot_version: plan.snapshot_version,
        candidate_set_id: plan.candidate_set_id,
        candidate_ids: plan.candidate_ids,
        candidate_hashes: plan.candidate_hashes,
        input_hash: plan.input_hash,
        candidate_set_hash: plan.candidate_set_hash,
      }),
    })
    return { status: response.status, body: await response.json() }
  }, { base: apiOrigin, id: runId, plan: planSet })
}

async function commitThroughKeyboard(page, apiOrigin, runId, cursor) {
  const stepButton = page.getByRole('button', { name: 'Advance one step' })
  const focus = await focusWithKeyboard(page, stepButton)
  assert.equal(focus.visible, true)
  assert.equal(focus.outlineStyle, 'solid')
  assert.ok(Number.parseFloat(focus.outlineWidth) >= 3)
  const stepResponsePromise = page.waitForResponse((response) => {
    const url = new URL(response.url())
    return url.pathname.endsWith('/step') && response.request().method() === 'POST'
  })
  await page.keyboard.press('Enter')
  const stepResponse = await stepResponsePromise
  assert.ok([200, 202].includes(stepResponse.status()))
  const command = await stepResponse.json()
  assert.ok(command.command_id)
  await page.waitForFunction((expected) =>
    document.querySelector('.cursor-progress-label output')?.textContent === String(expected),
  cursor)
  const receipt = await page.evaluate(async ({ base, id, commandId }) => {
    const response = await fetch(`${base}/v1/runs/${id}/commands/${commandId}`, {
      credentials: 'include',
    })
    if (!response.ok) throw new Error(`Command receipt read failed: HTTP ${response.status}`)
    return response.json()
  }, { base: apiOrigin, id: runId, commandId: command.command_id })
  assert.equal(receipt.status, 'applied')
  assert.equal(receipt.receipt_status_code, 200)
  assert.ok(receipt.receipt?.ledger_entry)
  return {
    focus,
    command_id: receipt.command_id,
    request_hash: receipt.request_hash,
    status: receipt.status,
    receipt_status_code: receipt.receipt_status_code,
    receipt: receipt.receipt,
  }
}

let apiChild
let viteChild
let context
let browser
let cleanupFailure = null
let apiPort
let webPort
let apiOrigin
let webOrigin
const pageErrors = []
const consoleErrors = []
const requests = []
const keyboard = {}
const viewports = {}
const receipts = []

try {
  browser = await chromium.launch({
    headless: true,
    executablePath: browserPath,
    env: isolatedEnvironment,
  })
  apiPort = await freePort()
  webPort = await freePort()
  apiOrigin = `http://127.0.0.1:${apiPort}`
  webOrigin = `http://127.0.0.1:${webPort}`

  const childEnvironment = { ...isolatedEnvironment }
  const pythonSource = [
    'from pathlib import Path',
    'import uvicorn',
    'from api import create_app',
    `application = create_app(Path(${JSON.stringify(databasePath)}), app_profile="sqlite", web_origins=[${JSON.stringify(webOrigin)}])`,
    `uvicorn.run(application, host="127.0.0.1", port=${apiPort}, log_level="warning")`,
  ].join('\n')
  apiChild = launch('temporary-loopback-api', process.env.PYTHON ?? 'python', ['-c', pythonSource], {
    cwd: repoDir,
    env: childEnvironment,
  })
  viteChild = launch('temporary-loopback-vite', process.execPath, [
    vitePath, '--host', '127.0.0.1', '--port', String(webPort), '--strictPort',
  ], { cwd: webDir, env: { ...childEnvironment, VITE_API_BASE_URL: apiOrigin } })

  const children = [apiChild, viteChild]
  const ready = await waitForHttp(`${apiOrigin}/readyz`, children)
  assert.equal((await ready.json()).profile, 'sqlite')
  await waitForHttp(webOrigin, children)

  context = await browser.newContext({ viewport: { width: 1280, height: 720 } })
  const page = await context.newPage()
  page.on('pageerror', (error) => pageErrors.push(error.message))
  page.on('console', (message) => {
    if (message.type() === 'error') consoleErrors.push(message.text())
  })
  page.on('request', (request) => requests.push(request.url()))
  await page.route('**/*', async (route) => {
    const requested = new URL(route.request().url())
    if (!['127.0.0.1', 'localhost'].includes(requested.hostname)) {
      pageErrors.push(`Blocked non-loopback request: ${requested.origin}`)
      await route.abort('blockedbyclient')
      return
    }
    await route.continue()
  })

  await page.goto(webOrigin, { waitUntil: 'domcontentloaded' })
  await page.getByRole('button', { name: 'Run the grid squeeze' }).click()
  await page.getByText('Run created and stored by the local API.').waitFor({ state: 'visible' })

  await page.getByLabel('Forecast interval offset').fill('0')
  await page.getByLabel('Buy tariff (BRL/kWh)').fill('1.60')
  await page.getByLabel('Sell tariff (BRL/kWh)').fill('1.20')
  const correctionButton = page.getByRole('button', { name: 'Apply forecast correction' })
  keyboard.forecast_correction_desktop = await focusWithKeyboard(page, correctionButton)
  assert.equal(keyboard.forecast_correction_desktop.visible, true)
  assert.equal(keyboard.forecast_correction_desktop.outlineStyle, 'solid')
  await page.keyboard.press('Enter')
  await page.getByText(/Forecast correction applied to the uncommitted interval/)
    .waitFor({ state: 'visible' })

  const runAndTraceBefore = await readRunAndTrace(page, apiOrigin)
  const runId = runAndTraceBefore.run.run_id
  const packs = Object.fromEntries(runAndTraceBefore.run.packs.map((pack) => [pack.id, pack]))
  assert.equal(runAndTraceBefore.run.cursor, 0)
  assert.equal(runAndTraceBefore.run.step_hours, 0.25)
  assert.equal(runAndTraceBefore.run.ledger.length, 0)
  assert.deepEqual(
    { A: packs.A.energy_kwh, B: packs.B.energy_kwh, C: packs.C.energy_kwh },
    { A: 4.40, B: 4.60, C: 3.00 },
  )
  assert.deepEqual(
    runAndTraceBefore.run.tariff_overrides['0'],
    { buy_price_brl_per_kwh: 1.60, sell_price_brl_per_kwh: 1.20 },
  )

  await page.getByRole('radio', { name: /Rolling MPC/ }).check()
  const beforeReservationPlan = await planThroughUi(page)
  const beforeReservation = await readRunAndTrace(page, apiOrigin)
  assert.equal(beforeReservation.run.ledger.length, 0)
  const initialMpcActions = candidateSummary(beforeReservationPlan.planSet)

  await page.setViewportSize({ width: 360, height: 800 })
  viewports.before_reservation_mobile = await measureOverflow(page)
  assert.equal(viewports.before_reservation_mobile.horizontalOverflow, false)
  const reservationButton = page.getByRole('button', { name: 'Add reservation' })
  keyboard.reservation_button_mobile = await focusWithKeyboard(page, reservationButton)
  assert.equal(keyboard.reservation_button_mobile.visible, true)
  assert.equal(keyboard.reservation_button_mobile.outlineStyle, 'solid')
  assert.ok(Number.parseFloat(keyboard.reservation_button_mobile.outlineWidth) >= 3)
  await page.keyboard.press('Enter')
  await page.getByRole('button', { name: 'Reservation added' }).waitFor({ state: 'visible' })

  const afterReservation = await readRunAndTrace(page, apiOrigin)
  assert.equal(afterReservation.run.cursor, 0)
  assert.equal(afterReservation.run.ledger.length, 0)
  const assignedPacks = Object.fromEntries(
    afterReservation.run.reservations.map((reservation) => [reservation.id, reservation.pack_id]),
  )
  assert.deepEqual(assignedPacks, { 'swap-a': 'A', 'swap-b': 'B' })
  const staleDecision = await issueOldDecision(
    page, apiOrigin, runId, beforeReservationPlan.planSet,
  )
  assert.equal(staleDecision.status, 200)
  assert.equal(staleDecision.body.decision, 'ABSTAIN')
  assert.equal(staleDecision.body.fallback_code, 'STALE_PLAN')

  const afterReservationPlan = await planThroughUi(page)
  const adjustedCandidate = afterReservationPlan.planSet.candidates.find(
    (candidate) => candidate.criterion_id === 'ADJUSTED_MARGIN',
  )
  assert.ok(adjustedCandidate)
  assert.deepEqual(
    Object.fromEntries(adjustedCandidate.plan.action.packs.map((pack) => [pack.pack_id, pack.discharge_kw])),
    { A: 0, B: 0, C: 1 },
  )
  assert.equal(adjustedCandidate.plan.action.export_kw, 1)
  assert.ok(Math.abs(adjustedCandidate.plan.action_economics.net_margin_brl - 0.2833333333) < 1e-8)

  const firstReceipt = await commitThroughKeyboard(page, apiOrigin, runId, 1)
  receipts.push(firstReceipt)
  const afterFirstCommit = await readRunAndTrace(page, apiOrigin)
  assert.equal(afterFirstCommit.run.cursor, 1)
  assert.equal(afterFirstCommit.run.ledger.length, 1)
  assert.equal(afterFirstCommit.run.ledger[0].export_kwh, 0.25)
  assert.ok(Math.abs(afterFirstCommit.run.ledger[0].margin_brl - 0.2833333333) < 1e-8)
  assert.deepEqual(
    afterFirstCommit.run.ledger[0].allocations.map((allocation) => allocation.pack_id),
    ['C'],
  )
  assert.deepEqual(
    afterFirstCommit.run.reservations.map((reservation) => [reservation.id, reservation.pack_id]),
    [['swap-a', 'A'], ['swap-b', 'B']],
  )
  const firstStepEvents = afterFirstCommit.trace.items.filter((item) => item.type === 'step.committed')
  assert.equal(firstStepEvents.length, 1)
  assert.equal(firstStepEvents[0].details.candidate_id, afterReservationPlan.decision.candidate_id)
  assert.equal(firstStepEvents[0].details.candidate_id === beforeReservationPlan.decision.candidate_id, false)

  const unavailableButton = page.getByRole('button', { name: 'Mark unavailable' })
  keyboard.mark_c_unavailable_mobile = await focusWithKeyboard(page, unavailableButton)
  assert.equal(keyboard.mark_c_unavailable_mobile.visible, true)
  assert.equal(keyboard.mark_c_unavailable_mobile.outlineStyle, 'solid')
  assert.ok(Number.parseFloat(keyboard.mark_c_unavailable_mobile.outlineWidth) >= 3)
  await page.keyboard.press('Enter')
  await page.getByRole('button', { name: 'Mark available' }).waitFor({ state: 'visible' })
  const afterFailure = await readRunAndTrace(page, apiOrigin)
  assert.equal(afterFailure.run.cursor, 1)
  assert.equal(afterFailure.run.ledger.length, 1)
  assert.equal(packs.C.available, true)
  assert.equal(afterFailure.run.packs.find((pack) => pack.id === 'C').available, false)
  assert.deepEqual(
    afterFailure.run.reservations.map((reservation) => [reservation.id, reservation.pack_id]),
    [['swap-a', 'A'], ['swap-b', 'B']],
  )

  const afterFailurePlan = await planThroughUi(page)
  for (const candidate of afterFailurePlan.planSet.candidates) {
    assert.equal(candidate.plan.action.export_kw, 0)
    assert.ok(candidate.plan.action.packs.every((pack) => pack.discharge_kw === 0))
  }
  const safeReceipt = await commitThroughKeyboard(page, apiOrigin, runId, 2)
  receipts.push(safeReceipt)
  const final = await readRunAndTrace(page, apiOrigin)
  assert.equal(final.run.cursor, 2)
  assert.equal(final.run.ledger.length, 2)
  assert.equal(final.run.ledger[1].mode, 'hold')
  assert.equal(final.run.ledger[1].import_kwh, 0)
  assert.equal(final.run.ledger[1].export_kwh, 0)
  assert.deepEqual(final.run.ledger[1].allocations, [])
  assert.deepEqual(
    final.run.reservations.map((reservation) => [reservation.id, reservation.pack_id]),
    [['swap-a', 'A'], ['swap-b', 'B']],
  )
  assert.equal(final.trace.items.filter((item) => item.type === 'step.committed').length, 2)
  for (const entry of final.run.ledger) {
    assert.equal(entry.import_kwh > 0 && entry.export_kwh > 0, false)
    assert.ok(entry.export_kw <= 3)
  }

  await page.setViewportSize({ width: 1280, height: 720 })
  await page.evaluate(() => window.scrollTo(0, 0))
  viewports.result_desktop = await measureOverflow(page)
  assert.equal(viewports.result_desktop.horizontalOverflow, false)
  const desktopPlanButton = page.getByRole('button', { name: /Plan MPC preview|Replan preview/ })
  keyboard.replan_button_desktop = await focusWithKeyboard(page, desktopPlanButton)
  assert.equal(keyboard.replan_button_desktop.visible, true)
  assert.equal(keyboard.replan_button_desktop.outlineStyle, 'solid')
  await page.evaluate(() => window.scrollTo(0, 0))
  await page.screenshot({
    path: path.join(evidenceDir, 'result-desktop-1280x720.png'),
    fullPage: false,
  })

  await page.setViewportSize({ width: 360, height: 800 })
  await page.evaluate(() => window.scrollTo(0, 0))
  viewports.result_mobile = await measureOverflow(page)
  assert.equal(viewports.result_mobile.horizontalOverflow, false)
  await page.screenshot({
    path: path.join(evidenceDir, 'result-mobile-360x800.png'),
    fullPage: false,
  })
  assert.deepEqual(pageErrors, [])
  assert.deepEqual(consoleErrors, [])
  for (const requestUrl of requests) {
    const requested = new URL(requestUrl)
    assert.equal(requested.hostname, '127.0.0.1')
    assert.ok([apiPort, webPort].includes(Number(requested.port)))
  }

  const evidence = {
    schema: 'swapgrid.advance31.s03.appendix-a.evidence.v1',
    browser: path.basename(browserPath),
    browser_version: browser.version(),
    run_id: runId,
    transport: 'loopback API and Vite, temporary SQLite; provider flags disabled; no external requests',
    fixture: {
      virtual_time_before_first_tick: beforeReservation.run.virtual_time,
      step_hours: beforeReservation.run.step_hours,
      corrected_current_tariff: beforeReservation.run.tariff_overrides['0'],
      initial_packs: Object.fromEntries(Object.entries(packs).map(([id, pack]) => [id, {
        family: pack.family,
        energy_kwh: pack.energy_kwh,
        min_residual_kwh: pack.min_residual_kwh,
        eta_discharge: pack.eta_discharge,
        available: pack.available,
      }])),
      one_step_ledger_rows_before_event: beforeReservation.run.ledger.length,
    },
    mpc_horizon_note: 'The UI plan is a 32-interval rolling MPC candidate set. The pre-event candidate actions below are recorded as observed; the Appendix A B=2/C=1 preview is asserted by the separate one-step Simulation regression.',
    mpc_before_reservation: {
      candidate_set_id: beforeReservationPlan.planSet.candidate_set_id,
      candidate_set_hash: beforeReservationPlan.planSet.candidate_set_hash,
      input_hash: beforeReservationPlan.planSet.input_hash,
      candidate_hashes: beforeReservationPlan.planSet.candidate_hashes,
      candidates: initialMpcActions,
      decision_id: beforeReservationPlan.decision.decision_id,
      selected_candidate_id: beforeReservationPlan.decision.candidate_id,
    },
    reservation: {
      id: 'swap-b',
      family: 'X',
      due_at: '17:15',
      min_energy_kwh: 4.25,
      assigned_pack_id: assignedPacks['swap-b'],
      old_plan_decision: {
        status: staleDecision.status,
        decision: staleDecision.body.decision,
        fallback_code: staleDecision.body.fallback_code,
      },
      ledger_rows_before_replan: afterReservation.run.ledger.length,
    },
    replanned_mpc: {
      candidate_set_id: afterReservationPlan.planSet.candidate_set_id,
      candidate_set_hash: afterReservationPlan.planSet.candidate_set_hash,
      input_hash: afterReservationPlan.planSet.input_hash,
      candidate_hashes: afterReservationPlan.planSet.candidate_hashes,
      candidates: candidateSummary(afterReservationPlan.planSet),
      decision_id: afterReservationPlan.decision.decision_id,
      selected_candidate_id: afterReservationPlan.decision.candidate_id,
      first_tick_ledger_rows: afterFirstCommit.run.ledger.length,
      first_tick_entry: afterFirstCommit.run.ledger[0],
      step_committed_events_at_first_tick: firstStepEvents.length,
    },
    failure_c: {
      available_after_event: afterFailure.run.packs.find((pack) => pack.id === 'C').available,
      reservations_after_event: afterFailure.run.reservations.map((reservation) => ({
        id: reservation.id,
        pack_id: reservation.pack_id,
      })),
      candidate_set_id: afterFailurePlan.planSet.candidate_set_id,
      candidate_set_hash: afterFailurePlan.planSet.candidate_set_hash,
      candidates: candidateSummary(afterFailurePlan.planSet),
      decision_id: afterFailurePlan.decision.decision_id,
      safe_hold_entry: final.run.ledger[1],
      step_committed_events_final: final.trace.items.filter((item) => item.type === 'step.committed').length,
    },
    command_receipts: receipts,
    keyboard,
    viewports,
    browser_page_errors: pageErrors,
    browser_console_errors: consoleErrors,
    observed_request_origins: [...new Set(requests.map((url) => new URL(url).origin))],
  }
  writeFileSync(
    path.join(evidenceDir, 'browser-evidence.json'),
    `${JSON.stringify(evidence, null, 2)}\n`,
  )
  process.stdout.write(`${JSON.stringify(evidence, null, 2)}\n`)
} finally {
  const cleanupErrors = []
  const cleanup = async (action) => {
    try {
      await action()
    } catch (error) {
      cleanupErrors.push(error instanceof Error ? error.message : String(error))
    }
  }
  if (context) await cleanup(() => context.close())
  if (browser) await cleanup(() => browser.close())
  if (viteChild) await cleanup(() => stopChild(viteChild))
  if (apiChild) await cleanup(() => stopChild(apiChild))
  if (Number.isInteger(webPort) && Number.isInteger(apiPort)) {
    await cleanup(async () => {
      const noListeners = !(await portIsOpen(webPort)) && !(await portIsOpen(apiPort))
      if (!noListeners) throw new Error('A temporary local service still has an open listener after E2E cleanup.')
    })
  }
  await cleanup(() => {
    const tempRoot = path.resolve(temporaryRoot)
    const allowedParent = `${path.resolve(os.tmpdir())}${path.sep}`
    if (!tempRoot.startsWith(allowedParent)) {
      throw new Error(`Refusing to remove temporary data outside the OS temp directory: ${tempRoot}`)
    }
    rmSync(tempRoot, { recursive: true, force: true })
  })
  if (cleanupErrors.length) cleanupFailure = new Error(`Cleanup errors: ${cleanupErrors.join('; ')}`)
}

if (cleanupFailure) throw cleanupFailure
