import assert from 'node:assert/strict'
import { execFileSync, spawn } from 'node:child_process'
import { createHash } from 'node:crypto'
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
    ?? path.join(repoDir, 'docs', 'validation', 'advance-34-s10-solver-budget-evidence'),
)
const browserCandidates = [
  process.env.SWAPGRID_BROWSER_PATH,
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
].filter(Boolean)
const browserPath = browserCandidates.find((candidate) => existsSync(candidate))
assert.ok(browserPath, 'Set SWAPGRID_BROWSER_PATH to an installed Edge or Chrome executable.')
const vitePath = path.join(webDir, 'node_modules', 'vite', 'bin', 'vite.js')
assert.ok(existsSync(vitePath), 'Install the existing apps/web dependencies before this E2E.')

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
mkdirSync(evidenceDir, { recursive: true })
const temporaryRoot = mkdtempSync(path.join(os.tmpdir(), 'swapgrid-advance34-s10-'))
const databasePath = path.join(temporaryRoot, 'runs.sqlite3')
const injectionPath = path.join(temporaryRoot, 'timeout-injection.json')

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
        throw new Error(`Temporary service exited early (${child.exitCode}): ${child.taskName}\n${child.recentOutput}`)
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
      child.recentOutput = `${child.recentOutput}${chunk.toString()}`.slice(-5000)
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

async function waitForClosedPort(port) {
  for (let attempt = 0; attempt < 100; attempt += 1) {
    if (!await portIsOpen(port)) return true
    await new Promise((resolve) => setTimeout(resolve, 50))
  }
  return false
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

async function measureViewport(page) {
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

async function readRunAndTrace(page, apiOrigin, runId) {
  return page.evaluate(async ({ base, id }) => {
    const [runResponse, traceResponse] = await Promise.all([
      fetch(`${base}/v1/runs/${id}`, { credentials: 'include' }),
      fetch(`${base}/v1/runs/${id}/trace`, { credentials: 'include' }),
    ])
    if (!runResponse.ok || !traceResponse.ok) throw new Error('Could not read the temporary run state.')
    return { run: await runResponse.json(), trace: await traceResponse.json() }
  }, { base: apiOrigin, id: runId })
}

let browser
let context
let apiChild
let viteChild
let apiPort
let webPort
let apiOrigin
let webOrigin
let runId
const pageErrors = []
const consoleErrors = []
const expectedHttpErrors = []
const requests = []
let evidence

try {
  browser = await chromium.launch({ headless: true, executablePath: browserPath, env: isolatedEnvironment })
  apiPort = await freePort()
  webPort = await freePort()
  while (webPort === apiPort) webPort = await freePort()
  apiOrigin = `http://127.0.0.1:${apiPort}`
  webOrigin = `http://127.0.0.1:${webPort}`

  const pythonSource = [
    'from pathlib import Path',
    'import json',
    'from types import SimpleNamespace',
    'import mpc',
    'def timeout_response(*args, **kwargs):',
    '    options = kwargs.get("options", {})',
    `    Path(${JSON.stringify(injectionPath)}).write_text(json.dumps({"time_limit": options.get("time_limit"), "status": 1, "x_populated": True, "private_message": "PRIVATE_SOLVER_DIAGNOSTIC"}), encoding="utf-8")`,
    '    return SimpleNamespace(success=False, status=1, x=[0.0], fun=0.0, message="PRIVATE_SOLVER_DIAGNOSTIC")',
    'mpc.milp = timeout_response',
    'import uvicorn',
    'from api import create_app',
    `application = create_app(Path(${JSON.stringify(databasePath)}), app_profile="sqlite", web_origins=[${JSON.stringify(webOrigin)}])`,
    `uvicorn.run(application, host="127.0.0.1", port=${apiPort}, log_level="warning")`,
  ].join('\n')
  apiChild = launch('temporary-timeout-api', process.env.PYTHON ?? 'python', ['-c', pythonSource], {
    cwd: repoDir,
    env: isolatedEnvironment,
  })
  viteChild = launch('temporary-loopback-vite', process.execPath, [
    vitePath, '--host', '127.0.0.1', '--port', String(webPort), '--strictPort',
  ], { cwd: webDir, env: { ...isolatedEnvironment, VITE_API_BASE_URL: apiOrigin } })

  const children = [apiChild, viteChild]
  const ready = await waitForHttp(`${apiOrigin}/readyz`, children)
  assert.equal((await ready.json()).profile, 'sqlite')
  await waitForHttp(webOrigin, children)

  context = await browser.newContext({ viewport: { width: 1280, height: 720 } })
  const page = await context.newPage()
  page.on('pageerror', (error) => pageErrors.push(error.message))
  page.on('console', (message) => {
    if (message.type() === 'error') {
      if (message.text().includes('503 (Service Unavailable)')) expectedHttpErrors.push(message.text())
      else consoleErrors.push(message.text())
    }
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
  const createResponsePromise = page.waitForResponse((response) => {
    const url = new URL(response.url())
    return url.pathname === '/v1/runs' && response.request().method() === 'POST'
  })
  await page.getByRole('button', { name: 'Run the grid squeeze' }).click()
  const createResponse = await createResponsePromise
  assert.equal(createResponse.status(), 201)
  runId = (await createResponse.json()).run_id
  await page.getByText('Run created and stored by the local API.').waitFor({ state: 'visible' })
  await page.locator('input[name="dispatch-strategy"][value="mpc"]').check()

  const planButton = page.getByRole('button', { name: 'Plan MPC preview' })
  const planResponsePromise = page.waitForResponse((response) => {
    const url = new URL(response.url())
    return url.pathname.endsWith('/plan') && response.request().method() === 'POST'
  })
  await planButton.click()
  const planResponse = await planResponsePromise
  assert.equal(planResponse.status(), 503)
  const apiFailure = await planResponse.json()
  assert.equal(apiFailure.code, 'solver_budget_exceeded')
  assert.equal(apiFailure.details.solver.status, 'TIME_LIMIT')
  assert.equal(apiFailure.details.solver.time_limit_ms, 2000)
  assert.equal(typeof apiFailure.details.solver.elapsed_ms, 'number')
  assert.ok(apiFailure.details.solver.elapsed_ms >= 0)
  assert.equal(JSON.stringify(apiFailure).includes('PRIVATE_SOLVER_DIAGNOSTIC'), false)

  const alert = page.getByRole('alert')
  await alert.getByText('Solver budget reached').waitFor({ state: 'visible' })
  await assert.doesNotReject(alert.getByText(/TIME_LIMIT.*ms measured.*2000 ms per-solve limit/).waitFor({ state: 'visible' }))
  await assert.doesNotReject(alert.getByText(/This attempt stored no candidate or quote/).waitFor({ state: 'visible' }))
  const afterFailure = await readRunAndTrace(page, apiOrigin, runId)
  assert.equal(afterFailure.run.ledger.length, 0)
  assert.equal(afterFailure.trace.items.filter((item) => item.type === 'planner.unavailable').length, 1)
  assert.deepEqual(afterFailure.trace.items.find((item) => item.type === 'planner.unavailable').details.solver,
    apiFailure.details.solver)
  assert.equal(requests.some((url) => new URL(url).pathname.endsWith('/decision')), false)

  await planButton.scrollIntoViewIfNeeded()
  const keyboardFocus = await focusWithKeyboard(page, planButton)
  assert.equal(keyboardFocus.visible, true)
  assert.equal(keyboardFocus.outlineStyle, 'solid')
  assert.ok(Number.parseFloat(keyboardFocus.outlineWidth) >= 3)

  await alert.scrollIntoViewIfNeeded()
  const desktopViewport = await measureViewport(page)
  assert.deepEqual(desktopViewport.viewport, { width: 1280, height: 720 })
  assert.equal(desktopViewport.horizontalOverflow, false)
  const desktopScreenshot = path.join(evidenceDir, 'solver-timeout-desktop-1280x720.png')
  await page.screenshot({ path: desktopScreenshot, fullPage: false, animations: 'disabled' })

  await page.setViewportSize({ width: 360, height: 800 })
  await alert.scrollIntoViewIfNeeded()
  const mobileViewport = await measureViewport(page)
  assert.deepEqual(mobileViewport.viewport, { width: 360, height: 800 })
  assert.equal(mobileViewport.horizontalOverflow, false)
  const mobileScreenshot = path.join(evidenceDir, 'solver-timeout-mobile-360x800.png')
  await page.screenshot({ path: mobileScreenshot, fullPage: false, animations: 'disabled' })

  assert.deepEqual(pageErrors, [])
  assert.deepEqual(consoleErrors, [])
  assert.equal(expectedHttpErrors.length, 1)
  for (const requestUrl of requests) {
    const requested = new URL(requestUrl)
    assert.equal(requested.hostname, '127.0.0.1')
    assert.ok([apiPort, webPort].includes(Number(requested.port)))
  }

  const injected = JSON.parse(readFileSync(injectionPath, 'utf8'))
  assert.equal(injected.time_limit, 2.0)
  assert.equal(injected.status, 1)
  assert.equal(injected.x_populated, true)
  assert.equal(injected.private_message, 'PRIVATE_SOLVER_DIAGNOSTIC')

  await context.close()
  context = undefined
  await stopChild(apiChild)
  await stopChild(viteChild)
  const apiPortClosed = await waitForClosedPort(apiPort)
  const webPortClosed = await waitForClosedPort(webPort)
  assert.equal(apiPortClosed, true)
  assert.equal(webPortClosed, true)

  const databaseState = JSON.parse(execFileSync(process.env.PYTHON ?? 'python', ['-c', [
    'import json, sqlite3, sys',
    'connection = sqlite3.connect(sys.argv[1])',
    'run_id = sys.argv[2]',
    'state = json.loads(connection.execute("SELECT state_json FROM runs WHERE run_id = ?", (run_id,)).fetchone()[0])',
    'counts = {table: connection.execute(f"SELECT COUNT(*) FROM {table} WHERE run_id = ?", (run_id,)).fetchone()[0] for table in ("candidate_sets", "candidates", "decision_quotes")}',
    'print(json.dumps({"counts": counts, "ledger_rows": len(state["ledger"])}))',
    'connection.close()',
  ].join('\n'), databasePath, runId], {
    cwd: repoDir,
    env: isolatedEnvironment,
    encoding: 'utf8',
  }))
  assert.deepEqual(databaseState.counts, { candidate_sets: 0, candidates: 0, decision_quotes: 0 })
  assert.equal(databaseState.ledger_rows, 0)

  const screenshots = [desktopScreenshot, mobileScreenshot]
  evidence = {
    schema: 'swapgrid.advance34.s10.solver-budget.evidence.v1',
    browser: path.basename(browserPath),
    browser_version: browser.version(),
    base_commit: 'f2b7e82096708630a662dd085b592ffdc59167c5',
    synthetic: true,
    transport: 'Loopback UI and API with temporary SQLite; providers disabled; browser requests restricted to loopback.',
    run_id: runId,
    solver_injection: { test_process_only: true, ...injected },
    api_failure: apiFailure,
    state_after_failure: databaseState,
    trace_failure: afterFailure.trace.items.find((item) => item.type === 'planner.unavailable'),
    keyboard_focus: keyboardFocus,
    viewports: { desktop: desktopViewport, mobile: mobileViewport },
    screenshots: screenshots.map((file) => ({
      file: path.basename(file),
      sha256: createHash('sha256').update(readFileSync(file)).digest('hex'),
    })),
    browser_page_errors: pageErrors,
    browser_console_errors: consoleErrors,
    expected_api_failure_console_messages: expectedHttpErrors,
    observed_request_origins: [...new Set(requests.map((url) => new URL(url).origin))],
    provider_opt_in: false,
    provider_calls: 0,
    temporary_services: {
      api: { pid: apiChild.pid, exit_code: apiChild.exitCode, signal: apiChild.signalCode, port: apiPort, port_closed: apiPortClosed },
      web: { pid: viteChild.pid, exit_code: viteChild.exitCode, signal: viteChild.signalCode, port: webPort, port_closed: webPortClosed },
    },
  }
  writeFileSync(path.join(evidenceDir, 'evidence.json'), `${JSON.stringify(evidence, null, 2)}\n`, 'utf8')
  process.stdout.write(`${JSON.stringify(evidence, null, 2)}\n`)
} finally {
  if (context) await context.close().catch(() => {})
  if (browser) await browser.close().catch(() => {})
  await stopChild(apiChild)
  await stopChild(viteChild)
  rmSync(temporaryRoot, { recursive: true, force: true })
}
