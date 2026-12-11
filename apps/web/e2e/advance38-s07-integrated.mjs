import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { createHash } from 'node:crypto'
import { existsSync, mkdirSync, readFileSync, readdirSync, writeFileSync } from 'node:fs'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const webDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const repoDir = path.resolve(webDir, '..', '..')
const evidenceDir = path.resolve(process.env.SWAPGRID_ADVANCE38_EVIDENCE_DIR
  ?? path.join(repoDir, 'docs', 'validation', 'advance-38-s07-integrated-evidence'))
const scenarios = [
  {
    id: 'stale-telemetry',
    runner: 'advance33-s07-stale-telemetry.mjs',
    prefix: 'swapgrid-advance33-s07-',
    schema: 'swapgrid.advance33.s07.stale-telemetry.evidence.v1',
    validate(evidence) {
      assert.equal(evidence.synthetic, true)
      assert.equal(evidence.age_threshold, null)
      assert.equal(evidence.telemetry_event, 'explicit synthetic operator/scenario event; no physical sensor or inferred age')
      assert.equal(evidence.event.type, 'telemetry.expired')
      assert.equal(evidence.event.status, 'applied')
      assert.equal(evidence.event.fallback_mode, 'EXPORT_ZERO')
      assert.equal(evidence.event.fallback_reason, 'telemetry_expired')
      assert.equal(evidence.event.idempotent_retry_reused_command, true)
      assert.ok(evidence.event.command_id)
      assert.equal(evidence.old_plan.invalidated_by_event, true)
      assert.equal(evidence.stale_choice.status, 'rejected')
      assert.equal(evidence.stale_choice.code, 'stale_decision')
      assert.equal(evidence.stale_choice.ledger_rows_after_rejection, 0)
      assert.equal(evidence.commit.effective_site_export_kw, 0)
      assert.equal(evidence.commit.committed_export_kw, 0)
      assert.equal(evidence.commit.service_feasible, true)
      assert.equal(evidence.commit.ledger_rows, 1)
      assert.equal(evidence.provider_opt_in, false)
      assert.equal(evidence.provider_calls, 0)
      assert.equal(evidence.command_receipts.length, 1)
      assert.equal(evidence.command_receipts[0].status, 'applied')
      assert.equal(evidence.command_receipts[0].ledger_entry.export_kw, 0)
      assert.equal(evidence.command_receipts[0].ledger_entry.mode, 'hold')
      return {
        event: { type: evidence.event.type, snapshot_version: evidence.event.snapshot_version,
          fallback_mode: evidence.event.fallback_mode, fallback_reason: evidence.event.fallback_reason,
          idempotent_retry_reused_command: evidence.event.idempotent_retry_reused_command },
        stale_decision: { status: evidence.stale_choice.status, code: evidence.stale_choice.code,
          ledger_rows: evidence.stale_choice.ledger_rows_after_rejection },
        applied_command: { status: evidence.command_receipts[0].status,
          snapshot_version: evidence.command_receipts[0].ledger_entry.version,
          cursor: evidence.command_receipts[0].ledger_entry.cursor,
          mode: evidence.command_receipts[0].ledger_entry.mode,
          export_kw: evidence.command_receipts[0].ledger_entry.export_kw },
        commit: { snapshot_version: evidence.commit.snapshot_version,
          effective_export_kw: evidence.commit.effective_site_export_kw,
          committed_export_kw: evidence.commit.committed_export_kw,
          ledger_rows: evidence.commit.ledger_rows,
          service_feasible: evidence.commit.service_feasible },
      }
    },
  },
  {
    id: 'infeasible-queue',
    runner: 'advance36-s07-infeasible-queue.mjs',
    prefix: 'swapgrid-advance36-s07-',
    schema: 'swapgrid.advance36.s07.infeasible-queue.evidence.v1',
    validate(evidence) {
      assert.equal(evidence.synthetic, true)
      assert.equal(evidence.providers_enabled, false)
      assert.equal(evidence.provider_calls, 0)
      assert.equal(evidence.event.status, 'applied')
      assert.ok(evidence.event.command_id)
      assert.ok(evidence.plan.candidate_set_id)
      assert.equal(evidence.decision.status, 'ABSTAIN')
      assert.equal(evidence.decision.fallback_code, 'ALL_CANDIDATES_INFEASIBLE')
      assert.deepEqual(evidence.decision.reason_codes, ['ALL_CANDIDATES_INFEASIBLE'])
      assert.equal(evidence.plan.candidates.every((item) => item.export_kw === 0), true)
      const effects = evidence.side_effects
      assert.equal(effects.snapshot_version_before_decision, effects.snapshot_version_after_decision)
      assert.equal(effects.cursor_before_decision, effects.cursor_after_decision)
      assert.equal(effects.ledger_rows_before_decision, 0)
      assert.equal(effects.ledger_rows_after_decision, 0)
      assert.equal(effects.step_post_count, 0)
      assert.equal(effects.decision_quotes, 0)
      assert.equal(effects.step_commands, 0)
      return {
        event_snapshot_version: evidence.event.snapshot_version,
        decision: evidence.decision.status,
        reason: evidence.decision.fallback_code,
        plan_export_kw: evidence.plan.candidates.map((item) => item.export_kw),
        snapshot_version_before_after: [effects.snapshot_version_before_decision, effects.snapshot_version_after_decision],
        cursor_before_after: [effects.cursor_before_decision, effects.cursor_after_decision],
        decision_quotes: effects.decision_quotes,
        step_post_count: effects.step_post_count,
        step_commands: effects.step_commands,
        ledger_rows: effects.ledger_rows_after_decision,
      }
    },
  },
  {
    id: 'model-failure',
    runner: 'advance37-s07-model-failure.mjs',
    prefix: 'swapgrid-advance37-s07-',
    schema: 'swapgrid.advance37.s07.model-failure.evidence.v1',
    validate(evidence) {
      assert.equal(evidence.model_unavailable_injected, 'deterministic fallback stub')
      assert.equal(evidence.state.snapshot_version_before, evidence.state.snapshot_version_after)
      assert.equal(evidence.state.cursor_before, evidence.state.cursor_after)
      assert.equal(evidence.fallback.mode, 'HOLD')
      assert.equal(evidence.fallback.effective_export_kw, 0)
      assert.equal(evidence.fallback.reason_code, 'MODEL_UNAVAILABLE')
      assert.equal(evidence.fallback.post_hold_dispatch_requests, 0)
      assert.equal(evidence.fallback.step_commands, 0)
      assert.equal(evidence.fallback.ledger_rows, 0)
      assert.deepEqual(evidence.fallback.quote_status_counts, [['invalidated', 1]])
      return {
        mode: evidence.fallback.mode,
        effective_export_kw: evidence.fallback.effective_export_kw,
        reason: evidence.fallback.reason_code,
        snapshot_version_before_after: [evidence.state.snapshot_version_before, evidence.state.snapshot_version_after],
        cursor_before_after: [evidence.state.cursor_before, evidence.state.cursor_after],
        invalidated_quotes: evidence.fallback.quote_status_counts,
        post_hold_dispatch_requests: evidence.fallback.post_hold_dispatch_requests,
        step_commands: evidence.fallback.step_commands,
        ledger_rows: evidence.fallback.ledger_rows,
      }
    },
  },
]

function sha256(file) {
  return createHash('sha256').update(readFileSync(file)).digest('hex')
}

function temporaryRoots(prefix) {
  return readdirSync(os.tmpdir(), { withFileTypes: true })
    .filter((entry) => entry.isDirectory() && entry.name.startsWith(prefix))
    .map((entry) => entry.name)
    .sort()
}

function assertLoopbackOrigins(evidence) {
  const origins = evidence.observed_request_origins ?? evidence.observed_origins
  assert.ok(Array.isArray(origins) && origins.length > 0, 'E2E must record observed browser origins')
  for (const origin of origins) {
    const hostname = new URL(origin).hostname.replace(/^\[|\]$/g, '')
    assert.ok(hostname === 'localhost' || hostname === '::1' || /^127\./.test(hostname),
      `Non-loopback browser origin recorded: ${origin}`)
  }
  return origins
}

function assertNoBrowserErrors(evidence) {
  assert.deepEqual(evidence.browser_page_errors ?? [], [])
  assert.deepEqual(evidence.browser_console_errors ?? [], [])
  assert.deepEqual(evidence.browser_errors ?? [], [])
}

function assertAccessibilityAndViewports(evidence) {
  const viewports = Object.values(evidence.viewports ?? {})
  assert.ok(viewports.some((item) => item.viewport?.width === 1280 && item.viewport?.height === 720))
  assert.ok(viewports.some((item) => item.viewport?.width === 360 && item.viewport?.height === 800))
  assert.ok(viewports.length > 0)
  for (const item of viewports) assert.equal(item.horizontalOverflow, false)

  const focusStates = Object.values(evidence.keyboard ?? {})
  assert.ok(focusStates.length > 0)
  for (const focus of focusStates) {
    assert.equal(focus.visible, true)
    assert.equal(focus.outlineStyle, 'solid')
    assert.ok(Number.parseFloat(focus.outlineWidth) >= 3)
  }
}

async function portIsListening(port) {
  return new Promise((resolve) => {
    const socket = net.connect({ host: '127.0.0.1', port })
    let settled = false
    const finish = (isOpen) => {
      if (settled) return
      settled = true
      socket.destroy()
      resolve(isOpen)
    }
    socket.once('connect', () => finish(true))
    socket.once('error', () => finish(false))
    socket.setTimeout(500, () => finish(false))
  })
}

async function runRunner(scenario, scenarioDir) {
  const runnerPath = path.join(path.dirname(fileURLToPath(import.meta.url)), scenario.runner)
  const child = spawn(process.execPath, [runnerPath], {
    cwd: repoDir,
    env: { ...process.env, SWAPGRID_E2E_EVIDENCE_DIR: scenarioDir },
    stdio: 'inherit',
  })
  return new Promise((resolve, reject) => {
    child.once('error', reject)
    child.once('close', (code, signal) => resolve({ code, signal }))
  })
}

mkdirSync(evidenceDir, { recursive: true })
const integrated = []
for (const scenario of scenarios) {
  const scenarioDir = path.join(evidenceDir, scenario.id)
  mkdirSync(scenarioDir, { recursive: true })
  const rootsBefore = temporaryRoots(scenario.prefix)
  console.log(`Running ${scenario.id} in a separate loopback UI/API/SQLite fixture…`)
  const childResult = await runRunner(scenario, scenarioDir)
  assert.equal(childResult.code, 0, `${scenario.runner} exited with ${childResult.code ?? childResult.signal}`)

  const receiptPath = path.join(scenarioDir, 'evidence.json')
  assert.ok(existsSync(receiptPath), `${scenario.runner} did not write evidence.json`)
  const evidence = JSON.parse(readFileSync(receiptPath, 'utf8'))
  assert.equal(evidence.schema, scenario.schema)
  assert.match(String(evidence.browser), /edge|msedge/i, 'The integrated evidence must come from Microsoft Edge')
  assert.ok(evidence.browser_version)
  assert.match(String(evidence.transport), /loopback/i)
  const checks = scenario.validate(evidence)
  const origins = assertLoopbackOrigins(evidence)
  assertNoBrowserErrors(evidence)
  assertAccessibilityAndViewports(evidence)

  const screenshots = evidence.screenshots.map((screenshot) => {
    assert.equal(path.basename(screenshot.file), screenshot.file, 'Screenshot path must remain inside its evidence folder')
    const imagePath = path.join(scenarioDir, screenshot.file)
    assert.ok(existsSync(imagePath), `Missing screenshot: ${screenshot.file}`)
    assert.equal(sha256(imagePath), screenshot.sha256, `Screenshot hash mismatch: ${screenshot.file}`)
    assert.ok([1280, 360].includes(screenshot.viewport?.width))
    assert.ok([720, 800].includes(screenshot.viewport?.height))
    return {
      path: path.relative(evidenceDir, imagePath).split(path.sep).join('/'),
      viewport: screenshot.viewport,
      sha256: screenshot.sha256,
    }
  })
  assert.ok(screenshots.some((item) => item.viewport.width === 1280 && item.viewport.height === 720))
  assert.ok(screenshots.some((item) => item.viewport.width === 360 && item.viewport.height === 800))

  const originsWithPorts = new Set(origins.map((origin) => Number(new URL(origin).port)).filter(Number.isInteger))
  for (const port of evidence.temporary_ports ?? evidence.cleanup?.temporary_ports ?? []) originsWithPorts.add(port)
  assert.ok(originsWithPorts.size > 0, 'The E2E must expose its temporary loopback ports in evidence')
  const remainingListeners = []
  for (const port of originsWithPorts) {
    if (await portIsListening(port)) remainingListeners.push(port)
  }
  assert.deepEqual(remainingListeners, [], 'A temporary API or UI listener remained after its runner exited')

  const rootsAfter = temporaryRoots(scenario.prefix)
  assert.deepEqual(rootsAfter, rootsBefore, 'A new temporary SQLite root remained after its runner exited')
  if (evidence.cleanup?.database_removed !== undefined) assert.equal(evidence.cleanup.database_removed, true)
  if (evidence.database_removed !== undefined) assert.equal(evidence.database_removed, true)
  const receiptRelativePath = path.relative(evidenceDir, receiptPath).split(path.sep).join('/')
  integrated.push({
    id: scenario.id,
    runner: scenario.runner,
    run_id: evidence.run_id,
    browser: evidence.browser,
    browser_version: evidence.browser_version,
    checks,
    receipt: { path: receiptRelativePath, sha256: sha256(receiptPath) },
    screenshots,
    loopback_origins: origins,
    cleanup: {
      runner_exit_code: childResult.code,
      temporary_ports: [...originsWithPorts].sort((a, b) => a - b),
      remaining_listeners: remainingListeners,
      temporary_database_root_removed: true,
    },
  })
}

const receipt = {
  schema: 'swapgrid.advance38.s07.integrated.evidence.v1',
  generated_at: new Date().toISOString(),
  classification: 'local synthetic integration evidence; S07 remains PARTIAL',
  scope: {
    scenarios: ['synthetic telemetry.expired', 'infeasible firm reservation', 'provider_unavailable deterministic fallback'],
    browser: 'Microsoft Edge',
    temporary_ui_api_sqlite: true,
    browser_network_loopback_only: true,
    provider_calls: 0,
    real_providers_or_models: false,
    local_ai: false,
    hardware: false,
    physical_transactions: false,
    deployment: false,
  },
  scenarios: integrated,
}
const receiptPath = path.join(evidenceDir, 'evidence.json')
writeFileSync(receiptPath, JSON.stringify(receipt, null, 2) + '\n', 'utf8')
receipt.receipt_sha256 = sha256(receiptPath)
console.log(JSON.stringify(receipt, null, 2))
