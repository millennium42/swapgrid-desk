import assert from 'node:assert/strict'
import { existsSync, mkdirSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium } from 'playwright-core'

const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const repoDir = path.resolve(webDir, '..', '..')
const evidenceDir = path.resolve(
  process.env.SWAPGRID_E2E_EVIDENCE_DIR ?? path.join(repoDir, 'docs', 'validation', 'advance-19'),
)
const appUrl = process.env.SWAPGRID_E2E_APP_URL ?? 'http://127.0.0.1:5173'
const apiUrl = process.env.SWAPGRID_E2E_API_URL ?? 'http://127.0.0.1:8000'
const browserCandidates = [
  process.env.SWAPGRID_BROWSER_PATH,
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
].filter(Boolean)
const browserPath = browserCandidates.find((candidate) => existsSync(candidate))

assert.ok(browserPath, 'Set SWAPGRID_BROWSER_PATH to an installed Edge or Chrome executable.')
const readyResponse = await fetch(`${apiUrl}/readyz`)
assert.equal(readyResponse.status, 200, 'The API must be ready before starting the browser journey.')
const readiness = await readyResponse.json()
assert.equal(readiness.profile, 'postgres', 'This evidence must come from the PostgreSQL profile.')
assert.equal(readiness.schema_version, 3)
mkdirSync(evidenceDir, { recursive: true })

const browser = await chromium.launch({ headless: true, executablePath: browserPath })
const page = await browser.newPage({ viewport: { width: 1280, height: 720 } })
const pageErrors = []
const commandAttempts = []
let committedState = null
let firstStepPost = true
let isolationStatus = null

page.on('pageerror', (error) => pageErrors.push(error.message))

await page.route('**/v1/runs/*/step', async (route) => {
  const response = await route.fetch()
  const body = await response.json()
  commandAttempts.push({
    status: response.status(),
    run_id: body.run_id,
    command_id: body.command_id,
    idempotency_key: body.idempotency_key,
    state: body.status,
    receipt: body.receipt ?? null,
  })
  if (firstStepPost) {
    firstStepPost = false
    assert.equal(response.status(), 202, 'The initial step must be accepted as an asynchronous command.')
    committedState = await page.evaluate(async ({ apiUrl: base, runId, commandId }) => {
      for (let attempt = 0; attempt < 30; attempt += 1) {
        const result = await fetch(`${base}/v1/runs/${runId}/commands/${commandId}`, {
          credentials: 'include',
        })
        if (!result.ok) throw new Error(`Command status request returned ${result.status}.`)
        const command = await result.json()
        if (command.status === 'applied' || command.status === 'rejected') return command
        await new Promise((resolve) => window.setTimeout(resolve, 100))
      }
      throw new Error('The accepted command did not settle before the E2E timeout.')
    }, { apiUrl, runId: body.run_id, commandId: body.command_id })
    assert.equal(committedState.status, 'applied')
    await route.abort('internetdisconnected')
    return
  }
  await route.fulfill({ response, body: JSON.stringify(body) })
})

try {
  await page.goto(appUrl, { waitUntil: 'networkidle' })
  const startButton = page.getByRole('button', { name: 'Run the grid squeeze' })
  await startButton.waitFor({ state: 'visible' })
  await page.keyboard.press('Tab')
  const startFocus = await page.evaluate(() => ({
    text: document.activeElement?.textContent?.trim() ?? '',
    focusVisible: document.activeElement instanceof HTMLElement
      && document.activeElement.matches(':focus-visible'),
    outlineStyle: document.activeElement instanceof HTMLElement
      ? getComputedStyle(document.activeElement).outlineStyle : 'none',
  }))
  assert.match(startFocus.text, /Run the grid squeeze/)
  assert.equal(startFocus.focusVisible, true, 'Keyboard focus should be visible on the first action.')

  await page.keyboard.press('Enter')
  const stepButton = page.getByRole('button', { name: 'Advance one step' })
  await stepButton.waitFor({ state: 'visible' })
  await page.screenshot({
    path: path.join(evidenceDir, 'desktop-1280x720.png'),
    fullPage: false,
  })
  const desktop = await page.evaluate(() => ({
    viewport: { width: innerWidth, height: innerHeight },
    documentWidth: document.documentElement.scrollWidth,
    bodyWidth: document.body.scrollWidth,
    horizontalOverflow: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) > innerWidth,
  }))
  assert.equal(desktop.viewport.width, 1280)
  assert.equal(desktop.viewport.height, 720)
  assert.equal(desktop.horizontalOverflow, false)

  await stepButton.focus()
  const stepFocusVisible = await stepButton.evaluate((element) => element.matches(':focus-visible'))
  assert.equal(stepFocusVisible, true, 'The step action should expose visible keyboard focus.')
  await page.keyboard.press('Enter')
  await page.getByRole('button', { name: 'Retry or recover' }).waitFor({ state: 'visible', timeout: 10_000 })

  const pending = await page.evaluate(() => {
    const raw = sessionStorage.getItem('swapgrid-pending-command')
    return raw ? JSON.parse(raw) : null
  })
  assert.ok(pending, 'The interrupted command must stay in session storage for retry.')
  assert.equal(pending.idempotencyKey, commandAttempts[0].idempotency_key)
  assert.equal(pending.commandId, undefined, 'A lost POST response must not invent a command ID.')

  const retryButton = page.getByRole('button', { name: 'Retry or recover' })
  await retryButton.focus()
  const retryFocusVisible = await retryButton.evaluate((element) => element.matches(':focus-visible'))
  assert.equal(retryFocusVisible, true, 'The recovery action should be keyboard-focusable.')
  await page.keyboard.press('Enter')
  await page.getByText(/saved command receipt was recovered/i).waitFor({ state: 'visible', timeout: 10_000 })
  assert.equal(commandAttempts.length, 2)
  assert.equal(commandAttempts[1].status, 200)
  assert.equal(commandAttempts[1].command_id, commandAttempts[0].command_id)
  assert.equal(commandAttempts[1].idempotency_key, commandAttempts[0].idempotency_key)
  assert.deepEqual(commandAttempts[1].receipt, committedState.receipt)

  const recoveredSnapshot = await page.evaluate(async (base) => {
    const runId = sessionStorage.getItem('swapgrid-run-id')
    const response = await fetch(`${base}/v1/runs/${runId}`, { credentials: 'include' })
    if (!response.ok) throw new Error(`Run refresh returned ${response.status}.`)
    return response.json()
  }, apiUrl)
  assert.equal(recoveredSnapshot.cursor, 1)
  assert.equal(recoveredSnapshot.ledger.length, 1)
  assert.equal(recoveredSnapshot.ledger[0].margin_brl, committedState.receipt.ledger_entry.margin_brl)
  assert.equal(await page.locator('.cursor-progress-label output').innerText(), '1')
  assert.equal(await page.evaluate(() => sessionStorage.getItem('swapgrid-pending-command')), null)
  await page.waitForFunction(() => document.activeElement?.matches('[data-command-focus-target]:focus-visible'))
  const recoveryFocusRestored = await page.evaluate(
    () => document.activeElement?.matches('[data-command-focus-target]:focus-visible') === true,
  )

  const eventButton = page.getByRole('button', { name: 'Add reservation' })
  await eventButton.focus()
  const eventFocusVisible = await eventButton.evaluate((element) => element.matches(':focus-visible'))
  assert.equal(eventFocusVisible, true, 'The event action should expose visible keyboard focus.')
  await page.keyboard.press('Enter')
  await page.getByText('Example X reservation added.').waitFor({ state: 'visible', timeout: 10_000 })
  await page.getByRole('button', { name: 'Reservation added' }).waitFor({ state: 'visible' })
  const eventSnapshot = await page.evaluate(async ({ apiUrl: base, runId }) => {
    const [runResponse, traceResponse] = await Promise.all([
      fetch(`${base}/v1/runs/${runId}`, { credentials: 'include' }),
      fetch(`${base}/v1/runs/${runId}/trace`, { credentials: 'include' }),
    ])
    if (!runResponse.ok || !traceResponse.ok) throw new Error('Run/event state could not be read.')
    return { run: await runResponse.json(), trace: await traceResponse.json() }
  }, { apiUrl, runId: commandAttempts[0].run_id })
  assert.equal(eventSnapshot.run.snapshot_version, 2)
  assert.equal(eventSnapshot.run.ledger.length, 1)
  assert.ok(eventSnapshot.run.reservations.some((reservation) => reservation.id === 'swap-b'))
  assert.ok(eventSnapshot.trace.items.some((item) => item.type === 'reservation.created'))

  const isolatedContext = await browser.newContext({ viewport: { width: 360, height: 800 } })
  const isolatedPage = await isolatedContext.newPage()
  try {
    await isolatedPage.goto(appUrl, { waitUntil: 'networkidle' })
    isolationStatus = await isolatedPage.evaluate(async ({ apiUrl: base, runId }) => {
      const response = await fetch(`${base}/v1/runs/${runId}`, { credentials: 'include' })
      return response.status
    }, { apiUrl, runId: commandAttempts[0].run_id })
    assert.equal(isolationStatus, 404, 'A fresh browser session must not read another session run.')
  } finally {
    await isolatedContext.close()
  }

  await page.setViewportSize({ width: 360, height: 800 })
  await page.evaluate(() => window.scrollTo(0, 0))
  const mobile = await page.evaluate(() => ({
    viewport: { width: innerWidth, height: innerHeight },
    documentWidth: document.documentElement.scrollWidth,
    bodyWidth: document.body.scrollWidth,
    horizontalOverflow: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) > innerWidth,
  }))
  assert.equal(mobile.viewport.width, 360)
  assert.equal(mobile.viewport.height, 800)
  assert.equal(mobile.horizontalOverflow, false)
  await page.screenshot({
    path: path.join(evidenceDir, 'mobile-360x800.png'),
    fullPage: false,
  })
  assert.deepEqual(pageErrors, [], 'The browser reported no uncaught page errors.')

  const evidence = {
    browser: path.basename(browserPath),
    browser_version: browser.version(),
    app_url: appUrl,
    api_url: apiUrl,
    run_id: commandAttempts[0].run_id,
    storage: readiness,
    desktop,
    mobile,
    keyboard: {
      initial_action_focus_visible: startFocus.focusVisible,
      initial_focus_outline: startFocus.outlineStyle,
      step_action_focus_visible: stepFocusVisible,
      recovery_action_focus_visible: retryFocusVisible,
      step_focus_restored_after_recovery: recoveryFocusRestored,
      event_action_focus_visible: eventFocusVisible,
      activation: 'Enter',
    },
    interruption_retry: {
      first_post_response_dropped_after_persisted_commit: true,
      first_http_status: commandAttempts[0].status,
      second_http_status: commandAttempts[1].status,
      same_command_id: commandAttempts[0].command_id === commandAttempts[1].command_id,
      same_idempotency_key: commandAttempts[0].idempotency_key === commandAttempts[1].idempotency_key,
      same_receipt: JSON.stringify(commandAttempts[1].receipt) === JSON.stringify(committedState.receipt),
      cursor_after_retry: recoveredSnapshot.cursor,
      ledger_rows_after_retry: recoveredSnapshot.ledger.length,
    },
    event: {
      type: 'reservation.created',
      snapshot_version_after_event: eventSnapshot.run.snapshot_version,
      ledger_rows_after_event: eventSnapshot.run.ledger.length,
      reservation_visible: eventSnapshot.run.reservations.some((reservation) => reservation.id === 'swap-b'),
    },
    session_isolation: { fresh_session_run_status: isolationStatus },
    uncaught_page_errors: pageErrors,
  }
  writeFileSync(path.join(evidenceDir, 'browser-evidence.json'), `${JSON.stringify(evidence, null, 2)}\n`)
  process.stdout.write(`${JSON.stringify(evidence, null, 2)}\n`)
} finally {
  await browser.close()
}
