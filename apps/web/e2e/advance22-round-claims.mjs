import assert from 'node:assert/strict'
import { existsSync, mkdirSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium } from 'playwright-core'

const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const repoDir = path.resolve(webDir, '..', '..')
const evidenceDir = path.resolve(
  process.env.SWAPGRID_E2E_EVIDENCE_DIR ?? path.join(repoDir, 'docs', 'validation', 'advance-22-e2e'),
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
assert.equal(readiness.profile, 'postgres', 'The product journey must use PostgreSQL.')
assert.equal(readiness.schema_version, 5)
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

const focusWithKeyboard = async (locator) => {
  await locator.scrollIntoViewIfNeeded()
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
  throw new Error('The evaluation-round button was not reachable with Tab.')
}

const readRunAndTrace = async (runId) => page.evaluate(async ({ base, id }) => {
  const [runResponse, traceResponse] = await Promise.all([
    fetch(`${base}/v1/runs/${id}`, { credentials: 'include' }),
    fetch(`${base}/v1/runs/${id}/trace`, { credentials: 'include' }),
  ])
  if (!runResponse.ok || !traceResponse.ok) throw new Error('Could not read run and trace state.')
  return { run: await runResponse.json(), trace: await traceResponse.json() }
}, { base: apiUrl, id: runId })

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

  await page.getByRole('heading', { name: 'Coordinated evaluation round' }).waitFor({ state: 'visible' })
  const initialRunId = await page.evaluate(() => sessionStorage.getItem('swapgrid-run-id'))
  assert.ok(initialRunId, 'The browser must retain the newly created run ID.')
  const initialState = await readRunAndTrace(initialRunId)

  const roundButton = page.getByRole('button', { name: 'Start evaluation round' })
  const roundFocus = await focusWithKeyboard(roundButton)
  assert.equal(roundFocus.visible, true)
  const roundResponsePromise = page.waitForResponse((response) =>
    response.url().endsWith(`/v1/runs/${initialRunId}/evaluation-round`) && response.request().method() === 'POST')
  await page.keyboard.press('Enter')
  const roundResponse = await roundResponsePromise
  assert.equal(roundResponse.status(), 200)

  await page.getByText(/Round complete.*snapshot v0/).waitFor({ state: 'visible', timeout: 20_000 })
  const result = await roundResponse.json()
  assert.equal(result.contract_version, 'evaluation-round.v1')
  assert.equal(result.status, 'complete')
  assert.deepEqual(result.pending_roles, [])
  assert.deepEqual(result.roles.map((role) => role.role).sort(), ['health_capacity', 'market', 'service'])
  for (const role of result.roles) {
    assert.equal(role.status, 'completed')
    assert.equal(role.brief.round_input_hash, result.input_hash)
    assert.equal(role.brief.assessment.snapshot_version, result.snapshot_version)
    assert.ok(role.brief.assessment.evidence_ids.length > 0)
  }
  assert.equal(result.roles.find((role) => role.role === 'market').brief.assessment.availability, 'DETERMINISTIC')
  assert.equal(result.roles.find((role) => role.role === 'service').brief.assessment.availability, 'DETERMINISTIC')
  assert.equal(result.roles.find((role) => role.role === 'health_capacity').brief.assessment.source, 'LOCAL_SYNTHETIC_RULES')
  await page.getByRole('button', { name: 'Reuse saved round' }).waitFor({ state: 'visible' })
  await page.waitForFunction(() => document.activeElement?.matches('.evaluation-round-heading button:focus-visible'))

  const roleCards = page.locator('.evaluation-role-card')
  assert.equal(await roleCards.count(), 3)
  for (const label of ['Market', 'Swap service', 'Health and capacity']) {
    await roleCards.filter({ hasText: label }).getByText('completed', { exact: true }).waitFor({ state: 'visible' })
  }

  const beforeReuse = await readRunAndTrace(initialRunId)
  const reuseResponsePromise = page.waitForResponse((response) =>
    response.url().endsWith(`/v1/runs/${initialRunId}/evaluation-round`) && response.request().method() === 'POST')
  await page.getByRole('button', { name: 'Reuse saved round' }).click()
  const reuseResponse = await reuseResponsePromise
  assert.equal(reuseResponse.status(), 200)
  assert.deepEqual((await reuseResponse.json()).roles, result.roles)
  const afterReuse = await readRunAndTrace(initialRunId)
  assert.deepEqual(afterReuse.run, beforeReuse.run)
  assert.deepEqual(afterReuse.trace, beforeReuse.trace, 'Reopening a completed round cannot emit another plan event or quote authorization.')

  const comparisonResponsePromise = page.waitForResponse((response) =>
    response.url().endsWith('/v1/benchmarks/policy-comparison') && response.request().method() === 'POST',
    { timeout: 60_000 },
  )
  await page.getByRole('button', { name: 'Run policy comparison' }).click()
  const comparisonResponse = await comparisonResponsePromise
  assert.equal(comparisonResponse.status(), 200)
  const comparison = await comparisonResponse.json()
  assert.equal(comparison.benchmark_version, 'policy-comparison-v1')
  assert.deepEqual(comparison.episodes.map((episode) => episode.episode_id), ['S01', 'S02'])
  for (const episode of comparison.episodes) {
    assert.equal(episode.intervals, 32)
    assert.deepEqual(episode.policies.map((policy) => policy.id), ['A', 'B', 'C'])
  }
  const episodePanels = page.locator('.benchmark-episode')
  assert.equal(await episodePanels.count(), 2)
  for (const episodeId of ['S01', 'S02']) {
    await episodePanels.filter({ hasText: episodeId }).waitFor({ state: 'visible' })
  }

  const finalState = await readRunAndTrace(initialRunId)
  assert.deepEqual(finalState.run, initialState.run, 'An evaluation round cannot change the run snapshot or ledger.')
  assert.deepEqual(finalState.trace, initialState.trace, 'An evaluation round cannot append trace entries.')

  await page.reload({ waitUntil: 'networkidle' })
  await page.getByText(/Round complete.*snapshot v0/).waitFor({ state: 'visible', timeout: 10_000 })
  const restoredRound = await page.evaluate(async ({ base, id }) => {
    const response = await fetch(`${base}/v1/runs/${id}/evaluation-round`, { credentials: 'include' })
    if (!response.ok) throw new Error('The saved evaluation round could not be restored.')
    return (await response.json()).round
  }, { base: apiUrl, id: initialRunId })
  assert.equal(restoredRound.round_id, result.round_id)
  assert.equal(restoredRound.input_hash, result.input_hash)
  assert.equal(await page.locator('.evaluation-role-card').count(), 3)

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
  mobile.capture_target = 'persisted evaluation round and all specialist briefs'
  mobile.scroll_y = await page.evaluate(() => window.scrollY)
  await page.screenshot({ path: path.join(evidenceDir, 'mobile-360x800.png'), fullPage: false })

  const versionChange = await page.evaluate(async ({ base, id }) => {
    const response = await fetch(`${base}/v1/runs/${id}/events`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        type: 'reservation.created',
        expected_version: 0,
        idempotency_key: 'advance22-ui-stale-event',
        reservation_id: 'advance22-ui-stale',
        family: 'X',
        due_at: '17:15',
        min_energy_kwh: 4.25,
      }),
    })
    let status = response.status
    let body = await response.json()
    if (status === 202 && typeof body.command_id === 'string') {
      for (let attempt = 0; attempt < 30; attempt += 1) {
        await new Promise((resolve) => setTimeout(resolve, 100))
        const commandResponse = await fetch(`${base}/v1/runs/${id}/commands/${body.command_id}`, {
          credentials: 'include',
        })
        if (!commandResponse.ok) throw new Error('The snapshot-change command could not be polled.')
        const command = await commandResponse.json()
        if (command.status === 'applied' || command.status === 'rejected') {
          status = command.receipt_status_code
          body = command.receipt
          break
        }
      }
      if (status === 202) throw new Error('The snapshot-change command remained pending.')
    }
    return { status, body }
  }, { base: apiUrl, id: initialRunId })
  assert.equal(versionChange.status, 200)
  await page.reload({ waitUntil: 'networkidle' })
  await page.getByText('No evaluation round is saved for the current snapshot.').waitFor({ state: 'visible' })
  assert.equal(await page.locator('.evaluation-role-card').count(), 0, 'A prior round must disappear after the snapshot changes.')
  const changedState = await readRunAndTrace(initialRunId)
  assert.deepEqual(changedState.run.ledger, initialState.run.ledger, 'The stale-round UI check cannot change ledger entries.')
  assert.equal(changedState.run.snapshot_version, 1)
  const staleVersionCleared = await page.locator('.evaluation-role-card').count() === 0

  const nextRun = await page.evaluate(async (base) => {
    const response = await fetch(`${base}/v1/runs`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ scenario_id: 'appendix-a', version: '2.0' }),
    })
    if (!response.ok) throw new Error('A second synthetic run could not be created.')
    const created = await response.json()
    sessionStorage.setItem('swapgrid-run-id', created.run_id)
    return created.run_id
  }, apiUrl)
  assert.notEqual(nextRun, initialRunId)
  await page.reload({ waitUntil: 'networkidle' })
  await page.getByText('No evaluation round is saved for the current snapshot.').waitFor({ state: 'visible' })
  assert.equal(await page.locator('.evaluation-role-card').count(), 0, 'A prior run result must not appear on a new run with the same snapshot version.')
  assert.deepEqual(pageErrors, [])

  const evidence = {
    browser: path.basename(browserPath),
    browser_version: browser.version(),
    app_url: appUrl,
    storage: readiness,
    round: {
      round_id: result.round_id,
      snapshot_version: result.snapshot_version,
      input_hash: result.input_hash,
      status: result.status,
      roles: result.roles.map((role) => ({
        role: role.role,
        contract: role.brief.assessment.contract_version,
        status: role.status,
        source: role.brief.assessment.availability ?? role.brief.assessment.source,
        evidence_count: role.brief.assessment.evidence_ids.length,
      })),
      restored_after_reload: restoredRound.round_id === result.round_id,
      run_ledger_unchanged: JSON.stringify(finalState.run) === JSON.stringify(initialState.run),
      round_trace_entries_added: finalState.trace.items.length - initialState.trace.items.length,
      round_reuse_trace_unchanged: JSON.stringify(afterReuse.trace) === JSON.stringify(beforeReuse.trace),
      stale_result_cleared_after_snapshot_change: staleVersionCleared,
      stale_result_cleared_after_run_change: nextRun !== initialRunId,
      ledger_unchanged_after_snapshot_change: JSON.stringify(changedState.run.ledger) === JSON.stringify(initialState.run.ledger),
    },
    policy_comparison: {
      benchmark_version: comparison.benchmark_version,
      episodes: comparison.episodes.map((episode) => ({
        episode_id: episode.episode_id,
        intervals: episode.intervals,
        policy_ids: episode.policies.map((policy) => policy.id),
      })),
      winner_declared: false,
    },
    keyboard: {
      start_visible: startFocus.visible,
      round_visible: roundFocus.visible,
      round_focus_restored: true,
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
