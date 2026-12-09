# SwapGrid Desk

SwapGrid Desk is a synthetic battery swap station (BSS) dispatch simulator. All prices, pack values, limits, and events in the current implementation are illustrative.

## What exists

- The original product specification is preserved at [`docs/spec/SwapGrid-Desk-Spec-Zyrelyx.md`](docs/spec/SwapGrid-Desk-Spec-Zyrelyx.md).
- A standard-library Python simulation covers the single 15-minute dispatch in Appendix A, AC import and pack charging, and AC export with DC pack depletion. An undercharged firm reservation is charged before any export; stale previews are rejected and an identical commit retry returns the original ledger entry.
- A thin FastAPI service exposes the synthetic Appendix A scenario, isolated runs, enumerated events, a one-step commit, trace, and report. SQLite stores runs and idempotency receipts in the local user profile.
- `apps/web` is a React + TypeScript Control Room for that local API. It is labelled `SIMULATION` and `DETERMINISTIC` and does not expose live control or unsupported solver features.
- The checks use Python 3.10+ and `unittest`; the API runtime uses FastAPI, Pydantic, and Uvicorn, and its contract tests use HTTPX2.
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

Open `http://127.0.0.1:5173`. The app reads Appendix A from `http://127.0.0.1:8000`, creates a local run, adds the typed `swap-b` example reservation or changes pack C availability, and commits one step. It displays the resulting pack state, import/export energy, margin, service result, and API trace. The report button downloads the API's JSON report. Runs remain in the local SQLite database described above.

Vite binds to loopback only. The API allows browser origins from `localhost` and `127.0.0.1` on the development port `5173` and preview port `4173`; it does not allow credentials or public origins. For a production bundle, run `npm run build` from `apps\web`; `npm run preview` serves it on loopback port `4173`.

## Test matrix

| Case | Expected result | Evidence in test |
|---|---|---|
| Initial preview | B exports 2 kW and C exports 1 kW; total 0.75 kWh and R$0.85 margin | `test_reservation_replans_and_commits_once` |
| Firm X reservation arrives before commit | B is reserved; stale preview is rejected; replanned C export is 0.25 kWh and about R$0.2833 margin | `test_reservation_replans_and_commits_once` |
| Commit and retry | One in-memory ledger entry; identical retry returns it and a different preview is rejected | `test_reservation_replans_and_commits_once` |
| C becomes unavailable after B is reserved | Export is zero and A/B reservations remain assigned | `test_losing_c_blocks_export_and_preserves_reservations` |
| Undercharged firm reservation | Imports only enough AC to meet its DC energy target; no pack exports in that step | `test_undercharged_reservation_imports_before_any_export` |
| Section 5 round trip | 1.00 kWh bought at R$0.35 yields 0.90 kWh DC; selling 0.81 kWh at R$1.20 gives R$0.514 total, while R$0.50 gives −R$0.053 | `test_section_five_round_trip_arithmetic` |
| API step retry | An identical idempotency key returns the original receipt; a new key cannot create a second ledger entry | `test_step_is_idempotent_and_only_commits_once` |
| API stale version and events | An accepted reservation increments the snapshot version; a stale step is rejected and a current step replans | `test_events_advance_version_and_reject_stale_step` |
| Local recovery | A new app instance reads persisted packs and trace from SQLite | `test_run_state_and_trace_recover_after_app_restart` |
| Loopback and input contract | Non-loopback clients, free-text commands, and steps without idempotency keys are rejected | `test_api_rejects_non_loopback_clients`, `test_validation_rejects_free_text_commands_and_missing_idempotency` |
| Browser CORS contract | Local Vite origins can call the API without credentials; public origins are not allowed | `test_cors_allows_only_local_web_origins_without_credentials` |

## Scope and limits

This is a one-step, deterministic fixture. It models either AC import or AC export over 0.25 hours, per-pack power limits, charge/discharge efficiencies, pack-side DC energy changes, capacity/residual limits, and a synthetic wear charge of R$0.06 per DC kWh of throughput. Margin includes synthetic sale revenue, purchase cost, the configured per-kWh export fee (zero for this fixture), and wear. Import and export cannot occur in the same step. Each API run commits at most one step; accepted reservation and pack-availability events must arrive before it. The section 5 arithmetic test runs a charging step and a separate selling step to preserve that constraint; it is not a multi-step simulation or a demo benchmark.

Calculations retain Python floating-point precision; the tests compare derived values with tolerances instead of rounding money or energy to display units.

The values are not measurements or calibrated hardware parameters. This slice does not establish electrical equivalence, battery-life accuracy, operational performance, or market profitability. The API uses synthetic data only, accepts no credentials, binds to loopback, and supports enumerated event types rather than free-text optimization commands. SQLite is a development-profile persistence check; it does not prove publication-profile concurrency and does not replace PostgreSQL. The Control Room only exposes the existing API. This slice still has no multi-step clock, solver/MILP, agents/LLM, live mode, or hardware connection. The complete product described by the specification remains unimplemented.
