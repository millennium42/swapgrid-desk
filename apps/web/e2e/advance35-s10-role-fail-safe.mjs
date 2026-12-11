import assert from 'node:assert/strict'
import { spawn, execFileSync } from 'node:child_process'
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
    ?? path.join(repoDir, 'docs', 'validation', 'advance-35-s10-role-fail-safe-evidence'),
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
  MODEL_ROUTE: 'deterministic',
  PYTHONUTF8: '1',
  LIVE_PROVIDER_OPT_IN: 'false',
  LIVE_PROVIDERS_ENABLED: 'false',
  GROQ_ADVISOR_ENABLED: 'false',
  CLOUDFLARE_ADVISOR_ENABLED: 'false',
}
mkdirSync(evidenceDir, { recursive: true })
const temporaryRoot = mkdtempSync(path.join(os.tmpdir(), 'swapgrid-advance35-s10-'))
const databasePath = path.join(temporaryRoot, 'runs.sqlite3')
const injectionPath = path.join(temporaryRoot, 'role-output-injection.json')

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
  throw new Error('The evaluation retry control was not reachable with Tab.')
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

const roles = ['market', 'service', 'health_capacity', 'decision']
const roleLabels = {
  market: 'Market',
  service: 'Swap service',
  health_capacity: 'Health and capacity',
  decision: 'Decisor',
}
const failureModes = ['missing', 'incomplete', 'wrong_hash', 'wrong_snapshot', 'invalid_evidence']

let browser
let context
let apiChild
let viteChild
let apiPort
let webPort
let apiOrigin
let webOrigin
let runId
let createRunBody
const pageErrors = []
const consoleErrors = []
const observedRequests = []
const matrixRunIds = []
let firstFailureEvidence
let matrixEvidence = []
let recoveryEvidence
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
    'import api',
    `database_path = Path(${JSON.stringify(databasePath)})`,
    `injection_path = Path(${JSON.stringify(injectionPath)})`,
    'original_evaluate_round_role = api._evaluate_round_role',
    'missing_field = {"market": "evidence_ids", "service": "risk_codes", "health_capacity": "evidence_ids"}',
    'def synthetic_decision(run_id):',
    '    with api.Store(database_path).connection() as connection:',
    '        row = api._row_or_404(connection, str(run_id))',
    '        version = int(row["snapshot_version"])',
    '        digest = api._evaluation_round_input_hash(str(run_id), row)',
    '    return {"contract_version": "evaluation-decision.v1", "source": "LOCAL_DETERMINISTIC_POLICY",',
    '        "snapshot_version": version, "input_hash": digest, "candidate_set_hash": None,',
    '        "candidate_ids": [], "selected_candidate_id": None, "candidate_count": 0,',
    '        "status": "ABSTAIN", "decision": "ABSTAIN", "recommended_action": None,',
    '        "preview_only": True, "reason_codes": ["PLAN_ABSENT"],',
    '        "evidence_ids": ["decision.snapshot.version"]}',
    'def synthetic_evaluate_round_role(role, run_id, handlers):',
    '    try:',
    '        injection = json.loads(injection_path.read_text(encoding="utf-8"))',
    '    except (FileNotFoundError, json.JSONDecodeError):',
    '        injection = {"role": None, "mode": "none"}',
    '    mode = injection.get("mode")',
    '    target_role = injection.get("role")',
    '    if mode == "all_missing":',
    '        return {}',
    '    if role != target_role:',
    '        return original_evaluate_round_role(role, run_id, handlers)',
    '    if mode == "missing":',
    '        return {}',
    '    if role == "decision":',
    '        result = synthetic_decision(run_id)',
    '        if mode == "incomplete":',
    '            return {"contract_version": "evaluation-decision.v1"}',
    '    else:',
    '        result = dict(handlers[role](run_id))',
    '        if mode == "incomplete":',
    '            result.pop(missing_field[role], None)',
    '    if mode == "wrong_hash":',
    '        result["input_hash"] = "0" * 64',
    '    elif mode == "wrong_snapshot":',
    '        result["snapshot_version"] = int(result["snapshot_version"]) + 1',
    '    elif mode == "invalid_evidence":',
    '        result["evidence_ids"] = ["untrusted.synthetic.evidence"]',
    '    return result',
    'api._evaluate_round_role = synthetic_evaluate_round_role',
    `application = api.create_app(database_path, app_profile="sqlite", web_origins=[${JSON.stringify(webOrigin)}])`,
    'import uvicorn',
    `uvicorn.run(application, host="127.0.0.1", port=${apiPort}, log_level="warning")`,
  ].join('\n')
  apiChild = launch('temporary-role-fail-safe-api', process.env.PYTHON ?? 'python', ['-c', pythonSource], {
    cwd: repoDir,
    env: isolatedEnvironment,
  })
  viteChild = launch('temporary-loopback-vite', process.execPath, [
    vitePath, '--host', '127.0.0.1', '--port', String(webPort), '--strictPort',
  ], { cwd: webDir, env: { ...isolatedEnvironment, VITE_API_BASE_URL: apiOrigin } })

  const children = [apiChild, viteChild]
  const ready = await waitForHttp(`${apiOrigin}/readyz`, children)
  const readiness = await ready.json()
  assert.equal(readiness.profile, 'sqlite')
  await waitForHttp(webOrigin, children)

  context = await browser.newContext({ viewport: { width: 1280, height: 720 } })
  const page = await context.newPage()
  page.on('pageerror', (error) => pageErrors.push(error.message))
  page.on('console', (message) => {
    if (message.type() === 'error') consoleErrors.push(message.text())
  })
  page.on('request', (request) => {
    observedRequests.push({ url: request.url(), method: request.method() })
    const requested = new URL(request.url())
    if (request.method() === 'POST' && requested.pathname === '/v1/runs') {
      createRunBody = JSON.parse(request.postData() ?? '{}')
    }
  })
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
  assert.ok(createRunBody)
  runId = (await createResponse.json()).run_id
  await page.getByRole('heading', { name: 'Coordinated evaluation round' }).waitFor({ state: 'visible' })
  const initialState = await readRunAndTrace(page, apiOrigin, runId)

  writeFileSync(injectionPath, JSON.stringify({ role: '*', mode: 'all_missing' }), 'utf8')
  const roundButton = page.getByRole('button', { name: 'Start evaluation round' })
  const firstRoundRequestIndex = observedRequests.length
  const firstRoundResponsePromise = page.waitForResponse((response) => {
    const url = new URL(response.url())
    return url.pathname === `/v1/runs/${runId}/evaluation-round`
      && response.request().method() === 'POST'
  })
  await roundButton.click()
  const firstRoundResponse = await firstRoundResponsePromise
  assert.equal(firstRoundResponse.status(), 200)
  const firstRound = await firstRoundResponse.json()
  assert.equal(firstRound.status, 'retry')
  assert.deepEqual(firstRound.pending_roles, roles.filter((role) => role !== 'decision'))
  assert.deepEqual(firstRound.roles.map((item) => item.status), ['retry', 'retry', 'retry', 'pending'])
  for (const role of firstRound.roles) {
    assert.equal(role.brief, null)
    const card = page.locator('.evaluation-role-card').filter({ hasText: roleLabels[role.role] })
    if (role.role === 'decision') {
      assert.equal(role.failure_code, null)
      await card.locator('.evaluation-role-status').getByText('pending', { exact: true }).waitFor({ state: 'visible' })
      await card.getByText('Waiting for a saved checkpoint.').waitFor({ state: 'visible' })
    } else {
      assert.equal(role.failure_code, 'invalid_response')
      await card.locator('.evaluation-role-status').getByText('retry', { exact: true }).waitFor({ state: 'visible' })
      await card.getByText(/Will retry this role · invalid_response/).waitFor({ state: 'visible' })
    }
  }

  const failedState = await readRunAndTrace(page, apiOrigin, runId)
  assert.deepEqual(failedState.run, initialState.run)
  assert.equal(failedState.run.ledger.length, 0)
  const firstRetryEvents = failedState.trace.items.filter(
    (item) => item.seq > initialState.trace.items.length,
  )
  assert.deepEqual(firstRetryEvents.map((item) => item.type), [
    'evaluation.role.retry', 'evaluation.role.retry', 'evaluation.role.retry',
  ])
  assert.deepEqual(firstRetryEvents.map((item) => item.details.role), roles.slice(0, 3))
  assert.equal(firstRetryEvents.some((item) => item.type === 'plan.set_created'), false)
  assert.equal(observedRequests.slice(firstRoundRequestIndex).some((request) => {
    const url = new URL(request.url)
    return request.method === 'POST' && ['/plan', '/decision'].some((suffix) => url.pathname.endsWith(suffix))
  }), false)
  const failedRoundRead = await page.evaluate(async ({ base, id }) => {
    const response = await fetch(`${base}/v1/runs/${id}/evaluation-round`, { credentials: 'include' })
    if (!response.ok) throw new Error('The retry round could not be read back.')
    return (await response.json()).round
  }, { base: apiOrigin, id: runId })
  assert.deepEqual(failedRoundRead, firstRound)
  firstFailureEvidence = {
    status: firstRound.status,
    pending_roles: firstRound.pending_roles,
    roles: firstRound.roles.map((item) => ({
      role: item.role,
      status: item.status,
      failure_code: item.failure_code,
      brief_saved: item.brief !== null,
    })),
    retry_trace_events: firstRetryEvents.map((item) => ({ type: item.type, details: item.details })),
    run_snapshot_unchanged: JSON.stringify(initialState.run) === JSON.stringify(failedState.run),
    no_plan_or_decision_requests: !observedRequests.slice(firstRoundRequestIndex).some((request) => {
      const url = new URL(request.url)
      return request.method === 'POST' && ['/plan', '/decision'].some((suffix) => url.pathname.endsWith(suffix))
    }),
  }

  const resumeButton = page.getByRole('button', { name: 'Resume pending roles' })
  const keyboardFocus = await focusWithKeyboard(page, resumeButton)
  assert.equal(keyboardFocus.visible, true)
  assert.equal(keyboardFocus.outlineStyle, 'solid')
  assert.ok(Number.parseFloat(keyboardFocus.outlineWidth) >= 3)
  await page.locator('.evaluation-round-panel').scrollIntoViewIfNeeded()
  const desktopViewport = await measureViewport(page)
  assert.deepEqual(desktopViewport.viewport, { width: 1280, height: 720 })
  assert.equal(desktopViewport.horizontalOverflow, false)
  const desktopScreenshot = path.join(evidenceDir, 'incomplete-roles-desktop-1280x720.png')
  await page.screenshot({ path: desktopScreenshot, fullPage: false, animations: 'disabled' })

  await page.setViewportSize({ width: 360, height: 800 })
  await page.locator('.evaluation-round-panel').scrollIntoViewIfNeeded()
  const mobileViewport = await measureViewport(page)
  assert.deepEqual(mobileViewport.viewport, { width: 360, height: 800 })
  assert.equal(mobileViewport.horizontalOverflow, false)
  const mobileFocus = await focusWithKeyboard(page, resumeButton)
  assert.equal(mobileFocus.visible, true)
  const mobileScreenshot = path.join(evidenceDir, 'incomplete-roles-mobile-360x800.png')
  await page.screenshot({ path: mobileScreenshot, fullPage: false, animations: 'disabled' })

  for (const role of roles) {
    for (const mode of failureModes) {
      writeFileSync(injectionPath, JSON.stringify({ role, mode }), 'utf8')
      const runResult = await page.evaluate(async ({ base, body }) => {
        const createdResponse = await fetch(`${base}/v1/runs`, {
          method: 'POST', credentials: 'include',
          headers: { 'content-type': 'application/json' }, body: JSON.stringify(body),
        })
        if (!createdResponse.ok) throw new Error(`Synthetic run creation failed: HTTP ${createdResponse.status}`)
        const created = await createdResponse.json()
        const runResponse = await fetch(`${base}/v1/runs/${created.run_id}`, { credentials: 'include' })
        const traceResponse = await fetch(`${base}/v1/runs/${created.run_id}/trace`, { credentials: 'include' })
        if (!runResponse.ok || !traceResponse.ok) throw new Error('Could not read the new synthetic run.')
        const before = { run: await runResponse.json(), trace: await traceResponse.json() }
        const evaluationResponse = await fetch(`${base}/v1/runs/${created.run_id}/evaluation-round`, {
          method: 'POST', credentials: 'include',
          headers: { 'content-type': 'application/json' }, body: '{}',
        })
        if (!evaluationResponse.ok) throw new Error(`Synthetic evaluation failed: HTTP ${evaluationResponse.status}`)
        const round = await evaluationResponse.json()
        const [afterRunResponse, afterTraceResponse, savedRoundResponse] = await Promise.all([
          fetch(`${base}/v1/runs/${created.run_id}`, { credentials: 'include' }),
          fetch(`${base}/v1/runs/${created.run_id}/trace`, { credentials: 'include' }),
          fetch(`${base}/v1/runs/${created.run_id}/evaluation-round`, { credentials: 'include' }),
        ])
        if (!afterRunResponse.ok || !afterTraceResponse.ok || !savedRoundResponse.ok) {
          throw new Error('Could not read the saved synthetic failure state.')
        }
        return {
          run_id: created.run_id,
          before,
          round,
          after_run: await afterRunResponse.json(),
          after_trace: await afterTraceResponse.json(),
          saved_round: (await savedRoundResponse.json()).round,
        }
      }, { base: apiOrigin, body: createRunBody })
      matrixRunIds.push(runResult.run_id)
      assert.deepEqual(runResult.after_run, runResult.before.run)
      assert.deepEqual(runResult.saved_round, runResult.round)
      assert.equal(runResult.after_run.ledger.length, 0)

      const failed = runResult.round.roles.find((item) => item.role === role)
      const staleDecision = role === 'decision' && ['wrong_hash', 'wrong_snapshot'].includes(mode)
      const expectedStatus = staleDecision ? 'stale' : 'retry'
      const expectedFailureCode = staleDecision ? 'snapshot_changed' : 'invalid_response'
      assert.equal(runResult.round.status, staleDecision ? 'stale' : 'retry', `${role}/${mode}`)
      assert.equal(failed.status, expectedStatus, `${role}/${mode}`)
      assert.equal(failed.failure_code, expectedFailureCode, `${role}/${mode}`)
      assert.equal(failed.brief, null, `${role}/${mode} must not persist an invalid assessment`)
      assert.ok(runResult.round.pending_roles.includes(role), `${role}/${mode} must remain visibly unresolved`)

      const newEvents = runResult.after_trace.items.filter(
        (item) => item.seq > runResult.before.trace.items.length,
      )
      assert.ok(newEvents.some((item) => item.type === (staleDecision
        ? 'evaluation.role.stale' : 'evaluation.role.retry')
        && item.details.role === role
        && item.details.failure_code === expectedFailureCode), `${role}/${mode} needs a safe role trace`)
      assert.equal(newEvents.some((item) => [
        'plan.set_created', 'decision.quote_issued', 'run.committed',
      ].includes(item.type)), false, `${role}/${mode} must not create downstream decision effects`)
      matrixEvidence.push({
        role,
        mode,
        round_status: runResult.round.status,
        failure_code: failed.failure_code,
        role_states: runResult.round.roles.map((item) => ({
          role: item.role,
          status: item.status,
          failure_code: item.failure_code,
          has_brief: item.brief !== null,
        })),
        trace_events: newEvents.map((item) => ({ type: item.type, details: item.details })),
        run_snapshot_unchanged: JSON.stringify(runResult.before.run) === JSON.stringify(runResult.after_run),
        persisted_round_matches_response: JSON.stringify(runResult.saved_round) === JSON.stringify(runResult.round),
      })
    }
  }

  writeFileSync(injectionPath, JSON.stringify({ role: null, mode: 'none' }), 'utf8')
  const recoveryResponsePromise = page.waitForResponse((response) => {
    const url = new URL(response.url())
    return url.pathname === `/v1/runs/${runId}/evaluation-round`
      && response.request().method() === 'POST'
  })
  await resumeButton.click()
  const recoveryResponse = await recoveryResponsePromise
  assert.equal(recoveryResponse.status(), 200)
  const recoveredRound = await recoveryResponse.json()
  assert.equal(recoveredRound.status, 'complete')
  assert.deepEqual(recoveredRound.pending_roles, [])
  for (const role of recoveredRound.roles) {
    assert.equal(role.status, 'completed')
    assert.ok(role.brief)
  }
  await page.getByText(/Round complete.*snapshot v0/).waitFor({ state: 'visible' })
  const recoveredState = await readRunAndTrace(page, apiOrigin, runId)
  assert.deepEqual(recoveredState.run, initialState.run)
  const recoveryEvents = recoveredState.trace.items.filter(
    (item) => item.seq > failedState.trace.items.length,
  )
  assert.deepEqual(recoveryEvents.map((item) => item.type), ['plan.set_created'])
  recoveryEvidence = {
    status: recoveredRound.status,
    pending_roles: recoveredRound.pending_roles,
    roles_completed: recoveredRound.roles.map((item) => item.role),
    recovery_trace_events: recoveryEvents.map((item) => item.type),
    run_ledger_unchanged: JSON.stringify(recoveredState.run) === JSON.stringify(initialState.run),
  }

  assert.deepEqual(pageErrors, [])
  assert.deepEqual(consoleErrors, [])
  for (const request of observedRequests) {
    const requested = new URL(request.url)
    assert.equal(requested.hostname, '127.0.0.1')
    assert.ok([apiPort, webPort].includes(Number(requested.port)))
  }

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
    'run_ids = json.loads(sys.argv[2])',
    'counts = {}',
    'for run_id in run_ids:',
    '    counts[run_id] = {table: connection.execute(f"SELECT COUNT(*) FROM {table} WHERE run_id = ?", (run_id,)).fetchone()[0] for table in ("candidate_sets", "candidates", "decision_quotes")}',
    '    state_json = connection.execute("SELECT state_json FROM runs WHERE run_id = ?", (run_id,)).fetchone()[0]',
    '    counts[run_id]["ledger_rows"] = len(json.loads(state_json)["ledger"])',
    'provider_calls = connection.execute("SELECT COUNT(*) FROM model_provider_attempts").fetchone()[0]',
    'print(json.dumps({"runs": counts, "provider_calls": provider_calls}))',
    'connection.close()',
  ].join('\n'), databasePath, JSON.stringify([runId, ...matrixRunIds])], {
    cwd: repoDir,
    env: isolatedEnvironment,
    encoding: 'utf8',
  }))
  assert.equal(databaseState.provider_calls, 0)
  const recoveredDecision = recoveredRound.roles.find((item) => item.role === 'decision').brief.assessment
  assert.equal(databaseState.runs[runId].candidate_sets, 1)
  assert.equal(databaseState.runs[runId].candidates, recoveredDecision.candidate_count)
  assert.equal(databaseState.runs[runId].decision_quotes, recoveredDecision.decision === 'QUOTE' ? 1 : 0)
  assert.equal(databaseState.runs[runId].ledger_rows, 0)
  for (const matrixRunId of matrixRunIds) {
    assert.deepEqual(databaseState.runs[matrixRunId], {
      candidate_sets: 0, candidates: 0, decision_quotes: 0, ledger_rows: 0,
    })
  }

  const screenshots = [desktopScreenshot, mobileScreenshot]
  evidence = {
    schema: 'swapgrid.advance35.s10.role-fail-safe.evidence.v1',
    browser: path.basename(browserPath),
    browser_version: browser.version(),
    base_commit: '9e0ad19adab60b7c8bcc996b3f2977602d7ef564',
    synthetic: true,
    transport: 'Loopback UI and API with temporary SQLite; deterministic local handlers; providers disabled; browser requests restricted to loopback.',
    visible_run_id: runId,
    first_failure: firstFailureEvidence,
    role_case_count: matrixEvidence.length,
    role_cases: matrixEvidence,
    recovery: recoveryEvidence,
    state_after_failure: databaseState,
    keyboard_focus: { desktop: keyboardFocus, mobile: mobileFocus },
    viewports: { desktop: desktopViewport, mobile: mobileViewport },
    screenshots: screenshots.map((file) => ({
      file: path.basename(file),
      sha256: createHash('sha256').update(readFileSync(file)).digest('hex'),
    })),
    browser_page_errors: pageErrors,
    browser_console_errors: consoleErrors,
    observed_request_origins: [...new Set(observedRequests.map((item) => new URL(item.url).origin))],
    provider_opt_in: false,
    provider_calls: databaseState.provider_calls,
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
