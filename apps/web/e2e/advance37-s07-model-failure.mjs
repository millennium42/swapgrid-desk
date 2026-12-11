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
const evidenceDir = path.resolve(process.env.SWAPGRID_E2E_EVIDENCE_DIR
  ?? path.join(repoDir, 'docs', 'validation', 'advance-37-s07-model-failure-evidence'))
const browserPath = [process.env.SWAPGRID_BROWSER_PATH,
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe']
  .find((item) => item && existsSync(item))
assert.ok(browserPath && /msedge\.exe$/i.test(path.basename(browserPath)))
mkdirSync(evidenceDir, { recursive: true })
const root = mkdtempSync(path.join(os.tmpdir(), 'swapgrid-advance37-s07-'))
const dbPath = path.join(root, 'runs.sqlite3')
const children = []
const ports = []
const requests = []
const errors = []
let browser
let context
let evidence

async function port() {
  const server = net.createServer()
  await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) })
  const result = server.address().port
  await new Promise((resolve, reject) => server.close((error) => error ? reject(error) : resolve()))
  return result
}
function launch(command, args, env, cwd = repoDir) {
  const child = spawn(command, args, { cwd, env, stdio: ['ignore', 'pipe', 'pipe'] })
  child.output = ''
  for (const stream of [child.stdout, child.stderr]) stream.on('data', (chunk) => { child.output = (child.output + chunk).slice(-5000) })
  children.push(child)
  return child
}
async function ready(url) {
  for (let i = 0; i < 100; i += 1) {
    try { if ((await fetch(url)).ok) return } catch {}
    await new Promise((resolve) => setTimeout(resolve, 150))
  }
  throw new Error('Service failed to start: ' + url + '\n' + children.map((item) => item.output).join('\n'))
}
async function focus(page, locator) {
  await page.evaluate(() => document.activeElement instanceof HTMLElement && document.activeElement.blur())
  for (let i = 0; i < 220; i += 1) {
    await page.keyboard.press('Tab')
    if (await locator.evaluate((node) => node === document.activeElement)) {
      return locator.evaluate((node) => ({ visible: node.matches(':focus-visible'),
        outlineStyle: getComputedStyle(node).outlineStyle, outlineWidth: getComputedStyle(node).outlineWidth }))
    }
  }
  throw new Error('Round button unreachable by keyboard.')
}
const measure = (page) => page.evaluate(() => ({ viewport: { width: innerWidth, height: innerHeight },
  documentWidth: document.documentElement.scrollWidth, bodyWidth: document.body.scrollWidth,
  horizontalOverflow: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) > innerWidth }))
async function stop(child) {
  if (!child || child.exitCode !== null) return
  const done = new Promise((resolve) => child.once('exit', resolve))
  child.kill()
  await Promise.race([done, new Promise((resolve) => setTimeout(resolve, 5000))])
}

try {
  const apiPort = await port()
  const webPort = await port()
  ports.push(apiPort, webPort)
  const apiEnv = { PATH: process.env.PATH ?? process.env.Path ?? '',
    SystemRoot: process.env.SystemRoot ?? process.env.SYSTEMROOT ?? '',
    WINDIR: process.env.WINDIR ?? process.env.SystemRoot ?? '', TEMP: os.tmpdir(), TMP: os.tmpdir(),
    PATHEXT: process.env.PATHEXT ?? '.COM;.EXE;.BAT;.CMD', APP_PROFILE: 'sqlite', PYTHONUTF8: '1',
    DATABASE_PATH: dbPath, API_PORT: String(apiPort), LIVE_PROVIDER_OPT_IN: 'false',
    LIVE_PROVIDERS_ENABLED: 'false', GROQ_ADVISOR_ENABLED: 'false',
    CLOUDFLARE_ADVISOR_ENABLED: 'false', MODEL_ROUTE: 'deterministic' }
  launch(process.env.PYTHON ?? 'python', ['scripts/s07_model_failure_e2e_server.py'], apiEnv)
  launch(process.execPath, [path.join(webDir, 'node_modules/vite/bin/vite.js'), '--host', '127.0.0.1',
    '--port', String(webPort), '--strictPort'],
  { ...process.env, VITE_DEV_API_TARGET: 'http://127.0.0.1:' + apiPort }, webDir)
  const origin = 'http://127.0.0.1:' + webPort
  await Promise.all([ready('http://127.0.0.1:' + apiPort + '/readyz'), ready(origin)])
  browser = await chromium.launch({ headless: true, executablePath: browserPath })
  context = await browser.newContext({ viewport: { width: 1280, height: 720 } })
  const page = await context.newPage()
  page.on('pageerror', (error) => errors.push(error.message))
  page.on('console', (message) => { if (message.type() === 'error') errors.push(message.text()) })
  page.on('request', (request) => requests.push({ url: request.url(), method: request.method() }))
  await page.goto(origin, { waitUntil: 'domcontentloaded' })
  await page.getByRole('button', { name: 'Run the grid squeeze' }).click()
  await page.getByText('Run created and stored by the local API.').waitFor({ state: 'visible' })
  const runId = await page.evaluate(() => sessionStorage.getItem('swapgrid-run-id'))
  const before = await page.evaluate(async (id) => (await fetch('/v1/runs/' + id)).json(), runId)
  const plan = await page.evaluate(async () => {
    const id = sessionStorage.getItem('swapgrid-run-id')
    const r = await fetch('/v1/runs/' + id + '/plan', { method: 'POST', headers: { 'content-type': 'application/json' }, body: '{}' })
    return { status: r.status, body: await r.json() }
  })
  assert.equal(plan.status, 201)
  const quote = await page.evaluate(async (set) => {
    const id = sessionStorage.getItem('swapgrid-run-id')
    const r = await fetch('/v1/runs/' + id + '/decision', { method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ snapshot_version: set.snapshot_version, candidate_set_id: set.candidate_set_id,
        candidate_ids: set.candidate_ids, candidate_hashes: set.candidate_hashes,
        input_hash: set.input_hash, candidate_set_hash: set.candidate_set_hash }) })
    return { status: r.status, body: await r.json() }
  }, plan.body)
  assert.equal(quote.status, 200)
  assert.equal(quote.body.decision, 'QUOTE')
  const roundButton = page.getByRole('button', { name: 'Start evaluation round' })
  const keyboardDesktop = await focus(page, roundButton)
  assert.equal(keyboardDesktop.visible, true)
  assert.equal(keyboardDesktop.outlineStyle, 'solid')
  const requestsBeforeHold = requests.length
  await roundButton.click()
  await page.getByText('Model unavailable · HOLD at 0 kW export').waitFor({ state: 'visible' })
  await page.getByText(/No model provider completed the assessment/).waitFor({ state: 'visible' })
  const after = await page.evaluate(async (id) => (await fetch('/v1/runs/' + id)).json(), runId)
  assert.equal(after.snapshot_version, before.snapshot_version)
  assert.equal(after.cursor, before.cursor)
  assert.deepEqual(after.ledger, [])
  assert.equal(await page.getByRole('button', { name: 'Advance one step' }).isDisabled(), true)
  assert.equal(await page.getByRole('button', { name: 'Plan MPC preview' }).count(), 0)
  const actionsAfterHold = requests.slice(requestsBeforeHold).filter((item) => {
    const endpoint = new URL(item.url).pathname
    return item.method === 'POST'
      && ['/plan', '/decision', '/step'].some((suffix) => endpoint.endsWith(suffix))
  })
  assert.deepEqual(actionsAfterHold, [])
  const desktop = await measure(page)
  assert.deepEqual(desktop.viewport, { width: 1280, height: 720 })
  assert.equal(desktop.horizontalOverflow, false)
  const desktopFile = path.join(evidenceDir, 'model-failure-desktop-1280x720.png')
  await page.screenshot({ path: desktopFile, fullPage: false, animations: 'disabled' })
  await page.setViewportSize({ width: 360, height: 800 })
  const keyboardMobile = await focus(page, page.getByRole('button', { name: 'Reuse saved round' }))
  assert.equal(keyboardMobile.visible, true)
  assert.equal(keyboardMobile.outlineStyle, 'solid')
  const mobile = await measure(page)
  assert.deepEqual(mobile.viewport, { width: 360, height: 800 })
  assert.equal(mobile.horizontalOverflow, false)
  const mobileFile = path.join(evidenceDir, 'model-failure-mobile-360x800.png')
  await page.screenshot({ path: mobileFile, fullPage: false, animations: 'disabled' })
  const query = "import json,sqlite3,sys;c=sqlite3.connect(sys.argv[1]);print(json.dumps({'quotes':c.execute('SELECT status,COUNT(*) FROM decision_quotes WHERE run_id=? GROUP BY status',(sys.argv[2],)).fetchall(),'steps':c.execute('SELECT COUNT(*) FROM commands WHERE run_id=? AND operation=?',(sys.argv[2],'step')).fetchone()[0]}))"
  const dbRun = spawnSync(process.env.PYTHON ?? 'python', ['-c', query, dbPath, runId], { encoding: 'utf8' })
  assert.equal(dbRun.status, 0, dbRun.stderr)
  const db = JSON.parse(dbRun.stdout)
  assert.deepEqual(db.quotes, [['invalidated', 1]])
  assert.equal(db.steps, 0)
  assert.deepEqual(errors, [])
  const origins = [...new Set(requests.map((item) => new URL(item.url).origin))]
  assert.deepEqual(origins, [origin])
  evidence = { schema: 'swapgrid.advance37.s07.model-failure.evidence.v1',
    browser: 'Microsoft Edge', browser_version: browser.version(),
    transport: 'loopback UI/API, temporary SQLite; providers disabled and no provider calls',
    model_unavailable_injected: 'deterministic fallback stub', run_id: runId,
    state: { snapshot_version_before: before.snapshot_version,
      snapshot_version_after: after.snapshot_version,
      cursor_before: before.cursor, cursor_after: after.cursor },
    fallback: { mode: 'HOLD', effective_export_kw: 0, reason_code: 'MODEL_UNAVAILABLE',
      post_hold_dispatch_requests: actionsAfterHold.length, step_commands: db.steps,
      ledger_rows: after.ledger.length, quote_status_counts: db.quotes },
    keyboard: { desktop: keyboardDesktop, mobile: keyboardMobile },
    viewports: { desktop, mobile },
    screenshots: [desktopFile, mobileFile].map((file) => ({ file: path.basename(file),
      viewport: file.includes('desktop') ? { width: 1280, height: 720 } : { width: 360, height: 800 },
      sha256: createHash('sha256').update(readFileSync(file)).digest('hex') })),
    browser_errors: errors, observed_origins: origins, temporary_ports: ports }
} finally {
  await context?.close()
  await browser?.close()
  for (const child of children.reverse()) await stop(child)
  for (const p of ports) {
    const socket = net.createConnection({ host: '127.0.0.1', port: p })
    const closed = await new Promise((resolve) => {
      socket.once('connect', () => { socket.destroy(); resolve(false) })
      socket.once('error', () => resolve(true))
    })
    assert.equal(closed, true, 'Temporary listener remains on ' + p)
  }
  rmSync(root, { recursive: true, force: true })
  if (evidence) {
    evidence.database_removed = !existsSync(dbPath)
    assert.equal(evidence.database_removed, true)
    const file = path.join(evidenceDir, 'evidence.json')
    writeFileSync(file, JSON.stringify(evidence, null, 2) + '\n', 'utf8')
    evidence.evidence_json_sha256 = createHash('sha256').update(readFileSync(file)).digest('hex')
    console.log(JSON.stringify(evidence, null, 2))
  }
}
