# Advance 18: command continuity and recovery

Date: 2026-12-10  
Scope: deterministic `step` and `events` commands from §§7, 11.3, and R04/R05/R06 of §11.4 in the local Zyrelyx specification.

## Implementation

- `POST /v1/runs/{run_id}/step` and `/events` persist the canonical request body, SHA-256 request hash, expected version, run, idempotency key, command UUID, status, attempt count, lease deadline, and monotonic fencing token before work starts. A new or nonterminal command returns `202`; repeating a terminal command returns its persisted command state. Reusing a key with different operation or content returns `409 idempotency_conflict`.
- `GET /v1/runs/{run_id}/commands/{command_id}` returns persisted status, attempt/lease/fencing facts, last retry error, and terminal receipt. The existing run-session middleware protects this route; another session receives `404`.
- A local FastAPI background task claims `pending`/`retry` work or an expired lease. Restarting the local API reclassifies leases owned by the previous process as `retry`; polling or repeating the same POST wakes recovery. Each claim increments the attempt and fencing token.
- The run snapshot, trace/ledger change, candidate/decision invalidation or consumption, and `applied` status with stable receipt are written in one SQLite transaction. An expired or superseded fence cannot finalize. An expected-version mismatch is saved as `rejected`; a validated HOLD is saved as `applied` with one zero-energy ledger row.
- The command worker itself does not call an LLM or run the MPC solver. MPC planning remains on the separate plan endpoint; only deterministic first-action and snapshot validation occur before command commit. No SQL transaction spans a command-time provider or solver call.
- The client persists the request body and idempotency key in `sessionStorage` before POST, keeps them while the status is uncertain, retries with the same identity, and polls with delays of 250 ms, 500 ms, 1 s, 2 s, 4 s, then at most 5 s. After eight polls it shows a retry/recovery action instead of advancing again. Recovered command receipts reload the run snapshot before another step is enabled.

## Regressions

- R04: created a persisted command, claimed it with fencing token 1, then closed the app before commit. A new app instance moved the old lease to `retry`; a status poll reclaimed it with token 2 and applied exactly one ledger entry and one `step.committed` trace event.
- R05: committed the run and receipt, discarded the worker result, restarted the app, then repeated the same POST. The API returned the same command UUID and receipt; cursor, ledger count, and margin remained unchanged.
- R06: concurrent duplicate clicks on one run/key returned one command identity and one cursor advance. A separate anonymous session could not read that run/command and could use the same key on its own run without sharing the command identity.
- Fencing/snapshot regression: an older token was rejected after lease takeover. A command processed against an obsolete expected version became `rejected` with `version_conflict`; it added no second ledger entry.
- HOLD regression: with no available packs, the command status was `applied`, its ledger row recorded mode HOLD with zero import/export, and cursor advanced once.
- Contract checks cover `202` plus `command_id`, request hash and expected version, repeated same-key receipt, conflicting payload `409`, command-session isolation, and persisted attempt/fencing values.

## Verification

- Python: `python -m unittest discover -v` — 78 tests passed.
- Web contracts: `npm test` — 23 tests passed.
- Web lint: `npm run lint` — passed with no warnings.
- Web build: `npm run build` — TypeScript and Vite build passed.
- Browser fallback: CUA listed no controllable browser and could not open the installed Edge (`Browser is not available: edge`). The real installed Edge was therefore driven by the committed Playwright Core E2E script in headless mode, version 158.0.4370.61. Measured `innerWidth × innerHeight` was exactly 1280×720 and 360×800. At both sizes `documentElement.scrollWidth` and `body.scrollWidth` equaled the viewport width; horizontal overflow was false.
- Keyboard/focus: Tab reached the initial run action with `:focus-visible` true and a solid outline; the step button also had visible keyboard focus and was activated with Enter. During recovery, the Retry button received visible keyboard focus, Enter retried the command, and focus returned to the step action after recovery.
- Interrupted/retry E2E: the first step POST reached the API and returned 202; the harness waited until its persisted command was `applied`, then dropped that HTTP response. The UI retained the same idempotency key and showed “Retry or recover”. The retry POST returned 200 with the same command UUID and byte-equivalent JSON receipt. The browser then showed cursor 1; the API snapshot had one ledger row and the saved margin. No uncaught page errors were observed.

## Additional manual IAB observations supplied by the user

- At `innerWidth=1280`, desktop `documentElement`/body client and scroll widths were 1265; at `innerWidth=360`, mobile widths were 345. The user observed no horizontal overflow at either viewport.
- Tab focused the initial action with `:focus-visible=true` and a 3px solid `rgb(242,196,119)` outline. In mobile, pressing Enter on “Advance one step” and immediately reloading restored cursor 1/96, version 1, one ledger row, export 0.75 kWh, margin R$0.10, and a `STEP COMMITTED` event. This manual check adds reload persistence evidence; sessionStorage was not inspected in that observation.

Evidence: [E2E script](../../apps/web/e2e/advance18-command-recovery.mjs), [measured browser output](advance-18/browser-evidence.json), [desktop 1280×720](advance-18/desktop-1280x720.png), and [mobile 360×800](advance-18/mobile-360x800.png).

## Limits

This validates only the local SQLite profile. SQLite WAL plus `BEGIN IMMEDIATE` and one local API worker do not prove PostgreSQL locking, production multi-worker concurrency, cross-host lease fencing, or release recovery. Startup lease takeover assumes one local API process; running multiple local workers against the same SQLite file is unsupported. Provider failover, live provider calls, deploy behavior, and the remaining specification requirements were not exercised. No provider, model, secret, or deploy was used in this advance.
