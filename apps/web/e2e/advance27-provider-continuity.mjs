import assert from 'node:assert/strict'
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium } from 'playwright-core'

const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const repoDir = path.resolve(webDir, '..', '..')
const evidenceDir = path.resolve(
  process.env.SWAPGRID_E2E_EVIDENCE_DIR ?? path.join(repoDir, 'docs', 'validation', 'advance-28-e2e'),
)
const appUrl = process.env.SWAPGRID_E2E_APP_URL ?? 'http://127.0.0.1:4191/'
const app = new URL(appUrl)
assert.equal(app.protocol, 'http:')
assert.ok(['127.0.0.1', 'localhost', '::1'].includes(app.hostname), 'Advance 27 accepts loopback only.')
const origin = app.origin
const providerLogPath = process.env.SWAPGRID_E2E_PROVIDER_LOG
  ?? path.join(evidenceDir, 'provider-calls.jsonl')

const browserCandidates = [
  process.env.SWAPGRID_BROWSER_PATH,
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
].filter(Boolean)
const browserPath = browserCandidates.find((candidate) => existsSync(candidate))
assert.ok(browserPath, 'Set SWAPGRID_BROWSER_PATH to an installed Microsoft Edge executable.')

mkdirSync(evidenceDir, { recursive: true })
const readProviderEvents = () => {
  if (!existsSync(providerLogPath)) return []
  return readFileSync(providerLogPath, 'utf8')
    .split(/\r?\n/)
    .filter(Boolean)
    .map((line) => JSON.parse(line))
}
const waitForLateResponse = async () => {
  for (let attempt = 0; attempt < 80; attempt += 1) {
    if (readProviderEvents().some((event) => event.phase === 'after_timeout')) return
    await new Promise((resolve) => setTimeout(resolve, 50))
  }
  throw new Error('The local provider stub did not emit its delayed response.')
}
const measureOverflow = (page) => page.evaluate(() => ({
  viewport: { width: innerWidth, height: innerHeight },
  documentWidth: document.documentElement.scrollWidth,
  bodyWidth: document.body.scrollWidth,
  horizontalOverflow: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) > innerWidth,
}))
const focusWithKeyboard = async (page, locator) => {
  await page.evaluate(() => {
    if (document.activeElement instanceof HTMLElement) document.activeElement.blur()
  })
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
const observeLoopbackOnly = async (page, requestUrls, pageErrors, consoleErrors) => {
  await page.route('**/*', async (route) => {
    const requested = new URL(route.request().url())
    if (requested.origin !== origin) {
      await route.abort('blockedbyclient')
      return
    }
    await route.continue()
  })
  page.on('request', (request) => requestUrls.push(request.url()))
  page.on('pageerror', (error) => pageErrors.push(error.message))
  page.on('console', (message) => {
    if (message.type() === 'error') consoleErrors.push(message.text())
  })
}
const postByKeyboard = async (page, button, requestSuffix) => {
  const focus = await focusWithKeyboard(page, button)
  assert.equal(focus.visible, true)
  const responsePromise = page.waitForResponse((response) =>
    response.url().endsWith(requestSuffix) && response.request().method() === 'POST')
  await page.keyboard.press('Enter')
  const response = await responsePromise
  assert.equal(response.status(), 200, requestSuffix)
  return { focus, body: await response.json() }
}

const health = await fetch(origin + '/healthz')
assert.equal(health.status, 200)
assert.deepEqual(await health.json(), { status: 'ok' })
const readinessResponse = await fetch(origin + '/readyz')
assert.equal(readinessResponse.status, 200)
assert.equal((await readinessResponse.json()).profile, 'sqlite')

const browser = await chromium.launch({ headless: true, executablePath: browserPath })
const context = await browser.newContext({ viewport: { width: 1280, height: 720 } })
const page = await context.newPage()
let fallbackContext
const requestUrls = []
const pageErrors = []
const consoleErrors = []
const responseFailures = []
await observeLoopbackOnly(page, requestUrls, pageErrors, consoleErrors)
page.on('response', (response) => {
  if (response.status() >= 400) responseFailures.push({ url: response.url(), status: response.status() })
})

try {
  await page.goto(origin, { waitUntil: 'networkidle' })
  const startButton = page.getByRole('button', { name: 'Run the grid squeeze' })
  const startFocus = await focusWithKeyboard(page, startButton)
  assert.equal(startFocus.visible, true)
  await page.keyboard.press('Enter')
  await page.getByRole('heading', { name: '24-hour replay' }).waitFor({ state: 'visible' })
  const runId = await page.evaluate(() => sessionStorage.getItem('swapgrid-run-id'))
  assert.ok(runId)

  const before = await page.evaluate(async (id) => {
    const [runResponse, traceResponse] = await Promise.all([
      fetch('/v1/runs/' + encodeURIComponent(id), { credentials: 'include' }),
      fetch('/v1/runs/' + encodeURIComponent(id) + '/trace', { credentials: 'include' }),
    ])
    if (!runResponse.ok || !traceResponse.ok) throw new Error('Could not read the initial run state.')
    return { run: await runResponse.json(), trace: await traceResponse.json() }
  }, runId)

  const roundButton = page.getByRole('button', { name: 'Start evaluation round' })
  const roundFocus = await focusWithKeyboard(page, roundButton)
  assert.equal(roundFocus.visible, true)
  const roundResponsePromise = page.waitForResponse((response) =>
    response.url().endsWith('/v1/runs/' + runId + '/evaluation-round')
    && response.request().method() === 'POST')
  await page.keyboard.press('Enter')
  const roundResponse = await roundResponsePromise
  assert.equal(roundResponse.status(), 200)
  const round = await roundResponse.json()
  assert.equal(round.status, 'complete')
  assert.deepEqual(round.pending_roles, [])
  await page.getByRole('button', { name: 'Reuse saved round' }).waitFor({ state: 'visible' })
  const roundRoles = Object.fromEntries(round.roles.map((item) => [item.role, item]))
  assert.equal(roundRoles.market.brief.assessment.availability, 'LIVE')
  assert.equal(roundRoles.market.brief.assessment.provider, 'groq')
  assert.equal(roundRoles.service.brief.assessment.availability, 'LIVE')
  assert.equal(roundRoles.service.brief.assessment.provider, 'groq')
  assert.equal(roundRoles.health_capacity.brief.assessment.contract_version, 'health-capacity-specialist.v1')
  assert.equal(roundRoles.health_capacity.brief.assessment.availability, 'PROVIDER_FALLBACK')
  assert.equal(roundRoles.health_capacity.brief.assessment.provider, 'cloudflare')
  assert.equal(roundRoles.health_capacity.brief.assessment.model, '@cf/openai/gpt-oss-20b')
  assert.equal(roundRoles.decision.brief.assessment.source, 'LOCAL_DETERMINISTIC_POLICY')
  assert.match(
    await page.locator('.evaluation-role-card').filter({ hasText: 'Market' }).innerText(),
    /LIVE/,
  )
  assert.match(
    await page.locator('.evaluation-role-card').filter({ hasText: 'Swap service' }).innerText(),
    /LIVE/,
  )
  assert.match(
    await page.locator('.evaluation-role-card').filter({ hasText: 'Health and capacity' }).innerText(),
    /PROVIDER FALLBACK/,
  )
  assert.match(
    await page.locator('.evaluation-role-card').filter({ hasText: 'Decisor' }).innerText(),
    /DETERMINISTIC/,
  )

  const savedRound = await page.evaluate(async (id) => {
    const response = await fetch('/v1/runs/' + encodeURIComponent(id) + '/evaluation-round', {
      credentials: 'include',
    })
    if (!response.ok) throw new Error('The saved evaluation round could not be read.')
    return (await response.json()).round
  }, runId)
  assert.deepEqual(savedRound, round)
  const roundState = await page.evaluate(async (id) => {
    const [runResponse, traceResponse] = await Promise.all([
      fetch('/v1/runs/' + encodeURIComponent(id), { credentials: 'include' }),
      fetch('/v1/runs/' + encodeURIComponent(id) + '/trace', { credentials: 'include' }),
    ])
    return { run: await runResponse.json(), trace: await traceResponse.json() }
  }, runId)
  assert.equal(roundState.run.snapshot_version, before.run.snapshot_version)
  assert.deepEqual(roundState.run.ledger, before.run.ledger)

  const r01 = { body: roundRoles.health_capacity.brief.assessment }
  assert.equal(r01.body.snapshot_version, before.run.snapshot_version)

  const marketRequest = page.getByRole('button', { name: 'Request market assessment' })
  const serviceRequest = page.getByRole('button', { name: 'Request service assessment' })
  const r02 = await postByKeyboard(page, serviceRequest, '/v1/runs/' + runId + '/service-assessment')
  assert.equal(r02.body.availability, 'PROVIDER_FALLBACK')
  assert.equal(r02.body.provider, 'cloudflare')
  assert.equal(r02.body.snapshot_version, before.run.snapshot_version)
  await waitForLateResponse()
  assert.match(await page.locator('.service-assessment-result').innerText(), /PROVIDER[ _]FALLBACK/)
  const r02Round = await page.evaluate(async (id) => {
    const response = await fetch('/v1/runs/' + encodeURIComponent(id) + '/evaluation-round', {
      credentials: 'include',
    })
    return (await response.json()).round
  }, runId)
  assert.deepEqual(r02Round, round, 'The late provider reply must not reopen the saved decision.')

  const desktop = await measureOverflow(page)
  assert.deepEqual(desktop.viewport, { width: 1280, height: 720 })
  assert.equal(desktop.horizontalOverflow, false)
  await page.locator('.evaluation-round-panel').scrollIntoViewIfNeeded()
  await page.screenshot({ path: path.join(evidenceDir, 'desktop-1280x720.png'), fullPage: false })

  await page.setViewportSize({ width: 360, height: 800 })
  await page.locator('.evaluation-round-panel').scrollIntoViewIfNeeded()
  const mobileRoundFocus = await focusWithKeyboard(
    page,
    page.getByRole('button', { name: 'Reuse saved round' }),
  )
  assert.equal(mobileRoundFocus.visible, true)
  await page.screenshot({ path: path.join(evidenceDir, 'mobile-keyboard-focus-360x800.png'), fullPage: false })
  await page.locator('.evaluation-role-card').filter({ hasText: 'Health and capacity' }).scrollIntoViewIfNeeded()
  const mobile = await measureOverflow(page)
  assert.deepEqual(mobile.viewport, { width: 360, height: 800 })
  assert.equal(mobile.horizontalOverflow, false)
  mobile.capture_target = 'Health and capacity provider fallback result'
  mobile.scroll_y = await page.evaluate(() => window.scrollY)
  await page.screenshot({ path: path.join(evidenceDir, 'mobile-360x800.png'), fullPage: false })
  await page.setViewportSize({ width: 1280, height: 720 })

  const r03Quota = await postByKeyboard(page, marketRequest, '/v1/runs/' + runId + '/market-assessment')
  assert.equal(r03Quota.body.availability, 'DETERMINISTIC')
  assert.equal(r03Quota.body.fallback_reason, 'live_quota_exhausted')
  assert.equal(readProviderEvents().filter((event) => !event.phase).length, 6)

  const afterAssessments = await page.evaluate(async (id) => {
    const [runResponse, traceResponse, roundResponse] = await Promise.all([
      fetch('/v1/runs/' + encodeURIComponent(id), { credentials: 'include' }),
      fetch('/v1/runs/' + encodeURIComponent(id) + '/trace', { credentials: 'include' }),
      fetch('/v1/runs/' + encodeURIComponent(id) + '/evaluation-round', { credentials: 'include' }),
    ])
    return {
      run: await runResponse.json(),
      trace: await traceResponse.json(),
      round: (await roundResponse.json()).round,
    }
  }, runId)
  assert.deepEqual(afterAssessments.run, roundState.run, 'Assessments and the late reply must not alter margin or snapshot.')
  assert.deepEqual(afterAssessments.trace, roundState.trace, 'Read-only provider continuity must not add an event after the round is settled.')
  assert.deepEqual(afterAssessments.round, round)

  const stepButton = page.getByRole('button', { name: 'Advance one step' })
  const stepFocus = await focusWithKeyboard(page, stepButton)
  assert.equal(stepFocus.visible, true)
  const stepResponsePromise = page.waitForResponse((response) =>
    response.url().endsWith('/v1/runs/' + runId + '/step')
    && response.request().method() === 'POST')
  await page.keyboard.press('Enter')
  const stepResponse = await stepResponsePromise
  assert.ok([200, 202].includes(stepResponse.status()))
  await page.waitForFunction(() => document.querySelector('progress')?.value === 1, undefined, { timeout: 30_000 })
  const committed = await page.evaluate(async (id) => {
    const [runResponse, traceResponse] = await Promise.all([
      fetch('/v1/runs/' + encodeURIComponent(id), { credentials: 'include' }),
      fetch('/v1/runs/' + encodeURIComponent(id) + '/trace', { credentials: 'include' }),
    ])
    return { run: await runResponse.json(), trace: await traceResponse.json() }
  }, runId)
  assert.equal(committed.run.cursor, 1)
  assert.equal(committed.run.snapshot_version, before.run.snapshot_version + 1)
  const newTraceEvents = committed.trace.items.filter((item) => item.seq > roundState.trace.items.length)
  assert.equal(newTraceEvents.length, 1, 'The continuity flow must have one final simulation commit event.')
  assert.equal(
    requestUrls.filter((url) => url.endsWith('/v1/runs/' + runId + '/step')).length,
    1,
    'The UI must submit one simulation step.',
  )

  fallbackContext = await browser.newContext({ viewport: { width: 1280, height: 720 } })
  const fallbackPage = await fallbackContext.newPage()
  await observeLoopbackOnly(fallbackPage, requestUrls, pageErrors, consoleErrors)
  fallbackPage.on('response', (response) => {
    if (response.status() >= 400) responseFailures.push({ url: response.url(), status: response.status() })
  })
  await fallbackPage.goto(origin, { waitUntil: 'networkidle' })
  const fallbackStart = fallbackPage.getByRole('button', { name: 'Run the grid squeeze' })
  const fallbackStartFocus = await focusWithKeyboard(fallbackPage, fallbackStart)
  assert.equal(fallbackStartFocus.visible, true)
  await fallbackPage.keyboard.press('Enter')
  await fallbackPage.getByRole('heading', { name: '24-hour replay' }).waitFor({ state: 'visible' })
  const fallbackRunId = await fallbackPage.evaluate(() => sessionStorage.getItem('swapgrid-run-id'))
  assert.ok(fallbackRunId)
  const fallbackBefore = await fallbackPage.evaluate(async (id) => {
    const [runResponse, traceResponse] = await Promise.all([
      fetch('/v1/runs/' + encodeURIComponent(id), { credentials: 'include' }),
      fetch('/v1/runs/' + encodeURIComponent(id) + '/trace', { credentials: 'include' }),
    ])
    return { run: await runResponse.json(), trace: await traceResponse.json() }
  }, fallbackRunId)
  const r03Request = fallbackPage.getByRole('button', { name: 'Request market assessment' })
  const r03 = await postByKeyboard(fallbackPage, r03Request, '/v1/runs/' + fallbackRunId + '/market-assessment')
  assert.equal(r03.body.availability, 'DETERMINISTIC')
  assert.equal(r03.body.provider, null)
  assert.equal(r03.body.model, null)
  assert.equal(r03.body.fallback_reason, 'provider_unavailable')
  assert.match(await fallbackPage.locator('.market-assessment-result').innerText(), /DETERMINISTIC/)
  const fallbackAfter = await fallbackPage.evaluate(async (id) => {
    const [runResponse, traceResponse] = await Promise.all([
      fetch('/v1/runs/' + encodeURIComponent(id), { credentials: 'include' }),
      fetch('/v1/runs/' + encodeURIComponent(id) + '/trace', { credentials: 'include' }),
    ])
    return { run: await runResponse.json(), trace: await traceResponse.json() }
  }, fallbackRunId)
  assert.deepEqual(fallbackAfter.run, fallbackBefore.run)
  assert.deepEqual(fallbackAfter.trace, fallbackBefore.trace)

  const fallbackDesktop = await measureOverflow(fallbackPage)
  assert.deepEqual(fallbackDesktop.viewport, { width: 1280, height: 720 })
  assert.equal(fallbackDesktop.horizontalOverflow, false)
  await fallbackPage.locator('.market-assessment-result').scrollIntoViewIfNeeded()
  await fallbackPage.screenshot({ path: path.join(evidenceDir, 'deterministic-fallback-1280x720.png'), fullPage: false })

  await fallbackPage.setViewportSize({ width: 360, height: 800 })
  await fallbackPage.locator('.market-assessment-result').scrollIntoViewIfNeeded()
  const fallbackMobile = await measureOverflow(fallbackPage)
  assert.deepEqual(fallbackMobile.viewport, { width: 360, height: 800 })
  assert.equal(fallbackMobile.horizontalOverflow, false)
  await fallbackPage.screenshot({ path: path.join(evidenceDir, 'deterministic-fallback-360x800.png'), fullPage: false })

  await fallbackPage.goto(origin + '/replay/', { waitUntil: 'networkidle' })
  await fallbackPage.getByRole('heading', { name: 'SwapGrid Desk simulation playback' }).waitFor({ state: 'visible' })
  await fallbackPage.getByRole('status').filter({ hasText: '96 intervals' }).waitFor({ state: 'visible' })
  assert.equal(await fallbackPage.locator('#ledger-rows tr').count(), 96)
  await fallbackPage.keyboard.press('Tab')
  const skipFocus = await fallbackPage.evaluate(() => ({
    label: document.activeElement?.textContent?.trim(),
    visible: document.activeElement?.matches(':focus-visible'),
  }))
  assert.deepEqual(skipFocus, { label: 'Skip to replay', visible: true })
  const nextButton = fallbackPage.getByRole('button', { name: 'Next interval' })
  const replayNextFocus = await focusWithKeyboard(fallbackPage, nextButton)
  assert.equal(replayNextFocus.visible, true)
  await fallbackPage.keyboard.press('Enter')
  await fallbackPage.getByText(/Interval 1 of 96/).waitFor({ state: 'visible' })
  const replayMobile = await measureOverflow(fallbackPage)
  assert.equal(replayMobile.horizontalOverflow, false)
  await fallbackPage.screenshot({ path: path.join(evidenceDir, 'replay-360x800.png'), fullPage: false })

  const providerEvents = readProviderEvents()
  const calls = providerEvents.filter((event) => !event.phase)
  assert.equal(calls.length, 8)
  assert.deepEqual(calls.map((event) => [event.provider, event.role, event.status]), [
    ['groq', 'market', 'validated_response'],
    ['groq', 'service', 'validated_response'],
    ['groq', 'health_capacity', 'http_429'],
    ['cloudflare', 'health_capacity', 'validated_response'],
    ['groq', 'service', 'timeout'],
    ['cloudflare', 'service', 'validated_response'],
    ['cloudflare', 'market', 'http_503'],
    ['gemini', 'market', 'http_503'],
  ])
  assert.ok(calls.slice(0, 4).every((event) => event.snapshot_version === before.run.snapshot_version))
  assert.equal(calls[2].snapshot_version, calls[3].snapshot_version)
  assert.equal(calls[2].input_hash, calls[3].input_hash)
  assert.equal(calls[2].role, 'health_capacity')
  assert.equal(calls[3].role, 'health_capacity')
  assert.equal(calls[2].input_hash, r01.body.input_hash)
  assert.ok(calls[4].timeout_seconds <= 0.2)
  const lateResponse = providerEvents.find((event) => event.phase === 'after_timeout')
  assert.equal(lateResponse.accepted_by_api, false)
  assert.equal(lateResponse.input_hash, calls[4].input_hash)
  assert.equal(lateResponse.snapshot_version, calls[4].snapshot_version)
  assert.deepEqual(
    calls.slice(6).map((event) => event.provider),
    ['cloudflare', 'gemini'],
    'The circuit-open Groq provider is not called again; the remaining providers are attempted once.',
  )
  assert.ok(calls.slice(0, 6).some((event) => event.provider === 'groq' && event.status === 'http_429'))

  const evidence = {
    browser: path.basename(browserPath),
    browser_version: browser.version(),
    api_origin: origin,
    readiness_profile: 'sqlite',
    provider_transport: 'in-process local fake; no provider network requests',
    cases: {
      R01: {
        market_and_service_completed_on_groq: true,
        pending_health_capacity_attempt: 'groq 429',
        fallback_provider: r01.body.provider,
        input_hash_preserved: calls[2].input_hash === calls[3].input_hash,
        only_pending_role_retried: calls[2].role === calls[3].role && calls[2].role === 'health_capacity',
        snapshot_version: r01.body.snapshot_version,
        specialist_labels: ['LIVE', 'PROVIDER FALLBACK', 'DETERMINISTIC'],
        evaluation_round_read_only: true,
      },
      R02: {
        late_response_after_timeout: true,
        accepted_by_api: lateResponse.accepted_by_api,
        fallback_provider: r02.body.provider,
        saved_decision_unchanged: true,
        run_and_trace_unchanged: true,
      },
      R03: {
        same_session_quota_result: r03Quota.body.fallback_reason,
        provider_outcomes: {
          groq: 'service timeout earlier; not retried after its circuit opened',
          cloudflare: 'http_503',
          gemini: 'http_503',
        },
        fallback: r03.body.availability,
        reason: r03.body.fallback_reason,
        snapshot_and_trace_unchanged: true,
        replay_navigated_and_played: true,
      },
    },
    one_step_commit: {
      post_requests: requestUrls.filter((url) => url.endsWith('/v1/runs/' + runId + '/step')).length,
      cursor: committed.run.cursor,
      snapshot_version: committed.run.snapshot_version,
      new_trace_events: newTraceEvents.length,
      new_trace_event_types: newTraceEvents.map((item) => item.type),
    },
    keyboard: {
      start_visible: startFocus.visible,
      evaluation_round_visible: roundFocus.visible,
      service_timeout_visible: r02.focus.visible,
      quota_fallback_visible: r03Quota.focus.visible,
      deterministic_fallback_visible: r03.focus.visible,
      new_session_visible: fallbackStartFocus.visible,
      step_visible: stepFocus.visible,
      mobile_evaluation_round_focus: mobileRoundFocus,
      mobile_focus_screenshot: 'mobile-keyboard-focus-360x800.png',
      replay_skip_link_visible: skipFocus.visible,
      replay_next_visible: replayNextFocus.visible,
      activation: 'Tab and Enter',
    },
    viewports: [desktop, mobile, fallbackDesktop, fallbackMobile, replayMobile],
    browser_requests: [...new Set(requestUrls.map((url) => new URL(url).pathname))],
    browser_external_requests: requestUrls.filter((url) => new URL(url).origin !== origin),
    page_errors: pageErrors,
    console_errors: consoleErrors,
    response_failures: responseFailures,
  }
  assert.deepEqual(evidence.browser_external_requests, [])
  assert.deepEqual(pageErrors, [])
  assert.deepEqual(consoleErrors, [])
  assert.deepEqual(responseFailures, [])
  writeFileSync(path.join(evidenceDir, 'browser-evidence.json'), JSON.stringify(evidence, null, 2) + '\n')
  writeFileSync(providerLogPath, providerEvents.map((event) => JSON.stringify(event)).join('\n') + '\n')
  process.stdout.write(JSON.stringify(evidence, null, 2) + '\n')
} finally {
  if (fallbackContext) await fallbackContext.close()
  await context.close()
  await browser.close()
}
