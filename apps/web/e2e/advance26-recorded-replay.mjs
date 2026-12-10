import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { existsSync, mkdirSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium } from 'playwright-core'

const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const repoDir = path.resolve(webDir, '..', '..')
const evidenceDir = path.resolve(
  process.env.SWAPGRID_E2E_EVIDENCE_DIR ?? path.join(repoDir, 'docs', 'validation', 'advance-26-e2e'),
)
const replayUrl = process.env.SWAPGRID_REPLAY_URL ?? 'http://127.0.0.1:4190/'
const replay = new URL(replayUrl)
assert.equal(replay.protocol, 'http:')
assert.ok(['127.0.0.1', 'localhost', '::1'].includes(replay.hostname), 'Edge E2E accepts loopback only.')
const origin = replay.origin

const browserCandidates = [
  process.env.SWAPGRID_BROWSER_PATH,
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
].filter(Boolean)
const browserPath = browserCandidates.find((candidate) => existsSync(candidate))
assert.ok(browserPath, 'Set SWAPGRID_BROWSER_PATH to an installed Microsoft Edge executable.')

const loadJson = async (url) => {
  const response = await fetch(url)
  assert.equal(response.status, 200, `${url} must be available.`)
  return response.json()
}

mkdirSync(evidenceDir, { recursive: true })
const browser = await chromium.launch({ headless: true, executablePath: browserPath })
const context = await browser.newContext({ viewport: { width: 1280, height: 720 } })
const page = await context.newPage()
const pageErrors = []
const consoleErrors = []
const requestFailures = []
const responseFailures = []
const requestUrls = []
const expectedErrorTestConsoleErrors = []

const observeStaticOnly = async (targetPage, { expectedMissingArtifact = false } = {}) => {
  await targetPage.route('**/*', async (route) => {
    const requestUrl = new URL(route.request().url())
    if (requestUrl.origin !== origin || /^\/(v1|healthz|readyz)(\/|$)/.test(requestUrl.pathname)) {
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
    if (message.type() === 'error') {
      if (expectedMissingArtifact && message.text().includes('404 (Not Found)')) {
        expectedErrorTestConsoleErrors.push(message.text())
      } else {
        consoleErrors.push(message.text())
      }
    }
  })
}

const measureOverflow = (targetPage) => targetPage.evaluate(() => ({
  viewport: { width: innerWidth, height: innerHeight },
  documentWidth: document.documentElement.scrollWidth,
  bodyWidth: document.body.scrollWidth,
  horizontalOverflow: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) > innerWidth,
}))

const focusWithKeyboard = async (targetPage, locator) => {
  for (let index = 0; index < 120; index += 1) {
    await targetPage.keyboard.press('Tab')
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
  await observeStaticOnly(page)
  await page.goto(replay.href, { waitUntil: 'networkidle' })
  await page.getByRole('heading', { name: 'SwapGrid Desk simulation playback' }).waitFor()
  await page.getByRole('status').filter({ hasText: '96 intervals' }).waitFor()
  assert.equal(await page.locator('#ledger-rows tr').count(), 96)
  assert.equal(await page.locator('#trace-events li').count(), 97)
  const artifactEnvelope = await loadJson(new URL('recorded.v1.json', replay))
  const artifactPayload = JSON.parse(artifactEnvelope.payload_json)
  assert.equal(await page.locator('#run-id').textContent(), artifactPayload.run.run_id)
  assert.match(await page.locator('#execution-scope').textContent(), /no provider\/model call/i)
  assert.equal(await page.getByRole('link', { name: 'Download replay artifact (JSON)' }).getAttribute('href'), './recorded.v1.json')
  assert.equal(await page.getByRole('link', { name: 'Download source API capture' }).getAttribute('href'), './recorded-source.v1.json')

  await page.keyboard.press('Tab')
  const skipFocus = await page.evaluate(() => ({
    label: document.activeElement?.textContent?.trim(),
    visible: document.activeElement?.matches(':focus-visible'),
  }))
  assert.deepEqual(skipFocus, { label: 'Skip to replay', visible: true })
  const nextButton = page.getByRole('button', { name: 'Next interval' })
  const nextFocus = await focusWithKeyboard(page, nextButton)
  assert.equal(nextFocus.visible, true)
  await page.keyboard.press('Enter')
  await page.getByText('Interval 1 of 96', { exact: false }).waitFor()
  await nextButton.click()
  await page.getByText('Interval 2 of 96', { exact: false }).waitFor()
  await page.getByRole('button', { name: 'Reset' }).click()
  await page.getByText('Interval 0 of 96', { exact: false }).waitFor()
  const range = page.getByRole('slider', { name: 'Choose replay position' })
  await range.evaluate((element) => {
    element.value = '3'
    element.dispatchEvent(new Event('input', { bubbles: true }))
  })
  await page.getByText('Interval 3 of 96', { exact: false }).waitFor()
  await page.getByRole('button', { name: 'Play recorded replay' }).click()
  await page.waitForTimeout(600)
  await page.getByRole('button', { name: 'Pause recorded replay' }).click()
  const desktop = await measureOverflow(page)
  assert.deepEqual(desktop.viewport, { width: 1280, height: 720 })
  assert.equal(desktop.horizontalOverflow, false)
  await page.evaluate(() => window.scrollTo(0, 0))
  await page.screenshot({ path: path.join(evidenceDir, 'desktop-1280x720.png'), fullPage: false })

  await page.setViewportSize({ width: 360, height: 800 })
  await page.evaluate(() => window.scrollTo(0, 0))
  const mobile = await measureOverflow(page)
  assert.deepEqual(mobile.viewport, { width: 360, height: 800 })
  assert.equal(mobile.horizontalOverflow, false)
  await page.screenshot({ path: path.join(evidenceDir, 'mobile-360x800.png'), fullPage: false })

  const fixturePage = await context.newPage()
  await observeStaticOnly(fixturePage)
  await fixturePage.goto(new URL('fixture.html', replay).href, { waitUntil: 'networkidle' })
  await fixturePage.getByText(/4 illustrative fixture markers loaded/).waitFor()
  assert.match(await fixturePage.locator('.eyebrow').textContent(), /ILLUSTRATIVE FIXTURE/)

  const tamperPage = await context.newPage()
  await observeStaticOnly(tamperPage)
  await tamperPage.route('**/recorded.v1.json', async (route) => {
    const response = await route.fetch()
    const envelope = await response.json()
    envelope.payload_json = envelope.payload_json.replace('RECORDED REPLAY', 'LIVE REPLAY')
    await route.fulfill({ response, body: JSON.stringify(envelope) })
  })
  await tamperPage.goto(replay.href, { waitUntil: 'networkidle' })
  await tamperPage.getByRole('status').filter({ hasText: 'No unverified rows were displayed' }).waitFor()
  assert.equal(await tamperPage.locator('#ledger-rows tr').count(), 0)
  assert.equal(await tamperPage.getByRole('button', { name: 'Next interval' }).isDisabled(), true)

  const errorPage = await context.newPage()
  await observeStaticOnly(errorPage, { expectedMissingArtifact: true })
  await errorPage.route('**/recorded.v1.json', (route) => route.fulfill({ status: 404, body: 'missing' }))
  await errorPage.goto(replay.href, { waitUntil: 'networkidle' })
  await errorPage.getByRole('status').filter({ hasText: 'No unverified rows were displayed' }).waitFor()
  assert.equal(await errorPage.locator('#ledger-rows tr').count(), 0)

  const emptyPage = await context.newPage()
  await observeStaticOnly(emptyPage)
  await emptyPage.route('**/recorded.v1.json', async (route) => {
    const response = await route.fetch()
    const envelope = await response.json()
    const payload = JSON.parse(envelope.payload_json)
    payload.snapshots = []
    envelope.payload_json = JSON.stringify(payload)
    envelope.payload_sha256 = createHash('sha256').update(envelope.payload_json, 'utf8').digest('hex')
    await route.fulfill({ response, body: JSON.stringify(envelope) })
  })
  await emptyPage.goto(replay.href, { waitUntil: 'networkidle' })
  await emptyPage.getByRole('status').filter({ hasText: 'No unverified rows were displayed' }).waitFor()
  assert.equal(await emptyPage.locator('#ledger-rows tr').count(), 0)

  const staticRequests = [...new Set(requestUrls.map((value) => new URL(value).pathname))]
  assert.ok(staticRequests.every((pathname) => !/^\/(v1|healthz|readyz)(\/|$)/.test(pathname)))
  assert.deepEqual(requestFailures, [])
  assert.deepEqual(pageErrors, [])
  assert.deepEqual(consoleErrors, [])
  assert.equal(expectedErrorTestConsoleErrors.length, 1)
  assert.deepEqual(responseFailures, [
    { url: new URL('recorded.v1.json', replay).href, status: 404 },
  ])

  const evidence = {
    browser: path.basename(browserPath),
    browser_version: browser.version(),
    replay_url: replay.href,
    playback: 'recorded static synthetic simulation; no backend or provider requests',
    artifact: {
      label: 'RECORDED REPLAY',
      snapshots: 97,
      intervals: 96,
      trace_events: 97,
      fixture_page: 'separately labeled illustrative fixture',
      tampered_hash_rejected: true,
      empty_data_rejected: true,
      missing_artifact_rejected: true,
    },
    keyboard: {
      skip_link_focus_visible: skipFocus.visible,
      next_button_focus_visible: nextFocus.visible,
      tab_enter_step: true,
      range_seek: true,
      play_pause: true,
      reset: true,
    },
    viewport_results: [desktop, mobile],
    requests: staticRequests,
    backend_requests: staticRequests.filter((pathname) => /^\/(v1|healthz|readyz)(\/|$)/.test(pathname)),
    request_failures: requestFailures,
    expected_error_response: responseFailures,
    expected_missing_artifact_console_message: expectedErrorTestConsoleErrors,
    browser_page_errors: pageErrors,
    browser_console_errors: consoleErrors,
  }
  writeFileSync(path.join(evidenceDir, 'browser-evidence.json'), `${JSON.stringify(evidence, null, 2)}\n`)
  console.log(JSON.stringify(evidence, null, 2))
} finally {
  await browser.close()
}
