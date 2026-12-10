# Advancement 20 — provider routing implementation

Date: 2026-12-10  
Scope: opt-in server-side routing for market and service assessments; local fault injection and UI/API verification. This report is separate from other untracked validation notes in the checkout.

## Outcome

The application can try the explicitly configured providers in this order: Groq, Cloudflare Workers AI, Gemini, then the deterministic policy when `deterministic` is explicitly the final route entry. Each assessment makes at most one sequential attempt per configured provider, up to three provider attempts. A provider result must pass JSON, schema, snapshot-version, input-hash, risk-code, and evidence-ID validation before it is returned. Market and service assessments remain read-only.

Provider routing is off unless configured. The pre-existing Groq advisor opt-in remains required for Groq. Cloudflare and Gemini each require an operator-supplied project-eligibility confirmation flag in addition to their server-side credentials. These flags are assertions; no account access, free eligibility, quota, or billing status was checked for this project.

## Provider contracts checked against official documentation

Documentation was reviewed on 2026-12-10. No provider endpoint was called.

| Provider | Contract used | Documentation finding and implementation boundary |
|---|---|---|
| Groq | `POST https://api.groq.com/openai/v1/chat/completions`; model `openai/gpt-oss-20b`; bearer token, chat messages, bounded `max_completion_tokens`, strict JSON Schema response format. | Groq documents the endpoint and GPT-OSS 20B strict structured outputs. Local code still validates the response. [API reference](https://console.groq.com/docs/api-reference) · [Structured Outputs](https://console.groq.com/docs/structured-outputs) |
| Cloudflare Workers AI | `POST https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1/chat/completions`; model `@cf/openai/gpt-oss-20b`; bearer token, chat messages, bounded `max_tokens`. | Cloudflare documents the compatible route and model ID. Its JSON Mode supported-model list does not include GPT-OSS 20B, so this adapter does not send `response_format`; it puts the schema in the prompt and enforces it locally. This does not prove constrained decoding or model adherence. [Compatible endpoints](https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/) · [GPT-OSS 20B](https://developers.cloudflare.com/workers-ai/models/gpt-oss-20b/) · [JSON Mode support list](https://developers.cloudflare.com/workers-ai/features/json-mode/) |
| Gemini | `POST https://generativelanguage.googleapis.com/v1beta/interactions`; model `gemini-3.5-flash-lite`; `x-goog-api-key`, `input`, `system_instruction`, JSON `response_format`, bounded output tokens, non-streaming and `store: false`. Only a completed interaction with model-output text is accepted; incomplete or continuation-required output is rejected. | The Interactions API documents the endpoint, response format, status and model; the model card lists this model ID. The REST example documents `Api-Revision: 2026-05-20`. The documented JSON Schema subset does not list `pattern`, so this constraint is removed only from Gemini's request schema and remains enforced by application validation. [Interactions API](https://ai.google.dev/api/interactions-api) · [Structured outputs](https://ai.google.dev/gemini-api/docs/structured-output) · [Gemini 3.5 Flash-Lite](https://ai.google.dev/gemini-api/docs/models/gemini-3.5-flash-lite) |

## Failure handling and privacy

- 429 honors numeric or HTTP-date `Retry-After`, opens only that provider's in-memory circuit, and falls through without retrying the same provider. After cooldown, at most one half-open probe is allowed by a router instance.
- Timeouts are capped at 3.5 seconds per provider; transport errors and 5xx fail over. 401/403 disable only that provider for the lifetime of the router instance. Redirects are rejected. Each assessment is capped at three provider attempts, 384 requested output tokens and 64 KiB of response data.
- Malformed JSON, unsupported response shapes, schema failures, stale hashes/versions, unknown risk codes, and unallowlisted evidence are rejected. Provider response bodies and credentials are not returned to the UI or included in application error text.
- The browser bundle receives no provider credential. Provider requests are made only by the API and only after explicit route/eligibility configuration. The UI distinguishes `LIVE`, `PROVIDER_FALLBACK`, `DETERMINISTIC`, and `UNAVAILABLE`, and warns that provider use may incur charges.
- Test HTTP responses are local synthetic doubles. They do not establish provider availability, output quality, quota behavior, or account eligibility.

## Requirement coverage

| Requirement | Evidence | Result and boundary |
|---|---|---|
| R01 — Groq 429 and fallback for pending work | `test_market_router_falls_through_429_and_invalid_evidence_without_mutating_run`; `test_three_provider_failures_return_identified_deterministic_fallback`; provider circuit tests. | Partial. The doubles prove Groq 429 → Cloudflare invalid evidence → Gemini valid output, then circuit-aware skip/failover on a later service assessment. The application does not yet have a persisted multi-role round/orchestrator that can prove reuse of completed specialist work across a coordinated round. No live call was made. |
| R02 — response after timeout / stale response safety | `test_market_assessment_discards_late_result_after_snapshot_change_without_ledger_effects`; `test_service_assessment_rejects_a_snapshot_changed_during_provider_wait`; timeout double. | Partial. A delayed synthetic result for an older snapshot is rejected as `snapshot_changed`; after the concurrent event, the assessment adds no ledger effect and does not further alter run or trace. This is not a real HTTP request that continues executing after the client timeout, and does not prove cancellation semantics in a provider. |
| R03 — all providers unavailable | `test_three_provider_failures_return_identified_deterministic_fallback`; `test_market_and_service_deterministic_fallback_requires_explicit_route_tail`. | Locally covered for the current market/service API: deterministic results are explicitly labelled and run/trace remain unchanged. The explicit fallback tail is required. Global/session quotas and multi-worker circuit coordination are not implemented. |
| R10 — malformed schema or evidence | `test_market_assessment_rejects_invalid_schema_risk_evidence_version_and_hash`; `test_invalid_json_and_schema_fall_through_then_all_invalid_abstains_safely`; `test_market_router_falls_through_429_and_invalid_evidence_without_mutating_run`. | Locally covered. Invalid output is rejected or triggers bounded fall-through; secrets are not included in the returned assessment. Provider model quality is not measured. |

## Validation evidence

- Python: `rtk python -m unittest discover -v` — 104 tests passed, including SQLite-backed API tests and six PostgreSQL integration tests against local PostgreSQL 17.11 (schema 3). `py_compile` passed for the API, router and Python test files.
- Web: `rtk npm test` — 33/33 passed; `rtk npm run lint` passed; `rtk npm run build` passed.
- Browser: real Microsoft Edge 158.0.4370.61, headless, against the final Vite production preview and local PostgreSQL API. S01 and S02 were present and no winner was declared. Market and service assessments were deterministic; run snapshot and trace matched before/after. Keyboard navigation and Enter activation worked; focus-visible was true on the controls and restored after both assessment requests. No uncaught page errors.
- Layout: at 1280×720, document/body width was 1280 and horizontal overflow was false. At 360×800, document/body width was 360 and horizontal overflow was false. Screenshots and the machine-readable observation are in [`advance-20-e2e`](advance-20-e2e/).
- The browser/API check exercised the product flow and local persistence. It did not exercise any provider endpoint or live-model quality.

## Remaining scope and evidence limits

- This slice routes only market and service assessments. Health/capacity and the decision role remain deterministic; coordinated four-role orchestration, persisted rounds/briefs, pending-role-only reruns, and provider usage/cost/latency receipts are not included.
- The attempt limit is per assessment, not a demo-wide or per-session daily budget. The circuit is process-local and is not shared across workers or restarts. There is no global concurrent-round limit or 12-second round deadline.
- Project eligibility flags do not verify provider account access. Before enabling a provider, an operator must verify current project access, permissions, billing and quotas. No free-tier access is assumed.
- Cloudflare's current JSON Mode supported-model list omits the configured GPT-OSS 20B model; Cloudflare structured decoding therefore remains unverified and application-side validation is the enforcement boundary.
- No deploy or publication action occurred.
- The untracked temporary `advance16-browser-test-20261210/` fixture, including its SQLite database, was removed during the earlier advancement-16 fixture cleanup and was not recovered or recreated. Versioned advancement-16 validation files remain in the repository; this report does not claim that the temporary database evidence was preserved.

