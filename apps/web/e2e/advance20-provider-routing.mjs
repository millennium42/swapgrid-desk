import assert from 'node:assert/strict'
import { existsSync, mkdirSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium } from 'playwright-core'

const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const repoDir = path.resolve(webDir, '..', '..')
const evidenceDir = path.resolve(
  process.env.SWAPGRID_E2E_EVIDENCE_DIR ?? path.join(repoDir, 'docs', 'validation', 'advance-20-e2e'),
)
const appUrl = process.env.SWAPGRID_E2E_APP_URL ?? 'http://127.0.0.1:5173'
const apiUrl = process.env.SWAPGRID_E2E_API_URL ?? 'http://127.0.0.1:8000'
const browserCandidates = [
  process.env.SWAPGRID_BROWSER_PATH,
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
].filter(Boolean)
const browserPath = browserCandidates.find((candidate) => existsSync(candidate))

assert.ok(browserPath, 'Set SWAPGRID_BROWSER_PATH to an installed Microsoft Edge executable.')
const readyResponse = await fetch(`${apiUrl}/readyz`)
assert.equal(readyResponse.status, 200, 'The API must be ready before starting the browser journey.')
const readiness = await readyResponse.json()
assert.equal(readiness.profile, 'postgres', 'The browser run must use the PostgreSQL profile.')
assert.equal(readiness.schema_version, 3)
mkdirSync(evidenceDir, { recursive: true })

const browser = await chromium.launch({ headless: true, executablePath: browserPath })
const context = await browser.newContext({ viewport: { width: 1280, height: 720 } })
const page = await context.newPage()
const pageErrors = []
page.on('pageerror', (error) => pageErrors.push(error.message))

const measureOverflow = () => page.evaluate(() => ({
  viewport: { width: innerWidth, height: innerHeight },
  documentWidth: document.documentElement.scrollWidth,
  bodyWidth: document.body.scrollWidth,
  horizontalOverflow: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) > innerWidth,
}))

const tabTo = async (button) => {
  for (let index = 0; index < 80; index += 1) {
    await page.keyboard.press('Tab')
    const focused = await button.evaluate((element) => element === document.activeElement)
    if (focused) {
      return button.evaluate((element) => {
        const style = getComputedStyle(element)
        return {
          visible: element.matches(':focus-visible'),
          outlineStyle: style.outlineStyle,
          outlineWidth: style.outlineWidth,
          boxShadow: style.boxShadow,
        }
      })
    }
  }
  throw new Error('The requested control was not reachable with Tab.')
}

try {
  await page.goto(appUrl, { waitUntil: 'networkidle' })
  const startButton = page.getByRole('button', { name: 'Run the grid squeeze' })
  await startButton.waitFor({ state: 'visible' })
  await page.keyboard.press('Tab')
  const startFocus = await page.evaluate(() => ({
    label: document.activeElement?.textContent?.trim() ?? '',
    visible: document.activeElement instanceof HTMLElement
      && document.activeElement.matches(':focus-visible'),
    outlineStyle: document.activeElement instanceof HTMLElement
      ? getComputedStyle(document.activeElement).outlineStyle : 'none',
  }))
  assert.match(startFocus.label, /Run the grid squeeze/)
  assert.equal(startFocus.visible, true)
  await page.keyboard.press('Enter')

  await page.getByRole('heading', { name: 'Market assessment' }).waitFor({ state: 'visible' })
  await page.getByRole('heading', { name: 'Service assessment' }).waitFor({ state: 'visible' })
  const initialState = await page.evaluate(async (base) => {
    const runId = sessionStorage.getItem('swapgrid-run-id')
    if (!runId) throw new Error('The new run ID was not saved in this browser session.')
    const [runResponse, traceResponse] = await Promise.all([
      fetch(`${base}/v1/runs/${runId}`, { credentials: 'include' }),
      fetch(`${base}/v1/runs/${runId}/trace`, { credentials: 'include' }),
    ])
    if (!runResponse.ok || !traceResponse.ok) throw new Error('Could not read the initial run snapshot and trace.')
    return { runId, run: await runResponse.json(), trace: await traceResponse.json() }
  }, apiUrl)

  const benchmarkButton = page.getByRole('button', { name: 'Run policy comparison' })
  const benchmarkFocus = await tabTo(benchmarkButton)
  assert.equal(benchmarkFocus.visible, true)
  const benchmarkResponsePromise = page.waitForResponse((response) =>
    response.url().includes('/v1/benchmarks/policy-comparison'))
  await page.keyboard.press('Enter')
  const benchmarkResponse = await benchmarkResponsePromise
  assert.equal(benchmarkResponse.status(), 200)
  const benchmarkBody = await benchmarkResponse.json()
  await page.getByRole('button', { name: 'Run comparison again' }).waitFor({ state: 'visible', timeout: 20_000 })
  await page.getByText(/Synthetic S01\/S02 comparison finished/).waitFor({ state: 'visible' })
  const episodeIds = benchmarkBody.episodes.map((episode) => episode.episode_id)
  assert.deepEqual(episodeIds, ['S01', 'S02'])
  assert.equal('winner' in benchmarkBody, false)

  const marketButton = page.getByRole('button', { name: 'Request market assessment' })
  const marketFocus = await tabTo(marketButton)
  assert.equal(marketFocus.visible, true)
  await page.keyboard.press('Enter')
  const marketResult = page.locator('.market-assessment-result')
  await marketResult.getByText('DETERMINISTIC', { exact: true }).waitFor({ state: 'visible', timeout: 10_000 })
  await marketResult.getByText('market-assessment.v2', { exact: true }).waitFor({ state: 'visible' })
  await page.waitForTimeout(150)
  const marketFocusAfter = await page.evaluate(() => {
    const button = document.querySelector('.market-advisor-panel button')
    const active = document.activeElement
    return {
      activeTag: active?.tagName ?? null,
      activeText: active?.textContent?.trim() ?? '',
      buttonFocused: active === button,
      buttonFocusVisible: active?.matches('.market-advisor-panel button:focus-visible') === true,
      buttonDisabled: button instanceof HTMLButtonElement ? button.disabled : null,
      activeDisabled: active instanceof HTMLButtonElement ? active.disabled : null,
    }
  })
  assert.equal(marketFocusAfter.buttonFocusVisible, true, `Market keyboard focus was not restored: ${JSON.stringify(marketFocusAfter)}`)
  const marketSource = await marketResult.locator('.market-assessment-source').innerText()
  assert.match(marketSource, /Local deterministic fallback/)

  const serviceButton = page.getByRole('button', { name: 'Request service assessment' })
  const serviceFocus = await tabTo(serviceButton)
  assert.equal(serviceFocus.visible, true)
  await page.keyboard.press('Enter')
  const serviceResult = page.locator('.service-assessment-result')
  await serviceResult.getByText('DETERMINISTIC', { exact: true }).waitFor({ state: 'visible', timeout: 10_000 })
  await serviceResult.getByText('service-assessment.v2', { exact: true }).waitFor({ state: 'visible' })
  await page.waitForFunction(() => document.activeElement?.matches('.service-advisor-panel button:focus-visible'))
  const serviceSource = await serviceResult.locator('.service-assessment-source').innerText()
  assert.match(serviceSource, /Local deterministic fallback/)

  const finalState = await page.evaluate(async ({ base, runId }) => {
    const [runResponse, traceResponse] = await Promise.all([
      fetch(`${base}/v1/runs/${runId}`, { credentials: 'include' }),
      fetch(`${base}/v1/runs/${runId}/trace`, { credentials: 'include' }),
    ])
    if (!runResponse.ok || !traceResponse.ok) throw new Error('Could not read run state after read-only assessments.')
    return { run: await runResponse.json(), trace: await traceResponse.json() }
  }, { base: apiUrl, runId: initialState.runId })
  assert.deepEqual(finalState.run, initialState.run, 'Assessments and comparison must not change persisted run state.')
  assert.deepEqual(finalState.trace, initialState.trace, 'Assessments and comparison must not append ledger trace events.')

  await page.locator('.market-advisor-panel').scrollIntoViewIfNeeded()
  const desktop = await measureOverflow()
  assert.deepEqual(desktop.viewport, { width: 1280, height: 720 })
  assert.equal(desktop.horizontalOverflow, false)
  await page.screenshot({ path: path.join(evidenceDir, 'desktop-1280x720.png'), fullPage: false })

  await page.setViewportSize({ width: 360, height: 800 })
  await page.evaluate(() => window.scrollTo(0, 0))
  const mobile = await measureOverflow()
  assert.deepEqual(mobile.viewport, { width: 360, height: 800 })
  assert.equal(mobile.horizontalOverflow, false)
  await page.locator('.service-advisor-panel').scrollIntoViewIfNeeded()
  mobile.capture_target = 'market and service assessment panels'
  mobile.scroll_y = await page.evaluate(() => window.scrollY)
  await page.screenshot({ path: path.join(evidenceDir, 'mobile-360x800.png'), fullPage: false })
  assert.deepEqual(pageErrors, [])

  const evidence = {
    browser: path.basename(browserPath),
    browser_version: browser.version(),
    app_url: appUrl,
    storage: readiness,
    comparison: { episode_ids: episodeIds, winner_declared: false },
    assessments: {
      market: { availability: 'DETERMINISTIC', contract: 'market-assessment.v2', source: marketSource },
      service: { availability: 'DETERMINISTIC', contract: 'service-assessment.v2', source: serviceSource },
      persisted_run_unchanged: true,
      trace_unchanged: true,
    },
    keyboard: {
      start_visible: startFocus.visible,
      start_outline: startFocus.outlineStyle,
      comparison_visible: benchmarkFocus.visible,
      market_visible: marketFocus.visible,
      market_focus_restored: marketFocusAfter.buttonFocusVisible,
      service_visible: serviceFocus.visible,
      service_focus_restored: true,
      activation: 'Tab and Enter',
    },
    desktop,
    mobile,
    uncaught_page_errors: pageErrors,
  }
  writeFileSync(path.join(evidenceDir, 'browser-evidence.json'), `${JSON.stringify(evidence, null, 2)}\n`)
  process.stdout.write(`${JSON.stringify(evidence, null, 2)}\n`)
} finally {
  await context.close()
  await browser.close()
}
