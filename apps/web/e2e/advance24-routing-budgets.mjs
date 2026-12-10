import assert from 'node:assert/strict'
import { existsSync, mkdirSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium } from 'playwright-core'

const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const repoDir = path.resolve(webDir, '..', '..')
const evidenceDir = path.resolve(
  process.env.SWAPGRID_E2E_EVIDENCE_DIR ?? path.join(repoDir, 'docs', 'validation', 'advance-24-e2e'),
)
const appUrl = process.env.SWAPGRID_E2E_APP_URL
const apiUrl = process.env.SWAPGRID_E2E_API_URL
assert.ok(appUrl, 'Set SWAPGRID_E2E_APP_URL to the temporary web preview URL.')
assert.ok(apiUrl, 'Set SWAPGRID_E2E_API_URL to the temporary API URL.')

const browserCandidates = [
  process.env.SWAPGRID_BROWSER_PATH,
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
].filter(Boolean)
const browserPath = browserCandidates.find((candidate) => existsSync(candidate))
assert.ok(browserPath, 'Set SWAPGRID_BROWSER_PATH to an installed Microsoft Edge executable.')

const readyResponse = await fetch(`${apiUrl}/readyz`)
assert.equal(readyResponse.status, 200, 'The API must be ready before opening Edge.')
const readiness = await readyResponse.json()
assert.equal(readiness.profile, 'postgres')
assert.equal(readiness.schema_version, 7)
mkdirSync(evidenceDir, { recursive: true })

const browser = await chromium.launch({ headless: true, executablePath: browserPath })
const context = await browser.newContext({ viewport: { width: 1280, height: 720 } })
const page = await context.newPage()
const pageErrors = []
const consoleErrors = []
page.on('pageerror', (error) => pageErrors.push(error.message))
page.on('console', (message) => {
  if (message.type() === 'error') consoleErrors.push(message.text())
})

const measureOverflow = () => page.evaluate(() => ({
  viewport: { width: innerWidth, height: innerHeight },
  documentWidth: document.documentElement.scrollWidth,
  bodyWidth: document.body.scrollWidth,
  horizontalOverflow: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) > innerWidth,
}))

const focusWithKeyboard = async (locator) => {
  for (let index = 0; index < 100; index += 1) {
    await page.keyboard.press('Tab')
    if (await locator.evaluate((element) => element === document.activeElement)) {
      return locator.evaluate((element) => ({
        visible: element.matches(':focus-visible'),
        outlineStyle: getComputedStyle(element).outlineStyle,
        outlineWidth: getComputedStyle(element).outlineWidth,
      }))
    }
  }
  throw new Error('The target button was not reachable with Tab.')
}

try {
  await page.goto(appUrl, { waitUntil: 'networkidle' })
  const startButton = page.getByRole('button', { name: 'Run the grid squeeze' })
  await startButton.waitFor({ state: 'visible' })
  const startFocus = await focusWithKeyboard(startButton)
  assert.equal(startFocus.visible, true)
  await page.keyboard.press('Enter')

  await page.getByRole('heading', { name: 'Coordinated evaluation round' }).waitFor({ state: 'visible' })
  const runId = await page.evaluate(() => sessionStorage.getItem('swapgrid-run-id'))
  assert.ok(runId)
  const beforeRun = await page.evaluate(async ({ base, id }) => {
    const response = await fetch(`${base}/v1/runs/${id}`, { credentials: 'include' })
    if (!response.ok) throw new Error('Could not read the run snapshot.')
    return response.json()
  }, { base: apiUrl, id: runId })

  const roundButton = page.getByRole('button', { name: 'Start evaluation round' })
  const roundFocus = await focusWithKeyboard(roundButton)
  assert.equal(roundFocus.visible, true)
  const responsePromise = page.waitForResponse((response) =>
    response.url().endsWith(`/v1/runs/${runId}/evaluation-round`)
    && response.request().method() === 'POST')
  await page.keyboard.press('Enter')
  const response = await responsePromise
  assert.equal(response.status(), 200)
  const result = await response.json()
  assert.equal(result.contract_version, 'evaluation-round.v1')
  assert.equal(result.status, 'complete')
  assert.deepEqual(result.pending_roles, [])
  assert.deepEqual(result.roles.map((role) => role.role).sort(), [
    'decision', 'health_capacity', 'market', 'service',
  ])

  for (const role of result.roles) {
    const receipt = role.brief.routing
    assert.ok(receipt, `${role.role} must persist a routing receipt.`)
    assert.equal(receipt.input_version, result.snapshot_version)
    assert.equal(receipt.input_hash, role.brief.assessment.input_hash)
    assert.deepEqual(receipt.allowed_tools, [])
    assert.equal(receipt.provider, null)
    assert.equal(receipt.model, null)
    assert.equal(receipt.availability, 'DETERMINISTIC')
    assert.equal(receipt.budget.max_http_attempts, 8)
    assert.equal(receipt.budget.attempts_used, 0)
  }
  assert.equal(result.roles.find((role) => role.role === 'market').brief.assessment.availability, 'DETERMINISTIC')
  assert.equal(result.roles.find((role) => role.role === 'service').brief.assessment.availability, 'DETERMINISTIC')

  await page.getByText(/Round complete.*snapshot v0/).waitFor({ state: 'visible' })
  const reuseButton = page.getByRole('button', { name: 'Reuse saved round' })
  await reuseButton.waitFor({ state: 'visible', timeout: 10_000 })
  assert.equal(await reuseButton.isEnabled(), true, 'The round action must leave busy state after completion.')
  const healthButton = page.getByRole('button', { name: 'Assess health & capacity' })
  assert.equal(await healthButton.isEnabled(), true, 'Other assessment actions must be enabled after the round.')
  assert.equal(await page.locator('.evaluation-round-panel').getAttribute('aria-busy'), 'false')
  await page.waitForFunction(() => document.activeElement?.matches('.evaluation-round-heading button:focus-visible'))
  const receipts = page.locator('.evaluation-routing-receipt')
  assert.equal(await receipts.count(), 4)
  await page.getByText('No provider used', { exact: false }).first().waitFor({ state: 'visible' })
  await page.getByText('0/8 attempts', { exact: false }).first().waitFor({ state: 'visible' })

  const afterRun = await page.evaluate(async ({ base, id }) => {
    const response = await fetch(`${base}/v1/runs/${id}`, { credentials: 'include' })
    if (!response.ok) throw new Error('Could not re-read the run snapshot.')
    return response.json()
  }, { base: apiUrl, id: runId })
  assert.deepEqual(afterRun, beforeRun, 'The assessment round must not mutate the run.')

  await page.locator('.evaluation-round-panel').scrollIntoViewIfNeeded()
  const desktop = await measureOverflow()
  assert.deepEqual(desktop.viewport, { width: 1280, height: 720 })
  assert.equal(desktop.horizontalOverflow, false)
  await page.screenshot({ path: path.join(evidenceDir, 'desktop-1280x720.png'), fullPage: false })

  await page.setViewportSize({ width: 360, height: 800 })
  await page.evaluate(() => window.scrollTo(0, 0))
  const mobile = await measureOverflow()
  assert.deepEqual(mobile.viewport, { width: 360, height: 800 })
  assert.equal(mobile.horizontalOverflow, false)
  await page.locator('.evaluation-round-panel').scrollIntoViewIfNeeded()
  await page.screenshot({ path: path.join(evidenceDir, 'mobile-360x800.png'), fullPage: false })
  for (let index = 0; index < 20; index += 1) await page.keyboard.press('Tab')

  assert.deepEqual(pageErrors, [])
  assert.deepEqual(consoleErrors, [])
  const evidence = {
    browser: path.basename(browserPath),
    browser_version: browser.version(),
    app_url: appUrl,
    readiness,
    viewport_results: [desktop, mobile],
    keyboard: {
      activation: 'Tab and Enter',
      start_button_focus_visible: startFocus.visible,
      evaluation_button_focus_visible: roundFocus.visible,
      round_action_enabled_after_completion: await reuseButton.isEnabled(),
      health_action_enabled_after_completion: await healthButton.isEnabled(),
    },
    routing_receipts: result.roles.map((role) => ({
      role: role.role,
      provider: role.brief.routing.provider,
      model: role.brief.routing.model,
      availability: role.brief.routing.availability,
      attempts_used: role.brief.routing.budget.attempts_used,
      maximum_attempts: role.brief.routing.budget.max_http_attempts,
    })),
    run_unchanged: true,
    page_errors: pageErrors,
    console_errors: consoleErrors,
  }
  writeFileSync(path.join(evidenceDir, 'browser-evidence.json'), `${JSON.stringify(evidence, null, 2)}\n`)
  process.stdout.write(`${JSON.stringify(evidence, null, 2)}\n`)
} finally {
  await context.close()
  await browser.close()
}
