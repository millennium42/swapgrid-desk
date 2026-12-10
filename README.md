# SwapGrid Desk

SwapGrid Desk is a synthetic battery swap station (BSS) dispatch simulator. All prices, pack values, limits, and events in the current implementation are illustrative.

## What exists

- The original product specification is preserved at [`docs/spec/SwapGrid-Desk-Spec-Zyrelyx.md`](docs/spec/SwapGrid-Desk-Spec-Zyrelyx.md).
- A standard-library Python simulation covers each 15-minute dispatch in Appendix A, AC import and pack charging, AC export with DC pack depletion, and on-time synthetic swap fulfillment. A delivered pack leaves stock; its distinct returned pack carries explicit synthetic energy and stays quarantined pending inspection. Swap records are separate from energy margin.
- A thin FastAPI service exposes isolated 24-hour replays with 96 intervals, enumerated events, trace, and report. SQLite is the fast development profile; PostgreSQL is the durable profile for persisted runs, commands, leases, and receipts.
- `apps/web` is a React + TypeScript Control Room for that local API. It is labelled `SIMULATION` and `DETERMINISTIC` and does not expose live control or unsupported solver features.
- `mpc.py` is a deterministic planner using SciPy's MILP interface and HiGHS. The local API and Control Room support versioned MPC previews; the baseline path remains available.
- The read-only Decisor ranks members of one persisted, versioned MPC candidate set and issues a preview-only, one-use grant. The API revalidates and consumes that grant during the atomic one-step commit; the Decisor does not call an LLM or dispatch by itself.
- A one-click paired benchmark compares deterministic policies A/B/C on synthetic S01 and S02 episodes using isolated simulation state and the existing profile/validator.
- The checks use Python 3.10+ and `unittest`; the API runtime uses FastAPI, Pydantic, and Uvicorn, and its contract tests use HTTPX. The MPC module requires SciPy.
- Initial implementation baseline: 2026-12-09, using the fixture from specification version 2.0 dated 2026-12-08.

Install and run the local API from the repository root in PowerShell:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python api.py
```

The service listens only on `127.0.0.1:8000`. Check it in another terminal:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/healthz
Invoke-RestMethod http://127.0.0.1:8000/readyz
Invoke-RestMethod http://127.0.0.1:8000/v1/scenarios
```

The default `APP_PROFILE=sqlite` database remains at `%USERPROFILE%\.swapgrid-desk\runs.sqlite3` (or `~/.swapgrid-desk/runs.sqlite3` on Unix). SQLite data stays in that file and is never copied into PostgreSQL automatically. Set both `APP_PROFILE=postgres` and `DATABASE_URL` to select PostgreSQL; a URL with the SQLite profile is rejected. The `/readyz` response reports the selected profile, database version, and applied schema version, and it does not call providers. Versioned migrations upgrade compatible existing rows without replacing run state or command receipts; a newer or incomplete schema keeps readiness closed.

For local PostgreSQL, the checked-in Compose service uses the locally verified Postgres 17 Alpine image digest, a persistent named volume, a loopback-only port, and a database healthcheck. `.env.example` contains only local development values. From the repository root in PowerShell:

```powershell
Copy-Item .env.example .env
docker compose up -d --wait postgres
$env:APP_PROFILE = "postgres"
$env:DATABASE_URL = "postgresql://swapgrid:local-dev-password@127.0.0.1:55432/swapgrid"
python api.py
```

The Compose volume survives `docker compose down`; removing it requires the explicit `docker compose down -v` command. PostgreSQL command claims use an atomic lease/fencing update. A commit locks the command and run rows, checks the current fence and expected snapshot, and stores the snapshot, trace, ledger effect, and stable receipt in one transaction. Evaluation rounds claim every persisted role in PostgreSQL with a durable lease and monotonic fencing token; advance 23 adds the deterministic Decisor to the three specialist roles first covered by advance 22. A worker saves its brief only while its token and lease remain current, and takeover retries only unfinished roles. Different runs and sessions remain independent. SQLite keeps its local `BEGIN IMMEDIATE` path for development; it is not the cross-instance or production concurrency profile and is never used as a fallback when PostgreSQL is selected.

Step and event POSTs persist their request and idempotency key before processing. A new command returns `202` with a stable `command_id`; a repeated terminal command returns its saved command state. Poll `GET /v1/runs/{run_id}/commands/{command_id}` for `pending`, `running`, `retry`, `applied`, or `rejected` and its saved receipt. Repeating a POST with the same key and payload returns the same command; changing its payload with that key returns `409 idempotency_conflict`. A retry after a lost response can reuse the stored key and request body.

To run the contract and recovery checks:

```powershell
python -m pip install -r requirements-dev.txt
python -m unittest discover -v
```

## Local Control Room

Start the API in one PowerShell terminal with `python api.py`, then install and start the web app in another:

```powershell
cd apps\web
npm ci
npm run dev
```

Open `http://127.0.0.1:5173`. Vite serves the React app and proxies relative `/v1`, `/healthz`, and `/readyz` requests to the loopback API on port 8000 by default, so the browser uses one origin. The app reads Appendix A and its versioned synthetic tariff profile, creates a local run, and offers manual steps or serial Play/Pause replay under the baseline or MPC policy. Each MPC interval plans against the current snapshot and cursor, obtains a one-use Decisor grant, commits only the quoted first action, reloads the snapshot, and replans before the next interval. Reset creates another persisted run; it does not delete earlier runs. The Control Room shows cursor 0–96, scenario time in UTC and the browser's local time zone, current buy/sell tariffs, API KPIs, a 24-hour SVG tariff chart, and one ledger row per committed step. Tariffs and results are synthetic. MPC's 32-interval (8-hour) horizon is a projection; only its first 15-minute action enters the ledger. The Run trace panel downloads JSON or CSV reports. Runs remain in the selected SQLite or PostgreSQL profile and are isolated by an anonymous 24-hour HttpOnly session cookie. The API stores only a SHA-256 hash of that credential; a missing or expired cookie starts a new session that cannot access earlier runs.

CSV reports use the `swapgrid-report.csv.v1` schema and include run/scenario versions, strategy, status, trace ID, aggregate metrics with units, one row per ledger step, and one row per trace event. The JSON report remains the default for `GET /v1/runs/{run_id}/report`; request CSV with `?format=csv`.

Implementation and verification evidence: [advance 17 CSV report export](docs/validation/advance-17-csv-report-export.md).

Vite binds to loopback only. The API's direct-development CORS allowlist is a set of exact `localhost` and `127.0.0.1` origins on ports `5173` and `4173`; it rejects wildcard configuration and public origins. Production requests use relative paths and need no CORS exception because React and FastAPI share one origin.

### On-demand Mercado assessment

After a run is open, **Request market assessment** sends `POST /v1/runs/{run_id}/market-assessment`. The API builds a compact input from the current snapshot version, a SHA-256 hash, the current synthetic buy/sell tariffs, their gross spread, the replay cursor, and server-created evidence IDs. It does not send pack IDs, the ledger, a free-text user prompt, future prices, or dispatch actions to the model. The summary cannot contain numeric prices or power values; `risk_codes` and `evidence_ids` are validated, and evidence IDs must come from the backend allowlist.

The versioned Pydantic contract is `market-assessment.v2`: `OK`, `DEGRADED`, or `ABSTAIN`, a short summary, risk codes, snapshot version, input hash, and evidence IDs. The response reports provider availability separately. `LIVE` is returned only when the provider output passes JSON/Pydantic validation and its contract version, snapshot version, hash, and evidence references match the request. Without an enabled, configured, and validated provider, the endpoint uses the deterministic policy and reports `DETERMINISTIC`; no local-model fallback is used. Snapshot drift is rejected. The assessment is read-only, on-demand, and not stored with the run.

Groq calls are disabled by default. The `httpx` transport is reached only when both `GROQ_ADVISOR_ENABLED=true` and `GROQ_API_KEY` are present; without opt-in or a key, the API uses its deterministic policy and reports `DETERMINISTIC` without making a provider request. After server opt-in, clicking the action sends only current synthetic tariff facts plus snapshot/hash and allowlisted-evidence metadata. That request can consume quota or incur charges depending on the account tier; the project account tier was not checked, so treat the call as potentially billable. Groq's current [model page](https://console.groq.com/docs/model/openai/gpt-oss-20b) lists token pricing, and its [Billing FAQ](https://console.groq.com/docs/billing-faqs) describes pay-as-you-go billing for the Developer tier. The adapter uses Groq Chat Completions with strict JSON Schema and `openai/gpt-oss-20b` (model and structured output support were verified against Groq's official [Structured Outputs](https://console.groq.com/docs/structured-outputs) and [API reference](https://console.groq.com/docs/api-reference) pages on 2026-12-09). It has a 384-token completion limit, no tools, a 32 KiB request-body cap, a 65 KiB response-body cap, and a 12-second wall deadline per round. Provider attempts, failover, and continuations use the shared persisted budgets documented below. The API reads the key from its process environment; the browser never receives it. No live provider call was made for this implementation.

To reproduce the backend and component checks, run `python -m unittest discover -v` at the repository root and `npm test`, `npm run lint`, and `npm run build` from `apps/web`. The provider is injected in API tests; the component checks use Node's built-in test runner and React's server renderer, with no new test framework.

Implementation, test output, and local browser observations are recorded in [`docs/validation/advance-12-market-advisor.md`](docs/validation/advance-12-market-advisor.md).

### On-demand Serviço de Trocas assessment

After a run is open, **Request service assessment** sends `POST /v1/runs/{run_id}/service-assessment`. The API builds a minimal snapshot from the active queue and `Simulation`: cursor and queue count, anonymous queue slots with family, intervals until deadline, assigned-pack eligibility, compatible and energy-eligible dispatchable counts, and dispatchable stock count by family. It omits customer, reservation, and pack IDs, raw due-time strings, the ledger and swap ledger, free text, tariff/price facts, power values, and dispatch actions.

The versioned Pydantic contract is `service-assessment.v2`: `snapshot_version`, an input SHA-256 hash, `OK` / `DEGRADED` / `ABSTAIN`, closed risk codes (`DEADLINE_PASSED`, `DEADLINE_AT_RISK`, `FAMILY_COMPATIBILITY_GAP`, `DISPATCHABLE_STOCK_SHORTFALL`), and evidence IDs. The backend derives which risks are supported by the current facts; a non-abstaining provider response must return that exact risk set and cite server-created evidence from the request allowlist. `DEADLINE_AT_RISK` means a deadline is due now or within one 15-minute interval. The response contains no model-written summary or action field. The endpoint does not change the run, orders, reservations, packs, ledger, or trace and does not persist the assessment. It rereads and checks snapshot version and hash before returning a validated provider result; drift returns `UNAVAILABLE` / `ABSTAIN`.

The specialist reuses the provider router and cost protection: Groq requires `GROQ_ADVISOR_ENABLED=true` and `GROQ_API_KEY`. With opt-in missing or false, it returns `DETERMINISTIC` before reading the key or making an HTTP request. Provider failures and invalid JSON/contract/risk/evidence use the deterministic fallback; snapshot drift is rejected. Provider availability is displayed separately from assessment status, and the UI only displays `LIVE` for a current response with the expected contract, provider, model, and hash shape. Calls remain disabled by default; after opt-in they may use quota or incur charges depending on the provider account tier. No live provider call was made.

The API contract and component checks are included in `python -m unittest discover -v` at the repository root and `npm test`, `npm run lint`, and `npm run build` from `apps/web`. The measured local browser findings for 1280×720 and 360×800 are recorded in [`docs/validation/advance-13-service-assessment.md`](docs/validation/advance-13-service-assessment.md).

### On-demand Health & Capacity assessment

After a run is open, **Assess health & capacity** sends `POST /v1/runs/{run_id}/health-capacity-assessment`. This specialist is a deterministic local rules check over the current synthetic simulation snapshot. It does not call a remote or local model and does not read Groq configuration or credentials. The response source is `LOCAL_SYNTHETIC_RULES`, separate from the opt-in Groq specialists.

The `health-capacity-assessment.v1` contract binds the result to `snapshot_version` and a SHA-256 hash over the version, cursor, synthetic pack facts, allowlisted evidence, and the wear-proxy method. It returns `OK`, `DEGRADED`, or `ABSTAIN`; closed risk codes (`PACK_UNAVAILABLE`, `PACK_QUARANTINED`, `NO_EXPORT_HEADROOM`); pack observations; conservative recommendation codes; and evidence IDs created from the request facts. The API validates the contract, hash, risks, evidence references, and recommendation citations, then rereads the snapshot and hash before returning. Invalid facts, a malformed result, or snapshot drift abstain with no risk, evidence, observation, or recommendation. The endpoint does not mutate the run, pack flags, limits, quarantine, ledger, or trace.

The reported throughput proxy is the cumulative pack-side energy added by charging plus energy removed by export, read from the synthetic ledger. It is an exposure indicator only, not SoH, remaining life, sensor telemetry, or a battery-health diagnosis. The simulation currently models no sensor telemetry; maximum stored energy is shown as not modeled when the fixture has no such value. Pack-level export headroom uses the synthetic availability flag, configured residual floor, and pack export limit; it is a physical upper bound before service matching, not dispatchable site capacity or a dispatch decision. Recommendations can preserve a simulated unavailable/quarantined state or advise zero export headroom for a depleted pack, but they never change a limit or release quarantine. The UI clears results when the run or snapshot changes and labels every result as local synthetic rules.

Contract tests are part of `python -m unittest discover -v`; UI contract tests run with `npm test` from `apps/web`. Build, lint, E2E, and browser observations are recorded in [`docs/validation/advance-14-health-capacity.md`](docs/validation/advance-14-health-capacity.md).

### Persisted four-role evaluation round — advance 23

**Product decision for advance 23:** §11.3 and the published [advance 22 claims report](docs/validation/advance-22-round-claims.md) retain the three specialist roles. This step adds the existing deterministic Decisor as the fourth persisted role, so one round now records all four checkpoints under the same run, snapshot version, and round input hash. This is a deliberate product choice for the round contract and does not change the historical claims commit.

`POST /v1/runs/{run_id}/evaluation-round` stores market, service, health/capacity, and Decisor checkpoints under the same round identity. The Decisor uses the existing deterministic policy to rank only the current persisted candidate set after planner validation. If none exists, the first attempt creates one set and records one `plan.set_created` event; retries and reopened rounds reuse that set and its idempotent preview quote. The round response stores a sanitized `evaluation-decision.v1` brief and omits `decision_id`, prompt content, and reasoning traces. The Decisor has no commit operation: evaluation never dispatches or alters the run ledger, margin, cursor, or run snapshot. SQLite and PostgreSQL schema version 6 accepts the fourth role and moves previously complete three-role rounds to retry so only the new checkpoint must run. Durable role claims and fencing from advance 22 remain in place.

Validation evidence for role persistence, retry/reopen idempotency, stale snapshots, the SQLite/PostgreSQL migration, and the final Edge checks is recorded in [`docs/validation/advance-23-decision-rounds.md`](docs/validation/advance-23-decision-rounds.md). Run the real-browser journey with `npm run test:e2e:advance23` after starting the deterministic API and web preview on verified-free temporary ports.

## Deterministic MPC module

`plan_mpc(MPCInput(...))` accepts a versioned snapshot and returns a plan containing only the first 15-minute action. Internally it solves 32 intervals (8 hours) with `scipy.optimize.milp`; the observed result identifies a HiGHS status. The local solver versions verified for this change are SciPy 1.18.1 and HiGHS 1.12.0.

The initial supported scope is 1–24 `Pack` records, at most one family-checked, fixed-pack firm reservation per pack, separate site import/export limits, per-pack charge/discharge power, energy bounds and efficiencies, and exactly 32 finite, non-negative known buy and sell tariff values in R$/kWh. A reservation deadline is an input interval from 1 through 32. The reserved pack cannot export during the horizon. If the fixed assignment cannot meet its deadline under the input limits, the returned reservation status reports its energy and shortfall as infeasible. Prices are only read from the input's `known_*_prices` vectors; those values must represent prices known at that snapshot. The planner does not load realized future prices, infer prices, choose reserve assignments, or create scenarios. Appendix A keeps its original pack energies and export limits; pack C now has explicitly synthetic 4 kW charging and a 4 kWh capacity for the buy/hold replay cases.

For each pack, `E[t+1] = E[t] + 0.25 × (eta_charge × charge_kw − discharge_kw / eta_discharge)`. Binary constraints prohibit pack charge/discharge overlap and site import/export overlap; their bounds come from the pack and site limits. Terminal energy must be at least the starting energy per pack, so an economic comparison with HOLD does not count selling down the starting inventory as profit. The minimized cost is `purchase − sale + export fees + synthetic wear`, where wear is `R$0.06 × (DC energy charged + DC energy discharged)` by default. Conversion losses appear in the energy equation and are not deducted a second time. HOLD has zero purchase, sales, fees and wear; the round-trip test compares it with buying 1.00 kWh at R$0.35, storing 0.90 kWh DC, then selling 0.81 kWh at R$1.20: `0.972 − 0.350 − 0.108 = R$0.514` versus HOLD at R$0.00. These are synthetic arithmetic, not a measured result or benchmark.

The returned plan stores the snapshot version and SHA-256 input hash. `validate_plan` rejects version/hash drift and independently rechecks the proposed first action, physical limits, exclusive modes and first-step accounting. The full solver trajectory is also checked independently before its aggregate horizon economics are returned. This is a deterministic single-input MPC, not stochastic optimization; the Control Room displays the first-action economics separately from the horizon projection, and each API commit executes one step.

The local API exposes `POST /v1/runs/{id}/plan` with an empty JSON object. It uses the server-owned, versioned `appendix-a-variant-synthetic-v2` profile. The profile contains 96 replay prices plus 31 forecast-only tail prices so every cursor through interval 95 has a complete 32-interval known window. Prices cannot be supplied by the caller. Its fixed replay clock starts at `2026-01-01T17:00:00Z`; ledger entries preserve the interval cursor, virtual timestamp, profile version, and the buy/sell prices used. Each plan request emits one persisted candidate set with up to two distinct, independently validated first actions. Step and event requests are persisted before a worker claims them with a lease and increasing fencing token. Run state, trace, and the stable command receipt commit in one transaction on the selected profile; PostgreSQL uses row locks and SQLite uses `BEGIN IMMEDIATE`. An accepted event invalidates candidates, candidate sets, and unused decision IDs, then increments the snapshot version without moving the replay clock. A validated HOLD is recorded as an applied ledger step with zero energy, distinct from a retryable interruption. Version conflicts, invalid inputs, stale candidates, and stale snapshots cannot append a ledger entry. Recovery is triggered by retrying the same POST or polling the command endpoint after the API restarts. The deterministic command worker does not call a model or run the MPC solver; MPC planning remains a separate endpoint. New runs report `open`, `running`, or `completed`; older one-step rows remain readable as `committed`.

The local E2E harness uses an installed Edge or Chrome executable and `playwright-core`; start the API and Vite first. `npm run test:e2e:advance19` requires `APP_PROFILE=postgres` and records PostgreSQL readiness, run/step/event/recovery, session isolation, keyboard focus, and desktop/mobile overflow evidence under `docs/validation/advance-19/`. Set `SWAPGRID_BROWSER_PATH` to select another installed browser. To run the PostgreSQL integration checks against a disposable local database, set `SWAPGRID_TEST_DATABASE_URL` to its URL and run `python -m unittest test_postgres_integration -v` from the repository root. Run `python scripts/verify_postgres_continuity.py` to exercise R09/R11: it only accepts the Compose database on loopback port 55432, temporarily stops and restarts this project's Postgres container, verifies readiness closes while offline, and compares the run, trace, report, and receipt after restart. The full SQLite-compatible suite remains `python -m unittest discover -v`.

The initial tariff window demonstrates S01: buying at R$0.35/kWh can be optimal before later R$1.20/kWh sales, after conversion losses and synthetic wear. Intervals 48–79 demonstrate S02: buy at R$0.35 and sell at R$0.50 does not justify a round trip, so the plan holds. These values are synthetic and known to this replay only; they are not live tariffs or forecasts. The API rejects dispatches after interval 96. It does not execute the remaining 32-step optimization trajectory in a batch.

## Read-only deterministic Decisor

After **Plan MPC preview**, the Control Room posts `candidate_set_id`, the complete `candidate_ids` list, per-candidate `candidate_hashes`, `snapshot_version`, planner `input_hash`, and `candidate_set_hash` to `POST /v1/runs/{id}/decision`. `mpc-candidate-set.v2` binds those fields to one server-persisted emission group. The API rejects IDs mixed from another group, recomputes every plan and set hash, reconstructs each stored plan, reruns `validate_plan`, and checks service feasibility and the first-step preview before ranking. It rechecks the current snapshot and every member hash before returning.

`decision-agent.v2` is labelled `LOCAL_DETERMINISTIC_POLICY`. Its lexicographic order is physical validation, service assignment and deadline feasibility (reservations ordered by due step), validated first-step net margin, lower first-step DC throughput, then fewer pack/site mode changes. `BUY`, `HOLD`, or `SELL` is derived from the selected candidate's validated first action. The response uses the section 6 statuses: `OK` for a quote with nonnegative adjusted first-step margin, `DEGRADED` for a service-feasible quote with negative adjusted margin, and `ABSTAIN` when no candidate can be validated or all candidates fail the service feasibility gate. A non-abstaining response is `QUOTE` with `preview_only: true` and a server-issued `decision_id`. The quote grant is stored separately; issuing it does not change the run snapshot, ledger, candidate status, or trace. Repeating a quote request for the same set returns the same grant while it remains unused.

If no plan is available, the snapshot changed, a candidate is missing or invalid, or every candidate fails the service feasibility gate, the response is `ABSTAIN` with an explicit `fallback_code`; no candidate is approved and no export is selected. A fallback never fabricates a plan, power value, candidate ID, or metric. The Control Room clears prior decision details when the run or snapshot changes and shows `STALE`, `ABSTAIN`, or the current quote with allowlisted evidence and reason codes. The preview lists each emitted objective and explains criteria omitted because a solve was unavailable, its first action duplicated the service-first option, or the synthetic snapshot has no tariff stress inputs.

The MPC currently solves two deterministic objectives: minimize DC throughput after the lowest achievable firm-service shortfall, and maximize adjusted margin after fixing that shortfall. It emits only candidates with distinct first actions and reports each omitted criterion. The API supports up to three members in the versioned contract, but this implementation emits at most two. A single-use decision ID is required to commit any MPC option; the step transaction rechecks its set, hashes, snapshot, service feasibility, physics, and accounting, then consumes the ID with the idempotent receipt. Direct `candidate_id` steps are rejected, and events invalidate unused grants. These are synthetic optimization and ledger checks, not real tariff forecasts, hardware diagnostics, or equipment commands. Groq remains opt-in and disabled by default; this local Decisor does not call a model.

The Control Room compares candidates only when the same set contains at least two distinct first actions. Each card shows the criterion, reservation reachability and pack eligibility, shortfall in kWh, first-action service check, adjusted first-step energy margin in BRL, and site action in kW; deadline projections are expandable. A valid Decisor quote marks its selected member, while `QUOTE` itself remains read-only. The one-step request carries both that `candidate_id` and its `decision_id`; a missing or mismatched candidate is rejected. Existing SQLite candidate rows migrate into deterministic singleton sets, so an older candidate cannot be combined with a later emission.

Implementation, contract-test, and browser evidence: [Advance 16 validation record](docs/validation/advance-16-mpc-candidate-sets.md).

## Paired policy benchmark

The Control Room button **Run policy comparison** calls `POST /v1/benchmarks/policy-comparison`. It runs two 32-interval (8-hour) episodes from the existing Appendix A profile. S01 starts at replay cursor 0; S02 starts at cursor 48. Each episode uses seed 0, the same initial stock, reservation, synthetic on-time swap event, tariffs, and limits for all three policies. The response includes a shared SHA-256 input hash and a ledger hash for each policy.

- **A** keeps the initial family stock target fixed for the whole episode: X 9.00 kWh and Y 3.00 kWh. It never exports and charges below target when compatible charging capacity is available. The X shortfall remains visible when the fixture has no X charger, including the synthetic quarantined return.
- **B** buys when the observed buy tariff is at or below R$0.35/kWh and sells when the observed sell tariff is at or above R$0.60/kWh. If both thresholds match, it sells first. It keeps at least one dispatchable pack per family at a fixed floor: one X pack at or above 4.25 kWh and one Y pack at or above 2.50 kWh. These family floors are explicit benchmark parameters, separate from each pack's physical `min_residual_kwh`. Packs are considered in ascending ID order. All actions pass `Simulation.commit`.
- **C** reuses the current rolling MPC and `validate_plan`. At each step it receives only the next 32 tariff values present in the existing profile, then commits one action. It does not load prices beyond that profile.

Every policy receives an independent copy of the same episode state and the same scheduled swap at relative interval 2. The summary reports AC kWh, net energy margin, swaps on time/total, total and dispatchable terminal stock by family, target shortfall, physical violations, validator vetoes, and fallback use. Margin includes sale revenue, purchase cost, export fees, and synthetic wear; swap revenue is excluded. A fallback uses a validated reserve recovery charge when needed or HOLD with zero export. A/B/C pack ordering is deterministic, and the MPC solver's pack variables are ID-sorted.

These are fixed synthetic cases, not a 24-hour distribution or evidence of policy superiority. S02's initial 32-price window has R$0.35/kWh buy and R$0.50/kWh sell; later rolling MPC steps may see later prices from the same source profile as its window advances. Raw margins are shown alongside terminal stock and service, so results with different terminal stock are not equivalent outcomes. No measured equipment, customer data, external model, or hardware is involved.

Recorded API, test, and browser evidence: [advance 11 validation report](docs/validation/advance-11-policy-benchmark.md).

## Test matrix

| Case | Expected result | Evidence in test |
|---|---|---|
| Initial preview | B exports 2 kW and C exports 1 kW; total 0.75 kWh and R$0.85 margin | `test_reservation_replans_and_commits_once` |
| Firm X reservation arrives before commit | B is reserved; stale preview is rejected; replanned C export is 0.25 kWh and about R$0.2833 margin | `test_reservation_replans_and_commits_once` |
| Commit and retry | One in-memory ledger entry; identical retry returns it and a different preview is rejected | `test_reservation_replans_and_commits_once` |
| C becomes unavailable after B is reserved | Export is zero and A/B reservations remain assigned | `test_losing_c_blocks_export_and_preserves_reservations` |
| Undercharged firm reservation | Imports only enough AC to meet its DC energy target; no pack exports in that step | `test_undercharged_reservation_imports_before_any_export` |
| Section 5 round trip | 1.00 kWh bought at R$0.35 yields 0.90 kWh DC; selling 0.81 kWh at R$1.20 gives R$0.514 total, while R$0.50 gives −R$0.053 | `test_section_five_round_trip_arithmetic` |
| MPC known-tariff round trip vs HOLD | MILP uses only the 32 supplied prices, respects terminal inventory, reports purchase/sale/fee/wear terms, earns synthetic R$0.514 at a R$1.20 sale, and holds when the R$0.50 sale would net −R$0.053 | `test_round_trip_objective_and_hold_comparison` |
| Variant profile S01 and S02 | Profitable future spread buys at the current low interval; a R$0.50 sale against R$0.35 buying holds after losses and wear | `test_variant_profile_covers_s01_profitable_buy_and_s02_hold` |
| Paired policy benchmark | S01/S02 use one input hash across A/B/C; repeated runs match, all intervals pass the physical validator, energy balances close, B holds its fixed family floors, and C falls back without export on an infeasible plan or planner failure | `test_policy_benchmark_pairs_s01_s02_and_repeats_exactly`, `test_policy_benchmark_vetoes_infeasible_mpc_plan`, `test_policy_benchmark_falls_back_to_validated_hold_when_mpc_fails` |
| MPC firm reservation | A reachable deadline is met; a target above pack capacity is marked infeasible with a reported shortfall | `test_firm_reserve_is_met_or_reported_infeasible` |
| MPC physical limits and exclusivity | Site import/export limits, pack modes, and point-of-connection mode are checked independently | `test_site_limits_and_site_exclusivity_are_checked`, `test_plan_rejects_stale_snapshot_and_simultaneous_pack_modes` |
| MPC stale or invalid plan | Version/hash changes and simultaneous pack charge/discharge are rejected independently of the solver | `test_plan_rejects_stale_snapshot_and_simultaneous_pack_modes` |
| Appendix A MPC input | Existing pack limits, tariff fields and the fixed A reservation map into the standalone planner | `test_appendix_a_limits_and_reservation_map_to_mpc_input` |
| MPC tariff contract and solver | Requires 32 known intervals; plan records SciPy/HiGHS versions and an observed HiGHS status | `test_known_tariff_vector_must_cover_the_supported_horizon`, `test_round_trip_objective_and_hold_comparison` |
| API MPC first action and replan | A step commits only the first MPC action; the next candidate has a new snapshot version and input hash | `test_mpc_first_action_replans_and_events_invalidate_candidates` |
| Decision quote is read-only | Bound candidate-set hash and snapshot; local source; allowlisted evidence; no changes to run, ledger, candidate status, or trace | `test_decision_quote_is_local_read_only_and_bound_to_the_planner_candidate` |
| One-use MPC decision grant | Direct candidate-ID commits are rejected; a matching grant commits once, is consumed transactionally, and concurrent attempts cannot reuse it | `test_mpc_commit_requires_a_quote_and_consumes_its_decision_id_once`, `test_concurrent_mpc_commits_consume_one_quote_once` |
| Service priority over margin | A higher-margin candidate with an infeasible first action is not selected over a service-feasible, lower-margin alternative | `test_decision_prioritizes_service_feasibility_over_margin` |
| Decision fail-closed cases | Stale, foreign, malformed, tampered, cross-emission, or service-infeasible candidates abstain with an explicit fallback and no export approval | `test_decision_abstains_for_stale_unemitted_or_unbound_candidate_sets`, `test_decision_rejects_candidates_combined_from_separate_plan_emissions`, `test_decision_falls_back_when_stored_candidate_fails_validation`, `test_decision_abstains_without_export_approval_when_service_is_infeasible` |
| Stored MPC candidate validation | Tampered candidate is reconstructed and rejected before any ledger change | `test_mpc_candidate_json_is_revalidated_before_commit` |
| MPC horizon mapping | A reservation due before the first complete 15-minute interval is rejected | `test_mpc_rejects_reservation_deadline_before_first_interval` |
| API concurrent retry | Concurrent requests with the same idempotency key return one receipt and advance the cursor once; a new key can commit the next interval | `test_concurrent_step_retry_is_idempotent_and_next_interval_can_commit` |
| API events and stale candidates | Accepted events increment the version and invalidate plans without moving time; stale steps have no state side effects | `test_mpc_first_action_replans_and_events_invalidate_candidates`, `test_events_advance_version_and_reject_stale_step` |
| Synthetic swap lifecycle | On-time fulfillment consumes the reserved pack, records the explicit return separately from energy margin, quarantines it across restart, and invalidates stale plans | `test_swap_is_on_time_separate_from_energy_margin_and_recovers_idempotently` |
| Swap rejection and legacy SQLite defaults | Incompatible or late swaps leave snapshots unchanged; old runs default to an empty swap ledger and non-quarantined packs | `test_swap_rejects_incompatible_family_energy_and_invalid_payload_atomically`, `test_swap_after_deadline_is_rejected_without_partial_state`, `test_existing_sqlite_run_defaults_new_swap_fields_safely` |
| 24-hour replay termination and determinism | Two 96-step ledgers have the same SHA-256; the cursor ends at 96 and rejects another step | `test_replay_ends_after_96_steps_and_ledger_hash_repeats` |
| Final report contract | The 96-step report retains units, trace ID, and the complete 97-event trace | `test_replay_ends_after_96_steps_and_ledger_hash_repeats` |
| Browser Control Room replay | Baseline and MPC steps, pause after an in-flight commit, fresh MPC planning, cursor, tariff profile, ledger, and new-run reset | `docs/validation/advance-9-control-room.md` |
| Browser layout and keyboard | Desktop and 360×800 inspection, no horizontal overflow, keyboard strategy selection and focused step | `docs/validation/advance-9-control-room.md` |
| SQLite recovery | A new app instance reads persisted packs, cursor, virtual time, and trace from SQLite | `test_run_state_and_trace_recover_after_app_restart` |
| PostgreSQL migrations and preserved receipts | A legacy schema upgrades without changing run state/ledger or the prior command receipt | `test_legacy_schema_migration_preserves_run_ledger_and_command_receipt` |
| PostgreSQL cross-connection concurrency | Concurrent idempotency inserts and lease claims converge to one command/fence; two commands on one run commit once | `test_concurrent_idempotency_insert_and_lease_claim_are_database_atomic`, `test_concurrent_different_commands_on_one_run_commit_only_once` |
| PostgreSQL outage and restart (R09/R11) | Readiness returns 503 while the container is stopped; run, cursor, ledger, trace, report, and receipt match after restart | `docs/validation/advance-19/postgres-continuity-evidence.json` |
| PostgreSQL browser flow | Edge run/step/event/recovery, fresh-session isolation, keyboard focus, and no horizontal overflow at 1280×720 and 360×800 | `docs/validation/advance-19/browser-evidence.json` |
| Loopback and input contract | Non-loopback clients, free-text commands, and steps without idempotency keys are rejected | `test_api_rejects_non_loopback_clients`, `test_validation_rejects_free_text_commands_and_missing_idempotency` |
| Browser CORS contract | Local Vite origins can call the API without credentials; public origins are not allowed | `test_cors_allows_only_local_web_origins_without_credentials` |

## Provider routing and persisted live budgets (advance 24)

The allowlisted provider order is Groq (`openai/gpt-oss-20b`), Cloudflare Workers AI (`@cf/openai/gpt-oss-20b`), eligible Gemini Flash-Lite, then the deterministic policy. Cloudflare and Gemini are considered only when their project eligibility flags are explicitly confirmed; Groq also requires `GROQ_ADVISOR_ENABLED=true`. An empty `MODEL_ROUTE` or missing key uses deterministic assessments. The UI and API report `DETERMINISTIC`; they never label a response `LIVE` without a validated provider response.

Each role call is bound to `role`, input snapshot version/hash, task ID, `allowed_tools`, and a shared round budget. Current assessment roles receive no tools. The server validates the response contract, status, current version and hash, evidence allowlist, and role-specific permissions before accepting a provider result. Persisted role receipts and provider-attempt records include the provider/model actually used, observed or estimated token usage, latency, status, task/input identity, and budget counts. Repeated rounds reuse completed role checkpoints only for the matching run, snapshot version, and input hash.

Per round, the defaults allow at most four initial role calls, eight HTTP attempts across failover and any continuation, one continuation per role, and a 12-second absolute deadline (8 seconds is the response-time target). Configurable session limits default to three live rounds per 15 minutes; the service has two concurrent live slots, and the global daily budget defaults to 120 HTTP attempts. Per-provider daily limits can lower the global cap. SQLite and PostgreSQL persist these reservations; the PostgreSQL session-window and concurrency checks use transaction locks.

429 responses respect `Retry-After` and pause that provider while routing remains eligible for the next provider. Timeout, transport, and 5xx errors fail over without repeating a completed role. Authentication rejection or an unavailable model disables that provider and stores an alert. Invalid 4xx requests stop without retry loops; malformed responses are rejected. Quota exhaustion, deadline expiry, or no valid provider result keeps the product deterministic. No live provider call was made for this advance; routing checks use fake transports.

The current control values are documented in [`.env.example`](.env.example). The requirement-to-evidence matrix, commands, browser observations, and remaining verification limits are in [`docs/validation/advance-24-routing-quotas.md`](docs/validation/advance-24-routing-quotas.md).

## Scope and limits

The local deterministic simulator supports a 96-step cursor. The checked-in `RECORDED REPLAY` was captured from one completed API run against the synthetic Appendix A scenario; its tariffs, state and events are not real operating inputs. The separate four-row `ILLUSTRATIVE FIXTURE` remains a handcrafted example and is not a simulator run. The model handles either AC import or AC export over 0.25 hours, per-pack power limits, charge/discharge efficiencies, pack-side DC energy changes, capacity/residual limits, and synthetic wear of R$0.06 per DC kWh of throughput. An MPC candidate is planned over 32 known intervals, while each API request commits at most its first action. The paired benchmark also runs fixed 32-step S01/S02 comparisons; it is a narrow synthetic benchmark, not a measured operational result or a 24-hour distribution. A swap can be recorded at or before its reservation deadline: the assigned pack leaves stock and an explicitly metered, distinct return enters quarantine. The return stays out of dispatch and MPC until an explicit inspection release flow exists; inspection and release are not implemented in this slice. Swap records do not add revenue to energy margin. The API outputs identify `deterministic-baseline` and `deterministic-mpc`; neither is an agent or AI. The replay clock does not control physical equipment.

Calculations retain Python floating-point precision; the tests compare derived values with tolerances instead of rounding money or energy to display units.

The values are not measurements or calibrated hardware parameters. This slice does not establish electrical equivalence, battery-life accuracy, operational performance, or market profitability. Dispatch uses synthetic data only, binds to loopback, and supports enumerated event types rather than free-text optimization commands. The on-demand Mercado advisor is separate from dispatch, has no tools, and cannot change the run or ledger. SQLite remains the fast development profile. PostgreSQL storage, concurrent fencing, and a container restart have passed local integration checks. Provider routing and quota mechanisms have local fake-transport and persistence tests; production provider availability, account eligibility, paid-plan behavior, deployment, multi-host failover, and external traffic remain unverified. No provider/model calls or live dispatch were used in this advance. There is no stochastic MPC, model-based automated decision-maker, or hardware connection. The local deterministic quote is a preview of an emitted candidate, not an autonomous agent or execution approval. The complete product described by the specification remains unimplemented.

## Release packaging and recorded static replay (advance 26)

`Dockerfile` builds the React bundle from `apps/web/package-lock.json`, installs the exact Python set in `requirements-runtime.lock`, and serves React and FastAPI from one container origin. The frontend uses relative `/v1`, `/healthz`, and `/readyz` paths; Vite proxies those paths to the loopback API during development. The API serves the built SPA after registering API routes, falls back to `index.html` only for extensionless non-API paths, and keeps missing assets and `/v1/*` as 404s. The container runs as an unprivileged user. `/healthz` is liveness only; `/readyz` verifies the configured database and schema and is the container/Render readiness check. Neither endpoint calls a provider or exposes the connection string.

The default runtime mode remains loopback-only. `APP_LOOPBACK_TRUSTED_PEERS` is empty by default and, when needed for a local container port-forward, accepts only an explicit comma-separated list of exact private source IPs; CIDRs and forwarded-IP headers are not trusted. Keep the host port bound to `127.0.0.1`. `APP_RUNTIME_MODE=hosted` requires the exact `APP_PUBLIC_HOST`, rejects other Host and Origin values, sets the session cookie Secure, and allows only the matching HTTPS origin. CORS accepts exact origins; wildcard origins are rejected. The Render manifest sets hosted mode and gets the service hostname from Render, but has no provider keys and creates no database. `DATABASE_URL` is `sync: false` and must be supplied manually from an external PostgreSQL service. For Neon, use its pooled `-pooler` connection string for web traffic; do not paste a credential into this repository. Without server-side provider opt-ins and keys the app stays `DETERMINISTIC`.

`apps/web/public/replay/` contains a static, versioned playback. `recorded.v1.json` is a `RECORDED REPLAY` generated from snapshots, persisted step receipts, the API trace and final report for an actual completed local simulator run. Its inputs are synthetic; no real tariffs, live provider/model calls or device control were used. The browser verifies the SHA-256 envelope and sequence before showing rows. `recorded-source.v1.json` preserves the API capture used by the deterministic generator, and the page links both downloads. Playback loads only these static files and works without FastAPI or a database. `fixture.html` keeps the original four-row handcrafted `ILLUSTRATIVE FIXTURE` separate from recorded simulator data. The directory is copied into the React production build and can be served by itself; GitHub Pages hosting or other public deployment is not configured here.

To reproduce the actual capture and build its versioned artifact from a fresh local API run:

```powershell
python scripts/recorded_replay.py capture
python scripts/recorded_replay.py generate
python scripts/recorded_replay.py verify
```

`capture` starts a temporary loopback FastAPI process with an isolated temporary SQLite database and deterministic routing, executes all 96 idempotent steps, reads the saved snapshots, command receipts, trace and report, and stops only the process it started. It writes the source capture and static artifact. `generate` is deterministic for that source capture; `verify` checks the source, ordering, receipts, component hashes and artifact hash. No provider key is read or sent. To preview without starting the API, run `python scripts/tasks.py replay --port 4288` and open `http://127.0.0.1:4288/`.

The requirement-to-artifact-to-command matrix, executed results, screenshots and remaining release gates for this change are in [`docs/validation/advance-26-recorded-replay.md`](docs/validation/advance-26-recorded-replay.md).

There is no Makefile. On Windows, `scripts/tasks.ps1` is a thin PowerShell entry point to the shared `scripts/tasks.py` task logic:

```powershell
.\scripts\tasks.ps1 dev
.\scripts\tasks.ps1 test
.\scripts\tasks.ps1 replay --port 4190
.\scripts\tasks.ps1 build
```

If the current PowerShell policy blocks the script, invoke it with a process-scoped policy: `powershell -ExecutionPolicy Bypass -NoProfile -File .\scripts\tasks.ps1 smoke --url http://127.0.0.1:8181`. This does not change the user's saved execution policy.

`dev` starts the SQLite API on loopback port 8000 and Vite on 5173 by default; set `SWAPGRID_API_PORT` to change the API port. `test` runs Python unittest discovery followed by the web tests, lint, and build. `replay` serves the static recorded replay directory on loopback and does not start FastAPI. `build` creates the local `swapgrid-desk:local` image. To smoke-check a container running on a free loopback port (change 8181 if occupied), run it in one terminal and the smoke task in another. If Docker port forwarding reports a private bridge gateway as its source, set `APP_LOOPBACK_TRUSTED_PEERS` to that one exact IP; leave it empty when no trusted peer is needed:

```powershell
# Replace this example IP with the exact private gateway IP observed for your Docker network.
docker run --rm --name swapgrid-desk-smoke -p 127.0.0.1:8181:10000 -e APP_PROFILE=sqlite -e APP_RUNTIME_MODE=loopback -e APP_LOOPBACK_TRUSTED_PEERS=172.22.0.1 swapgrid-desk:local
.\scripts\tasks.ps1 smoke --url http://127.0.0.1:8181
```

For the JURY-FREE profile, set `APP_PROFILE=postgres` and supply an external PostgreSQL `DATABASE_URL`; no database is created by `render.yaml`. Use a free loopback port for local integration and browser checks. The session's release report records exact commands, results, the R08/R12 evidence and gaps, and the current host limits: [`docs/validation/advance-25-release-prep.md`](docs/validation/advance-25-release-prep.md).

On 2026-12-10, the official [Render Free documentation](https://render.com/docs/free), [Render Blueprint reference](https://render.com/docs/blueprint-spec), [Neon plan limits](https://neon.com/docs/introduction/plans), [Neon connection pooling](https://neon.com/docs/connect/connection-pooling), and [GitHub Pages overview](https://docs.github.com/en/pages/getting-started-with-github-pages/what-is-github-pages) showed the relevant Free/static options still offered. These limits can change. Render Free web services sleep after 15 minutes idle, take about a minute to wake, and have ephemeral filesystems; the official docs caution against using Free services for production. Neon Free has finite compute, storage, and egress allowances and suspends compute after five minutes idle. GitHub Pages is available for public repositories on GitHub Free. This is configuration compatibility only: no host account, external database, or deployment was created or measured.

The repository still has no approved third-party license. Choosing one remains a release decision requiring owner approval; this advance adds none.
