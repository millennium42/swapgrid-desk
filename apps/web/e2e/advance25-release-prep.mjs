import assert from 'node:assert/strict'
import { existsSync, mkdirSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium } from 'playwright-core'

const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const repoDir = path.resolve(webDir, '..', '..')
const evidenceDir = path.resolve(
  process.env.SWAPGRID_E2E_EVIDENCE_DIR ?? path.join(repoDir, 'docs', 'validation', 'advance-25-e2e'),
)
const appUrl = process.env.SWAPGRID_E2E_APP_URL
assert.ok(appUrl, 'Set SWAPGRID_E2E_APP_URL to the loopback production-container URL.')
const app = new URL(appUrl)
assert.equal(app.protocol, 'http:')
assert.ok(['127.0.0.1', 'localhost', '::1'].includes(app.hostname), 'Edge E2E accepts loopback only.')
const origin = app.origin

const browserCandidates = [
  process.env.SWAPGRID_BROWSER_PATH,
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
].filter(Boolean)
const browserPath = browserCandidates.find((candidate) => existsSync(candidate))
assert.ok(browserPath, 'Set SWAPGRID_BROWSER_PATH to an installed Microsoft Edge executable.')

const getJson = async (url) => {
  const response = await fetch(url)
  assert.equal(response.status, 200, `${url} must be available.`)
  return response.json()
}

const health = await getJson(`${origin}/healthz`)
assert.deepEqual(health, { status: 'ok' }, 'Liveness must return only a generic status.')
const readiness = await getJson(`${origin}/readyz`)
assert.equal(readiness.profile, 'postgres')
assert.equal(readiness.schema_version, 7)
assert.ok(!Object.keys(readiness).some((key) => /url|password|secret|token|host/i.test(key)))
const rootResponse = await fetch(origin)
assert.equal(rootResponse.status, 200)
const productionHtml = await rootResponse.text()
const clientBundlePaths = [...productionHtml.matchAll(/<script[^>]+src=["']([^"']+\.js)["']/g)]
  .map((match) => match[1])
assert.ok(clientBundlePaths.length > 0, 'Production HTML must load a versioned client bundle.')
for (const bundlePath of clientBundlePaths) {
  const bundleUrl = new URL(bundlePath, origin)
  assert.equal(bundleUrl.origin, origin, 'The production bundle must be served same-origin.')
  const bundleResponse = await fetch(bundleUrl)
  assert.equal(bundleResponse.status, 200)
  const bundle = await bundleResponse.text()
  assert.doesNotMatch(bundle, /\b(?:DATABASE_URL|GROQ_API_KEY|CLOUDFLARE_API_TOKEN|GEMINI_API_KEY)\b/)
}
const spaRoute = await fetch(`${origin}/release-preview/deep-link`)
assert.equal(spaRoute.status, 200)
assert.match(spaRoute.headers.get('content-type') ?? '', /text\/html/)
const apiMiss = await fetch(`${origin}/v1/release-preview-missing`)
assert.equal(apiMiss.status, 404)
assert.match(apiMiss.headers.get('content-type') ?? '', /json/)
const replayHtml = await fetch(`${origin}/replay/`)
assert.equal(replayHtml.status, 200)
assert.match(await replayHtml.text(), /RECORDED REPLAY/)
const replayData = await getJson(`${origin}/replay/recorded.v1.json`)
const replayPayload = JSON.parse(replayData.payload_json)
assert.equal(replayPayload.kind, 'recorded_simulation')
assert.equal(replayPayload.label, 'RECORDED REPLAY')
assert.equal(replayPayload.labels.provider_calls, false)
assert.equal(replayPayload.labels.model_calls, false)
assert.equal(replayPayload.snapshots.length, 97)
assert.equal(replayPayload.ledger.length, 96)
const sourceCapture = await getJson(`${origin}/replay/recorded-source.v1.json`)
assert.equal(sourceCapture.capture_id, 'swapgrid.recorded-simulation-capture.v1')
const fixtureHtml = await fetch(`${origin}/replay/fixture.html`)
assert.equal(fixtureHtml.status, 200)
assert.match(await fixtureHtml.text(), /ILLUSTRATIVE FIXTURE/)
const fixtureData = await getJson(`${origin}/replay/fixture.v1.json`)
assert.equal(fixtureData.fixture_kind, 'synthetic_static_replay')
assert.equal(fixtureData.live_execution, false)
assert.equal(fixtureData.provider_calls, false)
assert.ok(fixtureData.rows.length > 0)

mkdirSync(evidenceDir, { recursive: true })
const browser = await chromium.launch({ headless: true, executablePath: browserPath })
const context = await browser.newContext({ viewport: { width: 1280, height: 720 } })
const page = await context.newPage()
const pageErrors = []
const consoleErrors = []
const requestFailures = []
const requestUrls = []
const responseFailures = []

const enforceLoopbackNetwork = async (targetPage) => {
  await targetPage.route('**/*', async (route) => {
    const requestUrl = new URL(route.request().url())
    if (requestUrl.origin !== origin) {
      await route.abort('blockedbyclient')
      return
    }
    await route.continue()
  })
  targetPage.on('request', (request) => requestUrls.push(request.url()))
  targetPage.on('requestfailed', (request) => requestFailures.push({
    url: request.url(),
    error: request.failure()?.errorText ?? 'unknown',
  }))
  targetPage.on('response', (response) => {
    if (response.status() >= 400) responseFailures.push({ url: response.url(), status: response.status() })
  })
  targetPage.on('pageerror', (error) => pageErrors.push(error.message))
  targetPage.on('console', (message) => {
    if (message.type() === 'error') consoleErrors.push(message.text())
  })
}

const measureOverflow = () => page.evaluate(() => ({
  viewport: { width: innerWidth, height: innerHeight },
  documentWidth: document.documentElement.scrollWidth,
  bodyWidth: document.body.scrollWidth,
  horizontalOverflow: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) > innerWidth,
}))

const focusWithKeyboard = async (locator) => {
  for (let index = 0; index < 120; index += 1) {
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

try {
  await enforceLoopbackNetwork(page)
  await page.goto(origin, { waitUntil: 'networkidle' })
  const startButton = page.getByRole('button', { name: 'Run the grid squeeze' })
  await startButton.waitFor({ state: 'visible' })
  const startFocus = await focusWithKeyboard(startButton)
  assert.equal(startFocus.visible, true)
  await page.keyboard.press('Enter')
  await page.getByRole('heading', { name: '24-hour replay' }).waitFor({ state: 'visible' })

  const runId = await page.evaluate(() => sessionStorage.getItem('swapgrid-run-id'))
  assert.ok(runId)
  const stepButton = page.getByRole('button', { name: 'Advance one step' })
  const stepFocus = await focusWithKeyboard(stepButton)
  assert.equal(stepFocus.visible, true)
  const stepResponsePromise = page.waitForResponse((response) =>
    response.url().endsWith(`/v1/runs/${runId}/step`)
    && response.request().method() === 'POST')
  await page.keyboard.press('Enter')
  const stepResponse = await stepResponsePromise
  assert.ok([200, 202].includes(stepResponse.status()))
  await page.waitForFunction(() => document.querySelector('progress')?.value === 1, undefined, { timeout: 30_000 })
  const steppedRun = await page.evaluate(async (id) => {
    const response = await fetch(`/v1/runs/${encodeURIComponent(id)}`, { credentials: 'include' })
    if (!response.ok) throw new Error('Could not read the browser-owned run snapshot.')
    return response.json()
  }, runId)
  assert.equal(steppedRun.cursor, 1)
  assert.equal(steppedRun.snapshot_version, 1)

  const roundButton = page.getByRole('button', { name: 'Start evaluation round' })
  const roundFocus = await focusWithKeyboard(roundButton)
  assert.equal(roundFocus.visible, true)
  const roundResponsePromise = page.waitForResponse((response) =>
    response.url().endsWith(`/v1/runs/${runId}/evaluation-round`)
    && response.request().method() === 'POST')
  await page.keyboard.press('Enter')
  const roundResponse = await roundResponsePromise
  assert.equal(roundResponse.status(), 200)
  const round = await roundResponse.json()
  assert.equal(round.status, 'complete')
  assert.deepEqual(round.pending_roles, [])
  assert.deepEqual(round.roles.map((role) => role.role).sort(), [
    'decision', 'health_capacity', 'market', 'service',
  ])
  for (const role of round.roles) {
    assert.equal(role.brief.routing.availability, 'DETERMINISTIC')
    assert.equal(role.brief.routing.provider, null)
    assert.equal(role.brief.routing.model, null)
    assert.equal(role.brief.routing.budget.attempts_used, 0)
  }
  const reuseButton = page.getByRole('button', { name: 'Reuse saved round' })
  await reuseButton.waitFor({ state: 'visible', timeout: 10_000 })
  assert.equal(await reuseButton.isEnabled(), true)
  assert.equal(await page.locator('.evaluation-round-panel').getAttribute('aria-busy'), 'false')

  const desktopOverflow = await measureOverflow()
  assert.deepEqual(desktopOverflow.viewport, { width: 1280, height: 720 })
  assert.equal(desktopOverflow.horizontalOverflow, false)
  await page.locator('.evaluation-round-panel').scrollIntoViewIfNeeded()
  await page.screenshot({ path: path.join(evidenceDir, 'desktop-1280x720.png'), fullPage: false })

  await page.setViewportSize({ width: 360, height: 800 })
  await page.evaluate(() => window.scrollTo(0, 0))
  const mobileOverflow = await measureOverflow()
  assert.deepEqual(mobileOverflow.viewport, { width: 360, height: 800 })
  assert.equal(mobileOverflow.horizontalOverflow, false)
  await page.locator('.evaluation-round-panel').scrollIntoViewIfNeeded()
  await page.screenshot({ path: path.join(evidenceDir, 'mobile-360x800.png'), fullPage: false })

  const replayPage = await context.newPage()
  await enforceLoopbackNetwork(replayPage)
  await replayPage.setViewportSize({ width: 360, height: 800 })
  await replayPage.goto(`${origin}/replay/`, { waitUntil: 'networkidle' })
  await replayPage.getByText(/96 intervals from a persisted deterministic simulation/).waitFor({ state: 'visible' })
  await replayPage.screenshot({ path: path.join(evidenceDir, 'replay-360x800.png'), fullPage: false })
  await replayPage.keyboard.press('Tab')
  const skipFocus = await replayPage.evaluate(() => ({
    text: document.activeElement?.textContent?.trim(),
    visible: document.activeElement?.matches(':focus-visible'),
  }))
  assert.equal(skipFocus.text, 'Skip to replay')
  assert.equal(skipFocus.visible, true)
  const replayOverflow = await replayPage.evaluate(() => ({
    viewportWidth: innerWidth,
    documentWidth: document.documentElement.scrollWidth,
    horizontalOverflow: document.documentElement.scrollWidth > innerWidth,
  }))
  assert.equal(replayOverflow.horizontalOverflow, false)

  assert.deepEqual(requestFailures, [])
  assert.deepEqual(responseFailures, [])
  assert.deepEqual(pageErrors, [])
  assert.deepEqual(consoleErrors, [])
  assert.ok(requestUrls.every((url) => new URL(url).origin === origin))
  const evidence = {
    browser: path.basename(browserPath),
    browser_version: browser.version(),
    app_origin: origin,
    health,
    readiness,
    production_bundle_api_base: 'same-origin relative paths',
    client_bundles_scanned: clientBundlePaths.map((path) => new URL(path, origin).pathname),
    client_bundle_secret_scan: 'DATABASE_URL/GROQ_API_KEY/CLOUDFLARE_API_TOKEN/GEMINI_API_KEY absent',
    app_requests: [...new Set(requestUrls)].map((url) => new URL(url).pathname),
    browser_console_errors: consoleErrors,
    failed_requests: requestFailures,
    failed_responses: responseFailures,
    keyboard: {
      activation: 'Tab and Enter',
      start_button_focus_visible: startFocus.visible,
      step_button_focus_visible: stepFocus.visible,
      evaluation_button_focus_visible: roundFocus.visible,
      replay_skip_link_focus_visible: skipFocus.visible,
      round_action_enabled_after_completion: await reuseButton.isEnabled(),
    },
    routing: round.roles.map((role) => ({
      role: role.role,
      availability: role.brief.routing.availability,
      provider: role.brief.routing.provider,
      model: role.brief.routing.model,
      attempts_used: role.brief.routing.budget.attempts_used,
    })),
    viewport_results: [desktopOverflow, mobileOverflow, replayOverflow],
    replay_fixture: {
      artifact_id: replayPayload.artifact_id,
      version: replayPayload.artifact_version,
      kind: replayPayload.kind,
      synthetic_inputs: replayPayload.provenance.synthetic_inputs,
      provider_calls: replayPayload.labels.provider_calls,
      model_calls: replayPayload.labels.model_calls,
      snapshots: replayPayload.snapshots.length,
      ledger_rows: replayPayload.ledger.length,
      page_requests: requestUrls.filter((url) => new URL(url).pathname.startsWith('/replay/')).map((url) => new URL(url).pathname),
    },
  }
  writeFileSync(path.join(evidenceDir, 'browser-evidence.json'), `${JSON.stringify(evidence, null, 2)}\n`)
  console.log(JSON.stringify(evidence, null, 2))
} finally {
  await browser.close()
}
