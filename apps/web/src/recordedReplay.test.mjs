import assert from 'node:assert/strict'
import { createHash, webcrypto } from 'node:crypto'
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import test from 'node:test'

import { loadRecordedReplay, verifyReplayEnvelope } from '../public/replay/replay.js'

const here = path.dirname(fileURLToPath(import.meta.url))
const artifactPath = path.resolve(here, '..', 'public', 'replay', 'recorded.v1.json')
const checkedInEnvelope = JSON.parse(readFileSync(artifactPath, 'utf8'))
const digest = (value) => createHash('sha256').update(value, 'utf8').digest('hex')

function envelopeFor(payload) {
  const payloadJson = JSON.stringify(payload)
  return {
    artifact_id: 'swapgrid.recorded-replay.v1',
    envelope_version: 1,
    payload_sha256: digest(payloadJson),
    payload_json: payloadJson,
  }
}

test('checked-in recorded simulation has clear synthetic provenance and complete ordered records', async () => {
  const payload = await verifyReplayEnvelope(checkedInEnvelope, webcrypto)
  assert.equal(payload.label, 'RECORDED REPLAY')
  assert.equal(payload.kind, 'recorded_simulation')
  assert.equal(payload.labels.simulation, 'Recorded simulation with synthetic inputs')
  assert.equal(payload.labels.provider_calls, false)
  assert.equal(payload.labels.model_calls, false)
  assert.equal(payload.labels.real_tariff_inputs, false)
  assert.equal(payload.labels.device_control, false)
  assert.equal(payload.provenance.source_api_origin_class, 'loopback')
  assert.equal(payload.provenance.synthetic_inputs, true)
  assert.equal(payload.snapshots.length, 97)
  assert.equal(payload.ledger.length, 96)
  assert.equal(payload.receipts.length, 96)
  assert.equal(payload.trace.length, 97)
})

test('payload tampering is rejected before any replay data is accepted', async () => {
  const altered = {
    ...checkedInEnvelope,
    payload_json: checkedInEnvelope.payload_json.replace('RECORDED REPLAY', 'LIVE REPLAY'),
  }
  await assert.rejects(
    verifyReplayEnvelope(altered, webcrypto),
    /integrity check failed/i,
  )
})

test('out-of-order snapshots are rejected even with a recomputed envelope hash', async () => {
  const payload = JSON.parse(checkedInEnvelope.payload_json)
  ;[payload.snapshots[1], payload.snapshots[2]] = [payload.snapshots[2], payload.snapshots[1]]
  await assert.rejects(verifyReplayEnvelope(envelopeFor(payload), webcrypto), /snapshot order/i)
})

test('empty replay data is rejected even with a valid envelope hash', async () => {
  const payload = JSON.parse(checkedInEnvelope.payload_json)
  payload.snapshots = []
  await assert.rejects(verifyReplayEnvelope(envelopeFor(payload), webcrypto), /no complete snapshot/i)
})

test('static loader reports missing artifact errors without falling back to an API', async () => {
  await assert.rejects(
    loadRecordedReplay(async () => ({ ok: false, status: 404 }), webcrypto),
    /HTTP 404/i,
  )
})

test('static loader reads the versioned artifact path and verifies its provenance', async () => {
  let requestedUrl = null
  const payload = await loadRecordedReplay(async (url) => {
    requestedUrl = url
    return { ok: true, json: async () => checkedInEnvelope }
  }, webcrypto)
  assert.equal(requestedUrl, './recorded.v1.json')
  assert.equal(payload.provenance.source_capture_file, 'recorded-source.v1.json')
})
