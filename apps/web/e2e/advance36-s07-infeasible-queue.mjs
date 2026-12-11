import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { spawn, spawnSync } from 'node:child_process'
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
    ?? path.join(repoDir, 'docs', 'validation', 'advance-36-s07-infeasible-queue-evidence'),
)
const browserCandidates = [
  process.env.SWAPGRID_BROWSER_PATH,
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
].filter(Boolean)
const browserPath = browserCandidates.find((candidate) => existsSync(candidate))
assert.ok(browserPath, 'Set SWAPGRID_BROWSER_PATH to an installed Microsoft Edge executable.')
assert.match(path.basename(browserPath), /msedge\.exe$/i, 'This E2E must run in Microsoft Edge.')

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
const temporaryRoot = mkdtempSync(path.join(os.tmpdir(), 'swapgrid-advance36-s07-'))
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
  if (!child || child.exitCode !== null || child.signalCode !== null) return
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

async function postApiFromPage(page, apiOrigin, runId, endpoint, body) {
  return page.evaluate(async ({ base, id, action, payload }) => {
    const response = await fetch(`${base}/v1/runs/${id}/${action}`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
    return { status: response.status, body: await response.json() }
  }, { base: apiOrigin, id: runId, action: endpoint, payload: body })
}

async function readCommandState(page, apiOrigin, runId, commandId) {
  return page.evaluate(async ({ base, id, command }) => {
    const response = await fetch(`${base}/v1/runs/${id}/commands/${command}`, {
      credentials: 'include',
    })
    if (!response.ok) throw new Error(`Command receipt read failed: HTTP ${response.status}`)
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

function readDatabaseCounts(runId) {
  const script = [
    'import json, sqlite3, sys',
    'connection = sqlite3.connect(sys.argv[1])',
    'run_id = sys.argv[2]',
    'result = {',
    '  "decision_quotes": connection.execute("SELECT COUNT(*) FROM decision_quotes WHERE run_id = ?", (run_id,)).fetchone()[0],',
    '  "step_commands": connection.execute("SELECT COUNT(*) FROM commands WHERE run_id = ? AND operation = \'step\'", (run_id,)).fetchone()[0],',
    '  "candidate_sets": connection.execute("SELECT COUNT(*) FROM candidate_sets WHERE run_id = ?", (run_id,)).fetchone()[0],',
    '}',
    'connection.close()',
    'print(json.dumps(result, sort_keys=True))',
  ].join('\n')
  const result = spawnSync(process.env.PYTHON ?? 'python', ['-c', script, databasePath, runId], {
    cwd: repoDir,
    env: isolatedEnvironment,
    encoding: 'utf8',
    timeout: 10000,
  })
  if (result.status !== 0) throw new Error('SQLite evidence query failed: ' + result.stderr)
  return JSON.parse(result.stdout.trim())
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
let evidence = null
let failure = null
const pageErrors = []
const consoleErrors = []
const requests = []
const keyboard = {}
const viewports = {}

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
    env: isolatedEnvironment,
  })
  viteChild = launch('temporary-loopback-vite', process.execPath, [
    vitePath, '--host', '127.0.0.1', '--port', String(webPort), '--strictPort',
  ], { cwd: webDir, env: { ...isolatedEnvironment, VITE_API_BASE_URL: apiOrigin } })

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
  page.on('request', (request) => requests.push({ method: request.method(), url: request.url() }))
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
  const initial = await readRunAndTrace(page, apiOrigin)
  const runId = initial.run.run_id
  assert.equal(initial.run.snapshot_version, 0)
  assert.equal(initial.run.ledger.length, 0)

  const eventAccepted = await postApiFromPage(page, apiOrigin, runId, 'events', {
    type: 'reservation.created',
    expected_version: 0,
    idempotency_key: 's07-e2e-unreachable-firm-reservation',
    reservation_id: 'swap-tight-deadline',
    family: 'Y',
    due_at: '17:15',
    min_energy_kwh: 4.0,
    pack_id: 'C',
  })
  assert.ok([200, 202].includes(eventAccepted.status))
  const eventCommand = await waitForTerminalCommand(page, apiOrigin, runId, eventAccepted.body)
  assert.equal(eventCommand.status, 'applied')
  assert.equal(eventCommand.receipt.snapshot_version, 1)
  const beforeDecision = await readRunAndTrace(page, apiOrigin)
  const impossibleReservation = beforeDecision.run.reservations.find(
    (item) => item.id === 'swap-tight-deadline',
  )
  assert.deepEqual(
    { pack_id: impossibleReservation.pack_id, family: impossibleReservation.family,
      due_at: impossibleReservation.due_at, min_energy_kwh: impossibleReservation.min_energy_kwh },
    { pack_id: 'C', family: 'Y', due_at: '17:15', min_energy_kwh: 4.0 },
  )
  assert.equal(beforeDecision.run.snapshot_version, 1)
  assert.equal(beforeDecision.run.cursor, 0)
  assert.equal(beforeDecision.run.ledger.length, 0)

  await page.locator('input[name="dispatch-strategy"][value="mpc"]').check()
  const stepButton = page.getByRole('button', { name: 'Advance one step' })
  keyboard.advance_desktop = await focusWithKeyboard(page, stepButton)
  assert.equal(keyboard.advance_desktop.visible, true)
  assert.equal(keyboard.advance_desktop.outlineStyle, 'solid')
  assert.ok(Number.parseFloat(keyboard.advance_desktop.outlineWidth) >= 3)

  const planResponsePromise = page.waitForResponse((response) => {
    const url = new URL(response.url())
    return url.pathname.endsWith('/plan') && response.request().method() === 'POST'
  })
  const decisionResponsePromise = page.waitForResponse((response) => {
    const url = new URL(response.url())
    return url.pathname.endsWith('/decision') && response.request().method() === 'POST'
  })
  await page.keyboard.press('Enter')
  const [planResponse, decisionResponse] = await Promise.all([
    planResponsePromise,
    decisionResponsePromise,
  ])
  assert.equal(planResponse.status(), 201)
  assert.equal(decisionResponse.status(), 200)
  const [planSet, decision] = await Promise.all([
    planResponse.json(),
    decisionResponse.json(),
  ])
  assert.ok(planSet.candidates.length > 0)
  assert.ok(planSet.candidates.every((candidate) => candidate.plan.action.export_kw === 0))
  assert.ok(planSet.candidates.every((candidate) => candidate.service.first_action_feasible === false
    || candidate.service.reservation_feasible_count < candidate.service.reservation_count))
  assert.equal(decision.status, 'ABSTAIN')
  assert.equal(decision.fallback_code, 'ALL_CANDIDATES_INFEASIBLE')
  assert.equal(decision.decision_id, null)
  assert.equal(decision.candidate_id, null)

  await page.getByText(/The Decisor abstained \(ALL_CANDIDATES_INFEASIBLE\)/).waitFor({ state: 'visible' })
  await page.getByText(/Every candidate fails the service feasibility gate/i).waitFor({ state: 'visible' })
  await page.getByText(/No export is approved/i).waitFor({ state: 'visible' })

  const afterDecision = await readRunAndTrace(page, apiOrigin)
  assert.equal(afterDecision.run.snapshot_version, beforeDecision.run.snapshot_version)
  assert.equal(afterDecision.run.cursor, beforeDecision.run.cursor)
  assert.deepEqual(afterDecision.run.reservations, beforeDecision.run.reservations)
  assert.deepEqual(afterDecision.run.packs, beforeDecision.run.packs)
  assert.deepEqual(afterDecision.run.ledger, beforeDecision.run.ledger)
  assert.deepEqual(afterDecision.run.ledger, [])
  assert.equal(requests.some((request) => new URL(request.url).pathname.endsWith('/step')
    && request.method === 'POST'), false)
  const databaseCounts = readDatabaseCounts(runId)
  assert.deepEqual(databaseCounts, { candidate_sets: 1, decision_quotes: 0, step_commands: 0 })

  await page.getByText(/Every candidate fails the service feasibility gate/i).scrollIntoViewIfNeeded()
  viewports.alert_desktop = await measureOverflow(page)
  assert.deepEqual(viewports.alert_desktop.viewport, { width: 1280, height: 720 })
  assert.equal(viewports.alert_desktop.horizontalOverflow, false)
  const desktopScreenshot = path.join(evidenceDir, 'infeasible-queue-desktop-1280x720.png')
  await page.screenshot({ path: desktopScreenshot, fullPage: false, animations: 'disabled' })

  await page.setViewportSize({ width: 360, height: 800 })
  await page.getByText(/Every candidate fails the service feasibility gate/i).scrollIntoViewIfNeeded()
  keyboard.advance_mobile = await focusWithKeyboard(page, stepButton)
  assert.equal(keyboard.advance_mobile.visible, true)
  assert.equal(keyboard.advance_mobile.outlineStyle, 'solid')
  assert.ok(Number.parseFloat(keyboard.advance_mobile.outlineWidth) >= 3)
  viewports.alert_mobile = await measureOverflow(page)
  assert.deepEqual(viewports.alert_mobile.viewport, { width: 360, height: 800 })
  assert.equal(viewports.alert_mobile.horizontalOverflow, false)
  await page.getByText(/Every candidate fails the service feasibility gate/i).scrollIntoViewIfNeeded()
  const mobileScreenshot = path.join(evidenceDir, 'infeasible-queue-mobile-360x800.png')
  await page.screenshot({ path: mobileScreenshot, fullPage: false, animations: 'disabled' })

  assert.deepEqual(pageErrors, [])
  assert.deepEqual(consoleErrors, [])
  for (const request of requests) {
    const requested = new URL(request.url)
    assert.equal(requested.hostname, '127.0.0.1')
    assert.ok([apiPort, webPort].includes(Number(requested.port)))
  }

  const screenshots = [desktopScreenshot, mobileScreenshot].map((screenshot) => ({
    file: path.basename(screenshot),
    viewport: screenshot.includes('desktop')
      ? { width: 1280, height: 720 } : { width: 360, height: 800 },
    sha256: createHash('sha256').update(readFileSync(screenshot)).digest('hex'),
  }))
  const impossible = planSet.candidates[0].plan.reservations.find(
    (item) => item.reservation_id === 'swap-tight-deadline',
  )
  evidence = {
    schema: 'swapgrid.advance36.s07.infeasible-queue.evidence.v1',
    browser: path.basename(browserPath),
    browser_version: browser.version(),
    run_id: runId,
    transport: 'real Microsoft Edge, loopback UI/API, temporary SQLite; browser requests restricted to loopback',
    providers_enabled: false,
    provider_calls: 0,
    synthetic: true,
    fixture: {
      pack_id: 'C',
      family: 'Y',
      starting_energy_kwh: beforeDecision.run.packs.find((item) => item.id === 'C').energy_kwh,
      capacity_kwh: beforeDecision.run.packs.find((item) => item.id === 'C').max_energy_kwh,
      max_charge_kw: beforeDecision.run.packs.find((item) => item.id === 'C').max_charge_kw,
      eta_charge: beforeDecision.run.packs.find((item) => item.id === 'C').eta_charge,
      step_hours: 0.25,
      max_reachable_energy_at_17_15_kwh: impossible.energy_at_deadline_kwh,
      required_energy_kwh: impossible.required_energy_kwh,
      shortfall_kwh: impossible.shortfall_kwh,
      reservation_feasible: impossible.feasible,
    },
    event: {
      command_id: eventCommand.command_id,
      status: eventCommand.status,
      snapshot_version: eventCommand.receipt.snapshot_version,
    },
    plan: {
      candidate_set_id: planSet.candidate_set_id,
      snapshot_version: planSet.snapshot_version,
      candidates: planSet.candidates.map((candidate) => ({
        criterion_id: candidate.criterion_id,
        import_kw: candidate.plan.action.import_kw,
        export_kw: candidate.plan.action.export_kw,
        reservation_feasible_count: candidate.service.reservation_feasible_count,
        reservation_count: candidate.service.reservation_count,
        reservation_shortfall_kwh: candidate.service.reservation_shortfall_kwh,
      })),
    },
    decision: {
      status: decision.status,
      fallback_code: decision.fallback_code,
      reason_codes: decision.reason_codes,
      decision_id: decision.decision_id,
      candidate_id: decision.candidate_id,
      visible_alerts: [
        'The Decisor abstained (ALL_CANDIDATES_INFEASIBLE)',
        'Every candidate fails the service feasibility gate',
        'No export is approved',
      ],
    },
    side_effects: {
      snapshot_version_before_decision: beforeDecision.run.snapshot_version,
      snapshot_version_after_decision: afterDecision.run.snapshot_version,
      cursor_before_decision: beforeDecision.run.cursor,
      cursor_after_decision: afterDecision.run.cursor,
      ledger_rows_before_decision: beforeDecision.run.ledger.length,
      ledger_rows_after_decision: afterDecision.run.ledger.length,
      step_post_count: requests.filter((request) => new URL(request.url).pathname.endsWith('/step')
        && request.method === 'POST').length,
      ...databaseCounts,
      trace_types: afterDecision.trace.items.map((item) => item.type),
    },
    keyboard,
    viewports,
    screenshots,
    browser_page_errors: pageErrors,
    browser_console_errors: consoleErrors,
    observed_request_origins: [...new Set(requests.map((request) => new URL(request.url).origin))],
  }
} catch (error) {
  const childOutput = [apiChild, viteChild]
    .filter(Boolean)
    .map((child) => `${child.taskName}:\n${child.recentOutput}`)
    .join('\n')
  failure = new Error(`${error instanceof Error ? error.stack : String(error)}\n${childOutput}`)
} finally {
  try {
    await context?.close()
    await browser?.close()
    await stopChild(viteChild)
    await stopChild(apiChild)
    const ports = [apiPort, webPort].filter(Number.isInteger)
    const remaining = []
    for (const port of ports) {
      if (await portIsOpen(port)) remaining.push(port)
    }
    if (remaining.length) {
      cleanupFailure = new Error(`Temporary listeners remain open: ${remaining.join(', ')}`)
    }
    if (evidence) {
      evidence.cleanup = { temporary_ports: ports, remaining_listeners: remaining, database_removed: true }
    }
  } catch (error) {
    cleanupFailure = error
  }
  try {
    rmSync(temporaryRoot, { recursive: true, force: true })
  } catch (error) {
    cleanupFailure ??= error
  }
}

if (failure) {
  console.error(failure.stack ?? String(failure))
  if (cleanupFailure) console.error('Cleanup failed:', cleanupFailure)
  process.exitCode = 1
} else if (cleanupFailure) {
  console.error('Cleanup failed:', cleanupFailure)
  process.exitCode = 1
} else if (!evidence) {
  console.error('E2E did not produce evidence.')
  process.exitCode = 1
} else {
  const screenshotEvidence = evidence.screenshots.map((item) => ({ ...item }))
  const databasePathWasTemporary = !existsSync(databasePath)
  evidence.cleanup.database_removed = databasePathWasTemporary
  assert.equal(databasePathWasTemporary, true)
  for (const item of screenshotEvidence) {
    assert.equal(createHash('sha256').update(readFileSync(path.join(evidenceDir, item.file))).digest('hex'), item.sha256)
  }
  const evidencePath = path.join(evidenceDir, 'evidence.json')
  writeFileSync(evidencePath, JSON.stringify(evidence, null, 2) + '\n', 'utf8')
  evidence.evidence_json_sha256 = createHash('sha256').update(readFileSync(evidencePath)).digest('hex')
  console.log(JSON.stringify(evidence, null, 2))
}
