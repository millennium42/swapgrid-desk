import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { spawn } from 'node:child_process'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium } from 'playwright-core'

const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const repoDir = path.resolve(webDir, '..', '..')
const evidenceDir = path.resolve(
  process.env.SWAPGRID_E2E_EVIDENCE_DIR
    ?? path.join(repoDir, 'docs', 'validation', 'advance-33-s07-stale-telemetry-evidence'),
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
  GROQ_ADVISOR_ENABLED: 'false',
  CLOUDFLARE_ADVISOR_ENABLED: 'false',
}
const vitePath = path.join(webDir, 'node_modules', 'vite', 'bin', 'vite.js')
assert.ok(existsSync(vitePath), 'Install the existing apps/web dependencies before running this E2E.')
mkdirSync(evidenceDir, { recursive: true })
const temporaryRoot = mkdtempSync(path.join(os.tmpdir(), 'swapgrid-advance33-s07-'))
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


async function postApiFromPage(page, apiOrigin, runId, endpoint, body) {
  return page.evaluate(async ({ base, id, target, payload }) => {
    const response = await fetch(base + '/v1/runs/' + id + '/' + target, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
    return { status: response.status, body: await response.json() }
  }, { base: apiOrigin, id: runId, target: endpoint, payload: body })
}

async function readCommandState(page, apiOrigin, runId, commandId) {
  return page.evaluate(async ({ base, id, command }) => {
    const response = await fetch(base + '/v1/runs/' + id + '/commands/' + command, {
      credentials: 'include',
    })
    if (!response.ok) throw new Error('Command receipt read failed: HTTP ' + response.status)
    return response.json()
  }, { base: apiOrigin, id: runId, command: commandId })
}

async function waitForTerminalCommand(page, apiOrigin, runId, accepted) {
  let state = accepted
  for (let attempt = 0; attempt < 100; attempt += 1) {
    if (state.status === 'applied' || state.status === 'rejected') return state
    await new Promise((resolve) => setTimeout(resolve, 50))
    state = await readCommandState(page, apiOrigin, runId, state.command_id)
  }
  throw new Error('Command did not reach a terminal receipt: ' + accepted.command_id)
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
  apiOrigin = 'http://127.0.0.1:' + apiPort
  webOrigin = 'http://127.0.0.1:' + webPort

  const childEnvironment = { ...isolatedEnvironment }
  const pythonSource = [
    'from pathlib import Path',
    'import uvicorn',
    'from api import create_app',
    'application = create_app(Path(' + JSON.stringify(databasePath)
      + '), app_profile="sqlite", web_origins=[' + JSON.stringify(webOrigin) + '])',
    'uvicorn.run(application, host="127.0.0.1", port=' + apiPort + ', log_level="warning")',
  ].join('\n')
  apiChild = launch('temporary-loopback-api', process.env.PYTHON ?? 'python', ['-c', pythonSource], {
    cwd: repoDir,
    env: childEnvironment,
  })
  viteChild = launch('temporary-loopback-vite', process.execPath, [
    vitePath, '--host', '127.0.0.1', '--port', String(webPort), '--strictPort',
  ], { cwd: webDir, env: { ...childEnvironment, VITE_API_BASE_URL: apiOrigin } })

  const children = [apiChild, viteChild]
  const ready = await waitForHttp(apiOrigin + '/readyz', children)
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
      pageErrors.push('Blocked non-loopback request: ' + requested.origin)
      await route.abort('blockedbyclient')
      return
    }
    await route.continue()
  })

  await page.goto(webOrigin, { waitUntil: 'domcontentloaded' })
  await page.getByRole('button', { name: 'Run the grid squeeze' }).click()
  await page.getByText('Run created and stored by the local API.').waitFor({ state: 'visible' })

  await page.getByLabel('Forecast interval offset').fill('0')
  await page.getByLabel('Buy tariff (BRL/kWh)').fill('0.35')
  await page.getByLabel('Sell tariff (BRL/kWh)').fill('10.00')
  const forecastResponsePromise = page.waitForResponse((response) => {
    const url = new URL(response.url())
    return url.pathname.endsWith('/events')
      && response.request().method() === 'POST'
      && response.request().postData()?.includes('forecast.corrected')
  })
  await page.getByRole('button', { name: 'Apply forecast correction' }).click()
  const forecastResponse = await forecastResponsePromise
  assert.ok([200, 202].includes(forecastResponse.status()))
  await page.getByText(/Forecast correction applied to the uncommitted interval/)
    .waitFor({ state: 'visible' })
  const beforeExpiry = await readRunAndTrace(page, apiOrigin)
  assert.equal(beforeExpiry.run.snapshot_version, 1)
  const runId = beforeExpiry.run.run_id
  assert.equal(beforeExpiry.run.site_export_kw, 3.0)
  assert.equal(beforeExpiry.run.telemetry_expired, false)
  assert.ok(beforeExpiry.run.reservations.length > 0)

  await page.locator('input[name="dispatch-strategy"][value="mpc"]').check()
  const beforePlan = await planThroughUi(page)
  const oldSelectedCandidate = beforePlan.planSet.candidates.find(
    (candidate) => candidate.candidate_id === beforePlan.decision.candidate_id,
  )
  assert.ok(oldSelectedCandidate, 'The old quote must select one of the emitted candidates.')
  const oldExportKw = oldSelectedCandidate.plan.action.export_kw
  assert.ok(oldExportKw > 0.5, 'The old synthetic quote must export before telemetry expires.')

  const expiryButton = page.getByRole('button', { name: 'Mark synthetic telemetry expired' })
  await expiryButton.scrollIntoViewIfNeeded()
  keyboard.telemetry_expired_desktop = await focusWithKeyboard(page, expiryButton)
  assert.equal(keyboard.telemetry_expired_desktop.visible, true)
  assert.equal(keyboard.telemetry_expired_desktop.outlineStyle, 'solid')
  assert.ok(Number.parseFloat(keyboard.telemetry_expired_desktop.outlineWidth) >= 3)

  const eventResponsePromise = page.waitForResponse((response) => {
    const url = new URL(response.url())
    return url.pathname.endsWith('/events')
      && response.request().method() === 'POST'
      && response.request().postData()?.includes('telemetry.expired')
  })
  await page.keyboard.press('Enter')
  const eventResponse = await eventResponsePromise
  assert.ok([200, 202].includes(eventResponse.status()))
  const eventAccepted = await eventResponse.json()
  const eventRequest = JSON.parse(eventResponse.request().postData() ?? '{}')
  const eventCommand = await waitForTerminalCommand(page, apiOrigin, runId, eventAccepted)
  assert.equal(eventCommand.status, 'applied')
  assert.equal(eventCommand.receipt_status_code, 200)
  assert.equal(eventCommand.receipt.snapshot_version, 2)
  assert.equal(eventCommand.receipt.event_type, 'telemetry.expired')
  await page.locator('.telemetry-fallback').waitFor({ state: 'visible' })
  await page.getByText(/no age threshold or physical telemetry is inferred/)
    .waitFor({ state: 'visible' })

  const repeatedEvent = await postApiFromPage(page, apiOrigin, runId, 'events', eventRequest)
  assert.equal(repeatedEvent.status, 200)
  assert.equal(repeatedEvent.body.status, 'applied')
  assert.equal(repeatedEvent.body.command_id, eventCommand.command_id)

  const afterExpiry = await readRunAndTrace(page, apiOrigin)
  assert.equal(afterExpiry.run.snapshot_version, 2)
  assert.equal(afterExpiry.run.telemetry_expired, true)
  assert.equal(afterExpiry.run.site_export_kw, 3.0)
  assert.equal(afterExpiry.run.effective_site_export_kw, 0.0)
  assert.equal(afterExpiry.run.fallback_reason, 'telemetry_expired')
  assert.deepEqual(afterExpiry.run.reservations, beforeExpiry.run.reservations)
  assert.equal(afterExpiry.run.ledger.length, 0)
  const expiryEvents = afterExpiry.trace.items.filter((item) => item.type === 'telemetry.expired')
  assert.equal(expiryEvents.length, 1)
  assert.equal(expiryEvents[0].snapshot_version, 2)
  assert.equal(expiryEvents[0].details.fallback_mode, 'EXPORT_ZERO')
  assert.equal(expiryEvents[0].details.fallback_reason, 'telemetry_expired')
  assert.equal(expiryEvents[0].details.synthetic_scenario_event, true)

  viewports.fallback_desktop = await measureOverflow(page)
  assert.deepEqual(viewports.fallback_desktop.viewport, { width: 1280, height: 720 })
  assert.equal(viewports.fallback_desktop.horizontalOverflow, false)
  const desktopScreenshot = path.join(evidenceDir, 'telemetry-fallback-desktop-1280x720.png')
  await page.locator('.telemetry-fallback').scrollIntoViewIfNeeded()
  await page.screenshot({ path: desktopScreenshot, fullPage: false, animations: 'disabled' })

  const staleAccepted = await postApiFromPage(page, apiOrigin, runId, 'step', {
    expected_version: 2,
    idempotency_key: 's07-e2e-reject-expired-decision',
    decision_id: beforePlan.decision.decision_id,
    candidate_id: beforePlan.decision.candidate_id,
  })
  assert.ok([200, 202].includes(staleAccepted.status))
  const staleCommand = await waitForTerminalCommand(page, apiOrigin, runId, staleAccepted.body)
  assert.equal(staleCommand.status, 'rejected')
  assert.equal(staleCommand.receipt_status_code, 409)
  assert.equal(staleCommand.receipt.code, 'stale_decision')
  const afterStaleChoice = await readRunAndTrace(page, apiOrigin)
  assert.equal(afterStaleChoice.run.snapshot_version, 2)
  assert.equal(afterStaleChoice.run.ledger.length, 0)

  const afterPlan = await planThroughUi(page)
  assert.equal(afterPlan.planSet.snapshot_version, 2)
  assert.ok(afterPlan.planSet.candidates.every(
    (candidate) => candidate.plan.action.export_kw === 0,
  ))
  assert.ok(afterPlan.planSet.candidates.every(
    (candidate) => candidate.service.first_action_feasible
      && candidate.service.reservation_feasible_count === candidate.service.reservation_count,
  ))
  const selectedNewCandidate = afterPlan.planSet.candidates.find(
    (candidate) => candidate.candidate_id === afterPlan.decision.candidate_id,
  )
  assert.ok(selectedNewCandidate, 'The new quote must select a replanned candidate.')
  assert.equal(selectedNewCandidate.plan.action.export_kw, 0)

  await page.setViewportSize({ width: 360, height: 800 })
  await page.locator('.telemetry-fallback').scrollIntoViewIfNeeded()
  viewports.fallback_mobile = await measureOverflow(page)
  assert.deepEqual(viewports.fallback_mobile.viewport, { width: 360, height: 800 })
  assert.equal(viewports.fallback_mobile.horizontalOverflow, false)
  const mobileControlScreenshot = path.join(evidenceDir, 'telemetry-fallback-mobile-360x800.png')
  await page.screenshot({ path: mobileControlScreenshot, fullPage: false, animations: 'disabled' })

  const commit = await commitThroughKeyboard(page, apiOrigin, runId, 1)
  keyboard.commit_button_mobile = commit.focus
  receipts.push({
    command_id: commit.command_id,
    status: commit.status,
    receipt_status_code: commit.receipt_status_code,
    ledger_entry: commit.receipt.ledger_entry,
  })
  assert.equal(commit.receipt.ledger_entry.export_kw, 0)
  assert.equal(commit.receipt.ledger_entry.service_feasible, true)

  const afterCommit = await readRunAndTrace(page, apiOrigin)
  assert.equal(afterCommit.run.snapshot_version, 3)
  assert.equal(afterCommit.run.site_export_kw, 3.0)
  assert.equal(afterCommit.run.effective_site_export_kw, 0.0)
  assert.equal(afterCommit.run.telemetry_expired, true)
  assert.equal(afterCommit.run.ledger.length, 1)
  assert.equal(afterCommit.run.ledger[0].export_kw, 0)
  assert.equal(afterCommit.run.ledger[0].service_feasible, true)

  await page.locator('.result-panel').scrollIntoViewIfNeeded()
  viewports.commit_mobile = await measureOverflow(page)
  assert.deepEqual(viewports.commit_mobile.viewport, { width: 360, height: 800 })
  assert.equal(viewports.commit_mobile.horizontalOverflow, false)
  const mobileCommitScreenshot = path.join(evidenceDir, 'zero-export-commit-mobile-360x800.png')
  await page.screenshot({ path: mobileCommitScreenshot, fullPage: false, animations: 'disabled' })

  assert.deepEqual(pageErrors, [])
  assert.deepEqual(consoleErrors, [])
  for (const requestUrl of requests) {
    const requested = new URL(requestUrl)
    assert.equal(requested.hostname, '127.0.0.1')
    assert.ok([apiPort, webPort].includes(Number(requested.port)))
  }

  const screenshots = [desktopScreenshot, mobileControlScreenshot, mobileCommitScreenshot]
  const screenshotEvidence = screenshots.map((screenshot) => ({
    file: path.basename(screenshot),
    viewport: screenshot.includes('desktop') ? { width: 1280, height: 720 } : { width: 360, height: 800 },
    sha256: createHash('sha256').update(readFileSync(screenshot)).digest('hex'),
  }))
  const evidence = {
    schema: 'swapgrid.advance33.s07.stale-telemetry.evidence.v1',
    browser: path.basename(browserPath),
    browser_version: browser.version(),
    run_id: runId,
    transport: 'loopback UI and API with temporary SQLite; providers disabled; browser requests restricted to loopback',
    synthetic: true,
    base_commit: '93e3e7a16e6f5dbe336bcb2ba930490208d1babc',
    age_threshold: null,
    telemetry_event: 'explicit synthetic operator/scenario event; no physical sensor or inferred age',
    fixture: {
      tariff_correction: { buy_brl_per_kwh: 0.35, sell_brl_per_kwh: 10.0 },
      tariff_note: 'Synthetic stress value used to produce an observable pre-expiry export plan; it is not a market or physical realism claim.',
      initial_site_export_kw: 3.0,
    },
    old_plan: {
      candidate_set_id: beforePlan.planSet.candidate_set_id,
      selected_candidate_id: oldSelectedCandidate.candidate_id,
      selected_criterion: oldSelectedCandidate.criterion_id,
      selected_export_kw: oldExportKw,
      invalidated_by_event: true,
    },
    event: {
      type: eventRequest.type,
      idempotency_key: eventRequest.idempotency_key,
      command_id: eventCommand.command_id,
      status: eventCommand.status,
      snapshot_version: eventCommand.receipt.snapshot_version,
      durable_trace_count: expiryEvents.length,
      idempotent_retry_reused_command: repeatedEvent.body.command_id === eventCommand.command_id,
      fallback_mode: expiryEvents[0].details.fallback_mode,
      fallback_reason: expiryEvents[0].details.fallback_reason,
    },
    stale_choice: {
      command_id: staleCommand.command_id,
      status: staleCommand.status,
      code: staleCommand.receipt.code,
      ledger_rows_after_rejection: afterStaleChoice.run.ledger.length,
    },
    replanned_candidates: afterPlan.planSet.candidates.map((candidate) => ({
      candidate_id: candidate.candidate_id,
      criterion_id: candidate.criterion_id,
      export_kw: candidate.plan.action.export_kw,
      service: candidate.service,
    })),
    commit: {
      selected_candidate_id: afterPlan.decision.candidate_id,
      selected_export_kw: selectedNewCandidate.plan.action.export_kw,
      committed_export_kw: afterCommit.run.ledger[0].export_kw,
      configured_site_export_kw: afterCommit.run.site_export_kw,
      effective_site_export_kw: afterCommit.run.effective_site_export_kw,
      service_feasible: afterCommit.run.ledger[0].service_feasible,
      snapshot_version: afterCommit.run.snapshot_version,
      ledger_rows: afterCommit.run.ledger.length,
    },
    command_receipts: receipts,
    keyboard,
    viewports,
    screenshots: screenshotEvidence,
    browser_page_errors: pageErrors,
    browser_console_errors: consoleErrors,
    observed_request_origins: [...new Set(requests.map((url) => new URL(url).origin))],
    provider_opt_in: false,
    provider_calls: 0,
  }
  writeFileSync(
    path.join(evidenceDir, 'evidence.json'),
    JSON.stringify(evidence, null, 2) + '\n',
    'utf8',
  )
  process.stdout.write(JSON.stringify(evidence, null, 2) + '\n')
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
