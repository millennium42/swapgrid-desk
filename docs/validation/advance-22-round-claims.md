# Advance 22 — durable specialist round claims

**Date:** 2026-12-10

**Branch:** `codex/advance-22-round-claims`

**Base:** `e56e44a6c22d5780c48462e2ccd708f41cbc779a`

## Delivered slice

The evaluation round remains limited to the three read-only specialists: `market`, `service`, and `health_capacity`. Decision remains on its existing separate deterministic endpoint (`POST /v1/runs/{run_id}/decision`); it is not a persisted round role, and no Decision role schema or migration is added.

PostgreSQL schema version 5 adds durable per-role leases, worker IDs, attempt counters, and monotonic fencing tokens. The database atomically grants a claim, expired leases can be taken over, and a resumed round reuses completed checkpoints while retrying only incomplete roles. Persistence requires the current worker ID, fencing token, and unexpired lease. Old results after takeover or snapshot change cannot overwrite checkpoints or change run, trace, or ledger state.

SQLite implements the same claim behavior for local development only. PostgreSQL remains the durable product profile; README and this report keep SQLite explicitly scoped to local development.

## Requirement → evidence

| Requirement | Evidence | Result and boundary |
|---|---|---|
| §11.3 — durable claims, lease expiry, and monotonic fencing | PostgreSQL migration v4→v5; `test_evaluation_role_claims_are_atomic_and_fence_takeover_across_instances`; `test_schema_four_migration_adds_claim_fields_without_losing_checkpoints` | Passed against disposable PostgreSQL 17.11. Migration preserved an existing completed checkpoint and initializes new counters at zero. |
| R01 — resume only incomplete roles after restart/takeover | `test_postgres_round_reopen_retries_only_incomplete_roles`; `test_evaluation_round_resumes_after_reopen_and_retries_only_pending_roles` | Passed: completed `health_capacity` was reused; only `market` and `service` advanced to attempt/fence 2. |
| R02 — fence a late worker and discard snapshot-stale results | `test_evaluation_role_claims_are_atomic_and_fence_takeover_across_instances`; `test_evaluation_round_takeover_fences_late_sqlite_worker`; `test_late_postgres_round_result_after_snapshot_change_is_discarded` | Passed: the old result was rejected and run/trace/ledger state stayed unchanged. |
| Concurrent idempotency by run/snapshot/input hash/role | Unique `(run_id, snapshot_version, input_hash)` round key and `(round_id, role)` checkpoint key; SQLite two-app contention and PostgreSQL eight-store claim race tests | Passed: one claim wins each contested role; repeated completed-round reads reuse the checkpoint. |
| Three specialist roles and separate Decision path | `EvaluationRole`, schema role constraints, API response validation, UI role cards, and Edge evidence | Exactly `market`, `service`, and `health_capacity` are persisted. The separate deterministic Decision endpoint remains available. |
| SQLite boundary | README storage profile and API profile settings | SQLite is documented for local development; PostgreSQL is the persistent profile. |
| §11.2 — quotas, shared attempt budget, concurrency cap, deadline, and receipts | Deferred to a later advancement | **Pending:** per-session/global quotas, global attempt budget, concurrent-round limit, 12-second deadline, and durable cost/latency receipts are not implemented here. |
| Full Python suite with PostgreSQL | `rtk proxy python -m unittest discover -v`; `SWAPGRID_TEST_DATABASE_URL` pointed to loopback port 55434 | **114 tests passed**, including 11 PostgreSQL integration tests on PostgreSQL 17.11; SQLite tests also passed. |
| Web tests, lint, and build | `rtk npm test`; `rtk npm run lint`; build with `VITE_API_BASE_URL=http://127.0.0.1:8003` | **33/33 web tests passed**; lint and production build passed. |
| Real Edge run and responsive checks | [`browser-evidence.json`](advance-22-e2e/browser-evidence.json), [desktop screenshot](advance-22-e2e/desktop-1280x720.png), [mobile screenshot](advance-22-e2e/mobile-360x800.png) | Edge 158.0.4370.61 completed a three-role round on PostgreSQL schema 5, restored it after reload, and reused it without trace changes. The round added 0 trace entries and did not change the run or ledger. |
| Keyboard, focus, stale state, and invariants | Same Edge evidence | Tab/Enter activated the run and round; focus-visible was present and restored. A snapshot change cleared the saved round without changing ledger entries; a new run did not show the old result. No uncaught browser errors. |
| Viewports and overflow | Same Edge evidence | 1280×720: document/body 1280/1280, no horizontal overflow. 360×800: 360/360, no horizontal overflow. The paired S01/S02 comparison used 32 intervals per episode and declared no winner. |

## Execution record

The final E2E used the disposable API at `127.0.0.1:8003`, preview at `127.0.0.1:4173`, and PostgreSQL 17.11 at `127.0.0.1:55434`. The API environment set `APP_PROFILE=postgres`, `MODEL_ROUTE=deterministic`, and `GROQ_ADVISOR_ENABLED=false`; the round used local deterministic/synthetic results and made no live provider call.

One intermediate E2E attempt had no explicit `MODEL_ROUTE` and persisted `provider_disabled` retries for `market` and `service`; rerunning with the deterministic route completed all three roles. An earlier browser attempt also used a bundle built without `VITE_API_BASE_URL`, whose default points to port 8000. That attempt failed to find the evaluation panel; it may have sent requests to the pre-existing listener, and whether that listener received them is unverified. I did not inspect or alter that service after identifying the bundle default. The successful E2E evidence above comes only from the later bundle explicitly built for port 8003.

The task-owned API, preview, and disposable PostgreSQL services were stopped after validation. No live provider, provider secret, billing action, deployment, external contact, or local inference was used.