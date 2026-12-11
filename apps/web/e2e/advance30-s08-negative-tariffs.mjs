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
    ?? path.join(repoDir, 'docs', 'validation', 'advance30-s08-e2e'),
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
const temporaryRoot = mkdtempSync(path.join(os.tmpdir(), 'swapgrid-advance30-s08-'))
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
  for (let index = 0; index < 180; index += 1) {
    await page.keyboard.press('Tab')
    if (await locator.evaluate((element) => element === document.activeElement)) {
      return locator.evaluate((element) => ({
        visible: element.matches(':focus-visible'),
        outlineStyle: getComputedStyle(element).outlineStyle,
        outlineWidth: getComputedStyle(element).outlineWidth,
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
    horizontalOverflow: Math.max(
      document.documentElement.scrollWidth,
      document.body.scrollWidth,
    ) > innerWidth,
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

let apiChild
let viteChild
let context
let browser
let cleanupFailure = null
let browserErrors = []
let requests = []
let lastPlanSet = null
let lastDecision = null
let apiPort
let webPort
let apiOrigin
let webOrigin
let viewportEvidence = {}
let keyboardEvidence = {}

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

  const webEnvironment = {
    ...childEnvironment,
    VITE_API_BASE_URL: apiOrigin,
  }
  viteChild = launch('temporary-loopback-vite', process.execPath, [
    vitePath, '--host', '127.0.0.1', '--port', String(webPort), '--strictPort',
  ], { cwd: webDir, env: webEnvironment })

  const children = [apiChild, viteChild]
  const ready = await waitForHttp(`${apiOrigin}/readyz`, children)
  const readyBody = await ready.json()
  assert.equal(readyBody.profile, 'sqlite')
  await waitForHttp(webOrigin, children)

  context = await browser.newContext({ viewport: { width: 1280, height: 720 } })
  const page = await context.newPage()
  page.on('pageerror', (error) => browserErrors.push(error.message))
  page.on('request', (request) => requests.push(request.url()))
  page.on('response', async (response) => {
    const url = new URL(response.url())
    if (url.origin === apiOrigin && url.pathname.endsWith('/plan')
        && response.request().method() === 'POST' && response.ok()) {
      lastPlanSet = await response.json()
    }
    if (url.origin === apiOrigin && url.pathname.endsWith('/decision')
        && response.request().method() === 'POST' && response.ok()) {
      lastDecision = await response.json()
    }
  })
  await page.route('**/*', async (route) => {
    const requested = new URL(route.request().url())
    if (!['127.0.0.1', 'localhost'].includes(requested.hostname)) {
      browserErrors.push(`Blocked non-loopback request: ${requested.origin}`)
      await route.abort('blockedbyclient')
      return
    }
    await route.continue()
  })

  await page.goto(webOrigin, { waitUntil: 'domcontentloaded' })
  await page.getByRole('button', { name: 'Run the grid squeeze' }).waitFor({ state: 'visible' })
  await page.getByRole('button', { name: 'Run the grid squeeze' }).click()
  await page.getByText('Run created and stored by the local API.').waitFor({ state: 'visible' })

  await page.getByRole('button', { name: 'Advance one step' }).click()
  await page.waitForFunction(() =>
    document.querySelector('.cursor-progress-label output')?.textContent === '1',
  )
  const beforeCorrection = await readRunAndTrace(page, apiOrigin)
  assert.equal(beforeCorrection.run.ledger.length, 1)
  assert.equal(beforeCorrection.run.ledger[0].buy_price_brl_per_kwh, 0.35)
  assert.equal(beforeCorrection.run.ledger[0].sell_price_brl_per_kwh, 0.20)

  const fillCorrection = async (offset, buy, sell) => {
    await page.getByLabel('Forecast interval offset').fill(String(offset))
    await page.getByLabel('Buy tariff (BRL/kWh)').fill(String(buy))
    await page.getByLabel('Sell tariff (BRL/kWh)').fill(String(sell))
    const button = page.getByRole('button', { name: 'Apply forecast correction' })
    const focus = await focusWithKeyboard(page, button)
    assert.equal(focus.visible, true)
    assert.equal(focus.outlineStyle, 'solid')
    keyboardEvidence.forecast_button = focus
    await page.keyboard.press('Enter')
    await page.getByText(/Forecast correction applied to the uncommitted interval/)
      .waitFor({ state: 'visible' })
  }

  await fillCorrection(0, -0.50, -0.25)
  assert.match(await page.locator('.cursor-tariffs').innerText(), /-R\$0\.50/)
  assert.match(await page.locator('.cursor-tariffs').innerText(), /-R\$0\.25/)
  await fillCorrection(1, 0, 0)
  await page.screenshot({
    path: path.join(evidenceDir, 'negative-price-desktop-1280x720.png'),
    fullPage: false,
  })
  viewportEvidence.negative_price_desktop = await measureOverflow(page)
  assert.equal(viewportEvidence.negative_price_desktop.viewport.width, 1280)
  assert.equal(viewportEvidence.negative_price_desktop.viewport.height, 720)
  assert.equal(viewportEvidence.negative_price_desktop.horizontalOverflow, false)

  await page.getByRole('radio', { name: /Rolling MPC/ }).check()
  await page.getByRole('button', { name: 'Plan MPC preview' }).click()
  await page.locator('.mpc-preview').waitFor({ state: 'visible' })
  assert.ok(lastPlanSet, 'The UI should receive a persisted MPC candidate set over local HTTP.')
  assert.ok(lastDecision, 'The UI should receive a local deterministic quote over HTTP.')
  assertExclusivePlanModes(lastPlanSet)
  const planBeforeWithdrawal = lastPlanSet

  await page.setViewportSize({ width: 360, height: 800 })
  const mobileBeforeWithdrawal = await measureOverflow(page)
  assert.equal(mobileBeforeWithdrawal.horizontalOverflow, false)
  viewportEvidence.forecast_mobile = mobileBeforeWithdrawal
  const withdrawButton = page.getByRole('button', {
    name: 'Withdraw future reservation swap-a',
  })
  const withdrawalFocus = await focusWithKeyboard(page, withdrawButton)
  assert.equal(withdrawalFocus.visible, true)
  assert.equal(withdrawalFocus.outlineStyle, 'solid')
  keyboardEvidence.withdraw_button_mobile = withdrawalFocus
  await page.keyboard.press('Enter')
  await page.getByText('Future reservation swap-a withdrawn; the original trace entry remains.')
    .waitFor({ state: 'visible' })
  await page.getByRole('button', { name: 'Withdraw future reservation swap-a' })
    .waitFor({ state: 'detached' })

  const afterWithdrawal = await readRunAndTrace(page, apiOrigin)
  assert.deepEqual(afterWithdrawal.run.ledger, beforeCorrection.run.ledger)
  assert.equal(afterWithdrawal.run.reservations.some((item) => item.id === 'swap-a'), false)
  assert.deepEqual(
    afterWithdrawal.trace.items.slice(0, beforeCorrection.trace.items.length),
    beforeCorrection.trace.items,
  )
  assert.ok(afterWithdrawal.trace.items.some((item) => item.type === 'forecast.corrected'))
  assert.ok(afterWithdrawal.trace.items.some((item) => item.type === 'reservation.withdrawn'))

  const oldDecision = await page.evaluate(async ({ base, runId, plan }) => {
    const response = await fetch(`${base}/v1/runs/${runId}/decision`, {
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
  }, {
    base: apiOrigin,
    runId: afterWithdrawal.run.run_id,
    plan: planBeforeWithdrawal,
  })
  assert.equal(oldDecision.status, 200)
  assert.equal(oldDecision.body.status, 'ABSTAIN')
  assert.equal(oldDecision.body.fallback_code, 'STALE_PLAN')

  lastPlanSet = null
  lastDecision = null
  await page.getByRole('button', { name: 'Plan MPC preview' }).click()
  await page.locator('.mpc-preview').waitFor({ state: 'visible' })
  assert.ok(lastPlanSet && lastDecision)
  assertExclusivePlanModes(lastPlanSet)

  const stepButton = page.getByRole('button', { name: 'Advance one step' })
  const stepFocus = await focusWithKeyboard(page, stepButton)
  assert.equal(stepFocus.visible, true)
  assert.equal(stepFocus.outlineStyle, 'solid')
  keyboardEvidence.advance_step_mobile = stepFocus
  await page.keyboard.press('Enter')
  await page.waitForFunction(() =>
    document.querySelector('.cursor-progress-label output')?.textContent === '2',
  )

  const afterCommit = await readRunAndTrace(page, apiOrigin)
  assert.equal(afterCommit.run.ledger.length, 2)
  assert.deepEqual(afterCommit.run.ledger[0], beforeCorrection.run.ledger[0])
  const correctedFact = afterCommit.run.ledger[1]
  assert.equal(correctedFact.buy_price_brl_per_kwh, -0.5)
  assert.equal(correctedFact.sell_price_brl_per_kwh, -0.25)
  assert.ok(Number.isFinite(correctedFact.margin_brl))
  assert.equal(correctedFact.import_kwh > 0 && correctedFact.export_kwh > 0, false)
  assert.deepEqual(
    afterCommit.run.tariff_overrides['2'],
    { buy_price_brl_per_kwh: 0, sell_price_brl_per_kwh: 0 },
  )
  assert.equal(afterCommit.run.ledger.some((entry) => entry.cursor === 2), false)
  assert.match(await page.locator('.cursor-tariffs').innerText(), /R\$0\.00/)
  assert.match(await page.locator('.ledger-entry').last().innerText(), /-R\$0\.50/)
  assert.match(await page.locator('.ledger-entry').last().innerText(), /-R\$0\.25/)

  await page.setViewportSize({ width: 1280, height: 720 })
  await page.evaluate(() => window.scrollTo(0, 0))
  viewportEvidence.result_desktop = await measureOverflow(page)
  assert.equal(viewportEvidence.result_desktop.horizontalOverflow, false)
  await page.screenshot({
    path: path.join(evidenceDir, 'result-desktop-1280x720.png'),
    fullPage: false,
  })

  await page.setViewportSize({ width: 360, height: 800 })
  await page.evaluate(() => window.scrollTo(0, 0))
  viewportEvidence.result_mobile = await measureOverflow(page)
  assert.equal(viewportEvidence.result_mobile.horizontalOverflow, false)
  await page.screenshot({
    path: path.join(evidenceDir, 'result-mobile-360x800.png'),
    fullPage: false,
  })
  assert.deepEqual(browserErrors, [])
  for (const requestUrl of requests) {
    const requested = new URL(requestUrl)
    assert.equal(requested.hostname, '127.0.0.1')
    assert.ok([apiPort, webPort].includes(Number(requested.port)))
  }

  const evidence = {
    browser: path.basename(browserPath),
    browser_version: browser.version(),
    transport: 'local loopback API and Vite; temporary SQLite; no provider call',
    api_port: apiPort,
    web_port: webPort,
    scenario: {
      prior_ledger_rows_preserved: JSON.stringify(afterCommit.run.ledger[0])
        === JSON.stringify(beforeCorrection.run.ledger[0]),
      trace_prefix_preserved: afterWithdrawal.trace.items
        .slice(0, beforeCorrection.trace.items.length)
        .every((item, index) => JSON.stringify(item) === JSON.stringify(beforeCorrection.trace.items[index])),
      buy_tariff_brl_per_kwh: correctedFact.buy_price_brl_per_kwh,
      sell_tariff_brl_per_kwh: correctedFact.sell_price_brl_per_kwh,
      projected_zero_tariff_remains_uncommitted: afterCommit.run.tariff_overrides['2'],
      withdrawn_reservation: 'swap-a',
      old_decision_fallback: oldDecision.body.fallback_code,
      site_import_export_simultaneous: false,
      pack_charge_discharge_simultaneous: false,
    },
    keyboard: keyboardEvidence,
    viewports: viewportEvidence,
    uncaught_page_errors: browserErrors,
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
