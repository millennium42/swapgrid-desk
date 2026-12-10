# Advance 21 — persisted specialist rounds

**Date:** 2026-12-10  
**Branch:** `codex/advance-21-rounds`  
**Base:** `7557c2702b01e729b28a3bd2501684ecddf199ec`

## Delivered slice

The API now persists one versioned evaluation round per run, snapshot version, and input hash. A round has exactly three specialist roles: `market`, `service`, and `health_capacity`. Each saved brief contains a typed assessment and server-allowlisted evidence. A completed checkpoint is reused for the same role and hash; a resumed round evaluates only incomplete roles while the run snapshot and hash still match. A result arriving after a snapshot change is marked stale and is not applied to the run, trace, or ledger.

The Decisor remains outside this round. Its existing preview path continues to accept only deterministic, validated optimizer candidates. No model receives a commit tool or hidden reasoning prompt.

SQLite and PostgreSQL schema version 4 persist `evaluation_rounds` and `evaluation_briefs`. The round view and API response schema both require three roles (`min_length=3`, `max_length=3`); SQLite and PostgreSQL role checks enforce the same boundary.

## Requirement → evidence

| Requirement | Evidence | Result and boundary |
|---|---|---|
| §6 — three read-only specialists, typed outputs, immutable snapshot and evidence references | `EvaluationRole`, `EvaluationBrief`, `EvaluationRoundResponse`; `test_evaluation_round_persists_allowlisted_briefs_and_is_idempotent`; Edge evidence below | Covered for the three specialists. Assessments are run sequentially in this slice, while §6 describes parallel reads. The Decisor is intentionally not part of the persisted round. No chain of thought or model commit tool is exposed. |
| R01 — continue with pending roles after provider failure | `test_evaluation_round_resumes_after_reopen_and_retries_only_pending_roles`; provider-router HTTP-double tests, including `test_market_router_falls_through_429_and_invalid_evidence_without_mutating_run` | Pending-only resume and checkpoint reuse are covered locally. The round test uses deterministic settings and provider doubles; it does not prove a live multi-provider round or shared usage budget. |
| R02 — reject late results after snapshot change | `test_evaluation_round_rejects_late_brief_after_snapshot_change_without_extra_effects` | Covered with a delayed local result: the brief is stale, and the run, trace, and ledger remain as they were after the concurrent event. This does not establish provider-side cancellation after a real network timeout. |
| R03 — identify deterministic fallback when providers are unavailable | `test_three_provider_failures_return_identified_deterministic_fallback`; Edge round shows `DETERMINISTIC` for market/service and `LOCAL_SYNTHETIC_RULES` for health/capacity | Local deterministic behavior is identified and the run remains read-only. No provider was called live; quotas and a global round deadline remain pending. |
| R10 — reject malformed schema or evidence | `test_market_assessment_rejects_invalid_schema_risk_evidence_version_and_hash`; `test_evaluation_round_persists_allowlisted_briefs_and_is_idempotent` | Covered locally for schema, hash, version, and allowlisted evidence. Provider output quality is not measured. |
| §11.2 — route limits, quotas, and deadline | Provider calls were disabled or routed deterministically in this advancement; no credentials were used | **Pending:** global/per-session daily quotas, concurrent-round limits, a shared attempt budget, and the 12-second round deadline are not implemented. Provider-attempt, latency, and cost receipts are not persisted for the round. |
| §11.3 — durable checkpoints and stale-result recovery | `test_evaluation_round_persists_allowlisted_briefs_and_is_idempotent`; `test_evaluation_round_resumes_after_reopen_and_retries_only_pending_roles`; `test_persisted_evaluation_round_uses_postgres_checkpoints`; migration/readiness checks | SQLite and PostgreSQL persist checkpoints keyed to run/snapshot/hash. An app-instance reopen resumes only pending roles. The in-process lock is not a cross-worker lease or fencing token, so concurrent workers need a later database-level claim. |
| SQLite and PostgreSQL continuity | `rtk proxy python -m unittest discover -v`; 7 PostgreSQL integration tests against disposable PostgreSQL 17.11, schema version 4 | 108 tests passed, including all 7 PostgreSQL tests. The container used loopback port 55433 and was stopped after validation. |
| Browser flow, accessibility, and responsive layout | [Edge evidence](advance-21-e2e/browser-evidence.json), [desktop screenshot](advance-21-e2e/desktop-1280x720.png), [mobile screenshot](advance-21-e2e/mobile-360x800.png) | Edge 158.0.4370.61 completed the run and round, restored the saved round after reload, and compared synthetic S01/S02 (32 intervals each). Tab/Enter worked with visible focus. No horizontal overflow: desktop document/body widths 1280/1280 at 1280×720; mobile 360/360 at 360×800. No uncaught page errors. The round left the run ledger and trace unchanged. |

## Web validation

- `rtk npm test -- --run` — 33/33 passed.
- `rtk npm run lint` — passed.
- `rtk npm run build` with `VITE_API_BASE_URL` set to `http://127.0.0.1:8003` — passed for the E2E preview.
- `rtk npm run test:e2e:advance21` — passed in Microsoft Edge using the local PostgreSQL API. The preview used allowed loopback origin `http://127.0.0.1:4173`; the API used temporary port 8003. This resolved the earlier CORS failure on preview port 41721.

No live Groq, Cloudflare, or Gemini request, secret, billing action, deploy, or external contact was used. Existing listeners on 8000, 5173, and 55432 were left untouched.
