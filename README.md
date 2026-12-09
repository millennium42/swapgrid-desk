# SwapGrid Desk

SwapGrid Desk is a synthetic battery swap station (BSS) dispatch simulator. All prices, pack values, limits, and events in the current implementation are illustrative.

## What exists

- The original product specification is preserved at [`docs/spec/SwapGrid-Desk-Spec-Zyrelyx.md`](docs/spec/SwapGrid-Desk-Spec-Zyrelyx.md).
- A standard-library Python simulation covers the single 15-minute dispatch in Appendix A, AC import and pack charging, and AC export with DC pack depletion. An undercharged firm reservation is charged before any export; stale previews are rejected and an identical commit retry returns the original ledger entry.
- A thin FastAPI service exposes the synthetic Appendix A scenario, isolated runs, enumerated events, a one-step commit, trace, and report. SQLite stores runs and idempotency receipts in the local user profile.
- `apps/web` is a React + TypeScript Control Room for that local API. It is labelled `SIMULATION` and `DETERMINISTIC` and does not expose live control or unsupported solver features.
- `mpc.py` is a deterministic planner using SciPy's MILP interface and HiGHS. The local API and Control Room support versioned MPC previews; the baseline path remains available.
- The checks use Python 3.10+ and `unittest`; the API runtime uses FastAPI, Pydantic, and Uvicorn, and its contract tests use HTTPX2. The MPC module requires SciPy.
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

The SQLite database is created at `%USERPROFILE%\.swapgrid-desk\runs.sqlite3` (or `~/.swapgrid-desk/runs.sqlite3` on Unix). It survives API restarts. To run the contract and recovery checks:

```powershell
python -m pip install -r requirements-dev.txt
python -m unittest discover -v
```

## Local Control Room

Start the API in one PowerShell terminal with `python api.py`, then install and start the web app in another:

```powershell
cd apps\web
npm install
npm run dev
```

Open `http://127.0.0.1:5173`. The app reads Appendix A from `http://127.0.0.1:8000`, creates a local run, adds the typed `swap-b` example reservation or changes pack C availability, and commits one step. A run can commit the baseline preview or request a deterministic MPC preview for 32 synthetic intervals; only that plan's first 15-minute action can be committed. It displays the resulting pack state, import/export energy, margin, service result, and API trace. The report button downloads the API's JSON report. Runs remain in the local SQLite database described above.

Vite binds to loopback only. The API allows browser origins from `localhost` and `127.0.0.1` on the development port `5173` and preview port `4173`; it does not allow credentials or public origins. For a production bundle, run `npm run build` from `apps\web`; `npm run preview` serves it on loopback port `4173`.

## Deterministic MPC module

`plan_mpc(MPCInput(...))` accepts a versioned snapshot and returns a plan containing only the first 15-minute action. Internally it solves 32 intervals (8 hours) with `scipy.optimize.milp`; the observed result identifies a HiGHS status. The local solver versions verified for this change are SciPy 1.18.1 and HiGHS 1.12.0.

The initial supported scope is 1–24 `Pack` records, at most one family-checked, fixed-pack firm reservation per pack, separate site import/export limits, per-pack charge/discharge power, energy bounds and efficiencies, and exactly 32 finite, non-negative known buy and sell tariff values in R$/kWh. A reservation deadline is an input interval from 1 through 32. The reserved pack cannot export during the horizon. If the fixed assignment cannot meet its deadline under the input limits, the returned reservation status reports its energy and shortfall as infeasible. Prices are only read from the input's `known_*_prices` vectors; those values must represent prices known at that snapshot. The planner does not load realized future prices, infer prices, choose reserve assignments, or create scenarios. The current Appendix A packs can be represented directly; their unspecified charge capacities remain zero.

For each pack, `E[t+1] = E[t] + 0.25 × (eta_charge × charge_kw − discharge_kw / eta_discharge)`. Binary constraints prohibit pack charge/discharge overlap and site import/export overlap; their bounds come from the pack and site limits. Terminal energy must be at least the starting energy per pack, so an economic comparison with HOLD does not count selling down the starting inventory as profit. The minimized cost is `purchase − sale + export fees + synthetic wear`, where wear is `R$0.06 × (DC energy charged + DC energy discharged)` by default. Conversion losses appear in the energy equation and are not deducted a second time. HOLD has zero purchase, sales, fees and wear; the round-trip test compares it with buying 1.00 kWh at R$0.35, storing 0.90 kWh DC, then selling 0.81 kWh at R$1.20: `0.972 − 0.350 − 0.108 = R$0.514` versus HOLD at R$0.00. These are synthetic arithmetic, not a measured result or benchmark.

The returned plan stores the snapshot version and SHA-256 input hash. `validate_plan` rejects version/hash drift and independently rechecks the proposed first action, physical limits, exclusive modes and first-step accounting. The full solver trajectory is also checked independently before its aggregate horizon economics are returned. This is a deterministic single-input MPC, not stochastic optimization; the Control Room displays the first-action economics separately from the horizon projection, and execution remains one step only.

The local API exposes `POST /v1/runs/{id}/plan` with an empty JSON object. It uses the scenario's `appendix-a-flat-synthetic-v1` profile (32 known intervals at R$1.60/kWh buy and R$1.20/kWh sell) and stores the candidate with its run, snapshot version, and input hash. Prices cannot be supplied by the caller. `POST /v1/runs/{id}/step` accepts the optional `candidate_id`; it reconstructs and validates the stored plan inside the transaction, checks the first action against the current Simulation stock and limits, recalculates the one-step ledger, and commits only that action. An accepted event invalidates prior candidates. No 32-interval trajectory is executed in SQLite. The synthetic horizon starts at 17:00, so reservations must be assignable and due within its complete 15-minute intervals through 01:00; it is not a live clock or tariff forecast.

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
| MPC firm reservation | A reachable deadline is met; a target above pack capacity is marked infeasible with a reported shortfall | `test_firm_reserve_is_met_or_reported_infeasible` |
| MPC physical limits and exclusivity | Site import/export limits, pack modes, and point-of-connection mode are checked independently | `test_site_limits_and_site_exclusivity_are_checked`, `test_plan_rejects_stale_snapshot_and_simultaneous_pack_modes` |
| MPC stale or invalid plan | Version/hash changes and simultaneous pack charge/discharge are rejected independently of the solver | `test_plan_rejects_stale_snapshot_and_simultaneous_pack_modes` |
| Appendix A MPC input | Existing pack limits, tariff fields and the fixed A reservation map into the standalone planner | `test_appendix_a_limits_and_reservation_map_to_mpc_input` |
| MPC tariff contract and solver | Requires 32 known intervals; plan records SciPy/HiGHS versions and an observed HiGHS status | `test_known_tariff_vector_must_cover_the_supported_horizon`, `test_round_trip_objective_and_hold_comparison` |
| API MPC candidate | Server-owned versioned tariffs, persisted candidate, event invalidation, and one-step commit distinct from baseline | `test_mpc_plan_invalidation_and_single_step_commit` |
| Stored MPC candidate validation | Tampered candidate is reconstructed and rejected before any ledger change | `test_mpc_candidate_json_is_revalidated_before_commit` |
| MPC horizon mapping | A reservation due before the first complete 15-minute interval is rejected | `test_mpc_rejects_reservation_deadline_before_first_interval` |
| API step retry | An identical idempotency key returns the original receipt; a new key cannot create a second ledger entry | `test_step_is_idempotent_and_only_commits_once` |
| API stale version and events | An accepted reservation increments the snapshot version; a stale step is rejected and a current step replans | `test_events_advance_version_and_reject_stale_step` |
| Local recovery | A new app instance reads persisted packs and trace from SQLite | `test_run_state_and_trace_recover_after_app_restart` |
| Loopback and input contract | Non-loopback clients, free-text commands, and steps without idempotency keys are rejected | `test_api_rejects_non_loopback_clients`, `test_validation_rejects_free_text_commands_and_missing_idempotency` |
| Browser CORS contract | Local Vite origins can call the API without credentials; public origins are not allowed | `test_cors_allows_only_local_web_origins_without_credentials` |

## Scope and limits

The simulation and API remain a one-step deterministic fixture. They model either AC import or AC export over 0.25 hours, per-pack power limits, charge/discharge efficiencies, pack-side DC energy changes, capacity/residual limits, and synthetic wear of R$0.06 per DC kWh of throughput. An MPC candidate is planned over 32 known intervals, but each API run still commits at most one 15-minute action; accepted reservation and pack-availability events must arrive before commit. The API outputs identify `deterministic-baseline` and `deterministic-mpc`; neither is an agent or AI. The section 5 arithmetic test runs a charging step and a separate selling step, and is not a multi-step simulation or a demo benchmark.

Calculations retain Python floating-point precision; the tests compare derived values with tolerances instead of rounding money or energy to display units.

The values are not measurements or calibrated hardware parameters. This slice does not establish electrical equivalence, battery-life accuracy, operational performance, or market profitability. The API uses synthetic data only, accepts no credentials, binds to loopback, and supports enumerated event types rather than free-text optimization commands. SQLite is a development-profile persistence check; it does not prove publication-profile concurrency and does not replace PostgreSQL. There is no multi-step runtime clock, stochastic MPC, agents/LLM, live mode, or hardware connection. The complete product described by the specification remains unimplemented.
