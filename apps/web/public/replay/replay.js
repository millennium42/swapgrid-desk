const ARTIFACT_ID = 'swapgrid.recorded-replay.v1'
const ARTIFACT_VERSION = '1.0.0'
const ENVELOPE_VERSION = 1
const INTERVALS = 96

function fail(message) {
  throw new Error(message)
}

function stableValue(value) {
  if (Array.isArray(value)) return value.map(stableValue)
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.keys(value).sort().map((key) => [key, stableValue(value[key])]))
  }
  return value
}

function jsonEqual(left, right) {
  return JSON.stringify(stableValue(left)) === JSON.stringify(stableValue(right))
}

export function validateReplayPayload(payload) {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) fail('Replay payload is not an object.')
  if (payload.artifact_id !== ARTIFACT_ID || payload.artifact_version !== ARTIFACT_VERSION
      || payload.kind !== 'recorded_simulation' || payload.label !== 'RECORDED REPLAY') {
    fail('Replay artifact identity or version is invalid.')
  }

  const labels = payload.labels
  if (!labels || labels.primary !== 'RECORDED REPLAY'
      || labels.simulation !== 'Recorded simulation with synthetic inputs'
      || labels.provider_calls !== false || labels.model_calls !== false
      || labels.real_tariff_inputs !== false || labels.device_control !== false
      || labels.backend_required_for_playback !== false) {
    fail('Replay scope labels are missing or unsafe.')
  }
  const provenance = payload.provenance
  if (!provenance || provenance.synthetic_inputs !== true
      || provenance.real_tariff_inputs !== false || provenance.device_control !== false
      || provenance.live_provider_calls !== false || provenance.model_calls !== false
      || provenance.backend_required_for_playback !== false
      || provenance.source_api_origin_class !== 'loopback'
      || !/^[0-9a-f]{40}$/.test(provenance.source_commit ?? '')
      || !/^[0-9a-f-]{36}$/i.test(provenance.source_run_id ?? '')) {
    fail('Replay source provenance is missing or unsafe.')
  }
  if (payload.interval_minutes !== 15) fail('Replay interval duration is invalid.')

  const run = payload.run
  if (!run || run.status !== 'completed' || run.scenario_id !== 'appendix-a'
      || run.scenario_version !== '2.0' || run.cursor !== INTERVALS
      || run.snapshot_version !== INTERVALS || run.run_id !== provenance.source_run_id) {
    fail('Replay run metadata is incomplete.')
  }
  const snapshots = payload.snapshots
  const ledger = payload.ledger
  const receipts = payload.receipts
  const trace = payload.trace
  if (!Array.isArray(snapshots) || snapshots.length !== INTERVALS + 1) fail('Replay has no complete snapshot sequence.')
  if (!Array.isArray(ledger) || ledger.length !== INTERVALS) fail('Replay ledger is empty or incomplete.')
  if (!Array.isArray(receipts) || receipts.length !== INTERVALS) fail('Replay receipts are empty or incomplete.')
  if (!Array.isArray(trace) || trace.length !== INTERVALS + 1) fail('Replay trace is empty or incomplete.')

  let firstTimestamp = null
  for (const [index, snapshot] of snapshots.entries()) {
    const cursor = index
    const expectedStatus = cursor === 0 ? 'open' : cursor === INTERVALS ? 'completed' : 'running'
    if (!snapshot || snapshot.cursor !== cursor || snapshot.snapshot_version !== cursor
        || snapshot.status !== expectedStatus || snapshot.run_id !== run.run_id
        || snapshot.scenario_id !== run.scenario_id || snapshot.scenario_version !== run.scenario_version
        || !Array.isArray(snapshot.packs) || !snapshot.metrics) {
      fail(`Replay snapshot order or contents are invalid at cursor ${cursor}.`)
    }
    const timestamp = Date.parse(snapshot.virtual_time)
    if (!Number.isFinite(timestamp)) fail(`Replay time is invalid at cursor ${cursor}.`)
    if (firstTimestamp === null) firstTimestamp = timestamp
    if (timestamp !== firstTimestamp + cursor * 15 * 60 * 1000) fail(`Replay time is out of order at cursor ${cursor}.`)
  }

  if (trace[0]?.type !== 'run.created' || trace[0]?.seq !== 1
      || !trace.slice(1).every((event, index) => event?.type === 'step.committed'
        && event.seq === index + 2 && event.snapshot_version === index + 1)) {
    fail('Replay trace sequence is out of order or incomplete.')
  }
  if (!receipts.every((item, index) => item?.status === 'applied'
      && item.operation === 'step'
      && item.expected_version === index
      && item.receipt_status_code === 200
      && item.receipt?.run_id === run.run_id
      && item.receipt.cursor === index + 1
      && item.receipt.snapshot_version === index + 1
      && jsonEqual(item.receipt.ledger_entry, ledger[index])
      && jsonEqual(snapshots[index + 1].last_ledger_entry, ledger[index]))) {
    fail('Replay command receipts do not match the ordered ledger.')
  }
  if (!payload.report || payload.report.trace_events !== trace.length
      || payload.report.ledger_entries !== ledger.length
      || payload.report.trace_id !== run.run_id
      || !jsonEqual(payload.report.metrics, snapshots.at(-1).metrics)) {
    fail('Replay report summary does not match the captured data.')
  }
  return payload
}

export async function verifyReplayEnvelope(envelope, cryptoProvider = globalThis.crypto) {
  if (!envelope || typeof envelope !== 'object' || Array.isArray(envelope)
      || envelope.artifact_id !== ARTIFACT_ID || envelope.envelope_version !== ENVELOPE_VERSION
      || typeof envelope.payload_json !== 'string'
      || !/^[0-9a-f]{64}$/.test(envelope.payload_sha256 ?? '')) {
    fail('Replay integrity envelope is invalid.')
  }
  if (!cryptoProvider?.subtle?.digest) fail('SHA-256 verification is not available in this browser.')
  const digest = await cryptoProvider.subtle.digest('SHA-256', new TextEncoder().encode(envelope.payload_json))
  const actualHash = [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, '0')).join('')
  if (actualHash !== envelope.payload_sha256) fail('Replay integrity check failed.')
  let payload
  try {
    payload = JSON.parse(envelope.payload_json)
  } catch {
    fail('Replay payload is not valid JSON.')
  }
  return validateReplayPayload(payload)
}

export async function loadRecordedReplay(fetcher = globalThis.fetch, cryptoProvider = globalThis.crypto) {
  const response = await fetcher('./recorded.v1.json', { headers: { Accept: 'application/json' } })
  if (!response.ok) fail(`Replay artifact request failed with HTTP ${response.status}.`)
  return verifyReplayEnvelope(await response.json(), cryptoProvider)
}

function formatNumber(value, digits = 3) {
  return Number.isFinite(value) ? Number(value).toFixed(digits) : '—'
}

function appendText(element, value) {
  element.textContent = value == null ? '—' : String(value)
}

function mountReplay(documentRef, payload) {
  const byId = (id) => documentRef.getElementById(id)
  const status = byId('load-status')
  const previous = byId('previous')
  const playPause = byId('play-pause')
  const next = byId('next')
  const reset = byId('reset')
  const range = byId('position-range')
  const progress = byId('playback-progress')
  const intervalCount = payload.ledger.length
  let cursor = 0
  let timer = null

  appendText(byId('run-id'), payload.run.run_id)
  appendText(byId('scenario-version'), `${payload.run.scenario_id} · v${payload.run.scenario_version} · ${payload.scenario.mpc_tariff_profile.version}`)
  appendText(byId('source-commit'), payload.provenance.source_commit)
  appendText(byId('recorded-at'), payload.run.created_at)
  appendText(byId('strategy'), payload.run.strategy)
  status.textContent = `Recorded replay verified. ${intervalCount} intervals from a persisted deterministic simulation with synthetic inputs. No API/backend is required for playback.`

  const ledgerBody = byId('ledger-rows')
  payload.ledger.forEach((entry, index) => {
    const row = documentRef.createElement('tr')
    row.dataset.cursor = String(index + 1)
    const values = [
      index + 1,
      entry.virtual_time,
      String(entry.mode).toUpperCase(),
      formatNumber(entry.import_kwh),
      formatNumber(entry.export_kwh),
      formatNumber(entry.margin_brl),
    ]
    for (const value of values) {
      const cell = documentRef.createElement('td')
      cell.textContent = String(value)
      row.append(cell)
    }
    ledgerBody.append(row)
  })

  const traceList = byId('trace-events')
  payload.trace.forEach((event) => {
    const item = documentRef.createElement('li')
    item.textContent = `#${event.seq} · ${event.type} · snapshot ${event.snapshot_version} · ${event.at}`
    traceList.append(item)
  })

  function render() {
    const snapshot = payload.snapshots[cursor]
    const entry = cursor > 0 ? payload.ledger[cursor - 1] : null
    appendText(byId('position-label'), cursor === 0
      ? `Interval 0 of ${intervalCount} · initial snapshot · ${snapshot.virtual_time}`
      : `Interval ${cursor} of ${intervalCount} · ${snapshot.virtual_time}`)
    appendText(byId('mode'), entry ? String(entry.mode).toUpperCase() : 'Initial snapshot')
    appendText(byId('import-kwh'), entry ? `${formatNumber(entry.import_kwh)} kWh` : '—')
    appendText(byId('export-kwh'), entry ? `${formatNumber(entry.export_kwh)} kWh` : '—')
    appendText(byId('margin'), entry ? `R$ ${formatNumber(entry.margin_brl)}` : '—')
    appendText(byId('total-margin'), `R$ ${formatNumber(snapshot.metrics.margin_brl)}`)
    appendText(byId('service-feasible'), entry ? String(entry.service_feasible ? 'Yes' : 'No') : 'Not stepped')
    appendText(byId('current-trace'), `Trace event: #${payload.trace[cursor].seq} · ${payload.trace[cursor].type} · snapshot ${payload.trace[cursor].snapshot_version}`)
    range.value = String(cursor)
    progress.value = cursor
    previous.disabled = cursor === 0
    next.disabled = cursor === intervalCount
    reset.disabled = cursor === 0 && timer === null
    playPause.disabled = false
    playPause.textContent = timer === null ? 'Play' : 'Pause'
    playPause.setAttribute('aria-label', timer === null ? 'Play recorded replay' : 'Pause recorded replay')
    for (const row of ledgerBody.children) {
      if (Number(row.dataset.cursor) === cursor && cursor > 0) row.setAttribute('aria-current', 'step')
      else row.removeAttribute('aria-current')
    }

    const packContainer = byId('packs')
    packContainer.replaceChildren()
    for (const pack of snapshot.packs) {
      const card = documentRef.createElement('article')
      card.className = 'pack'
      const heading = documentRef.createElement('h3')
      heading.textContent = `Pack ${pack.id} · family ${pack.family}`
      const detail = documentRef.createElement('p')
      detail.textContent = `${formatNumber(pack.energy_kwh)} kWh · ${pack.available ? 'available' : 'unavailable'}${pack.quarantined ? ' · quarantined' : ''}`
      card.append(heading, detail)
      packContainer.append(card)
    }
  }

  function stop() {
    if (timer !== null) window.clearInterval(timer)
    timer = null
    render()
  }

  function moveTo(value) {
    cursor = Math.max(0, Math.min(intervalCount, value))
    if (cursor === intervalCount && timer !== null) stop()
    else render()
  }

  previous.addEventListener('click', () => moveTo(cursor - 1))
  next.addEventListener('click', () => moveTo(cursor + 1))
  reset.addEventListener('click', () => {
    stop()
    moveTo(0)
  })
  playPause.addEventListener('click', () => {
    if (timer !== null) {
      stop()
      return
    }
    if (cursor === intervalCount) cursor = 0
    timer = window.setInterval(() => moveTo(cursor + 1), 450)
    render()
  })
  range.addEventListener('input', () => moveTo(Number(range.value)))
  for (const control of [previous, playPause, next, reset, range]) control.disabled = false
  render()
}

if (typeof document !== 'undefined') {
  const statusElement = document.querySelector('#load-status')
  loadRecordedReplay()
    .then((payload) => mountReplay(document, payload))
    .catch(() => {
      statusElement.textContent = 'Replay could not be loaded or verified. No unverified rows were displayed.'
      document.querySelector('#ledger-rows').replaceChildren()
      document.querySelector('#packs').replaceChildren()
    })
}
