# Advance 13 — Serviço de Trocas assessment

## Contract and minimal inputs

The read-only `POST /v1/runs/{run_id}/service-assessment` endpoint builds a request from the current run snapshot and `Simulation`. The `service-assessment.v1` Pydantic contract contains:

- `snapshot_version` and a SHA-256 `input_hash` over the canonical request core.
- `OK`, `DEGRADED`, or `ABSTAIN` assessment status.
- Closed risk codes: `DEADLINE_PASSED`, `DEADLINE_AT_RISK`, `FAMILY_COMPATIBILITY_GAP`, and `DISPATCHABLE_STOCK_SHORTFALL`.
- Server-generated `evidence_ids` constrained to the request allowlist.

The provider receives the simulation cursor and active queue count; anonymous queue slots with family, intervals until deadline, assigned-pack eligibility, compatible dispatchable count, and energy-eligible dispatchable count; and a dispatchable pack count by family. Queue evidence uses stable server-created slot ordinals and carries no reservation or pack identifiers. The request omits customer IDs, reservation IDs, pack IDs, raw due-time strings, the energy or swap ledger, free text, tariff or price metadata, power values, forecasts, and dispatch actions.

The backend derives the allowable risk set from those current facts. A non-abstaining provider response must match that exact set and cite allowlisted evidence that supports each returned risk. A response cannot add a summary, recommendation, or action: its schema contains only version/hash, status, risk codes, and evidence IDs. `DEADLINE_AT_RISK` is the current interval or the next 15-minute interval; energy eligibility uses current simulated pack energy and does not assume future charging. `OK` requires evidence and no risk codes; `DEGRADED` requires risks and evidence; `ABSTAIN` carries neither.

Before and after a valid provider response, the API rebuilds and compares both snapshot version and input hash. A stale result is `UNAVAILABLE` / `ABSTAIN`. Invalid JSON, shape, contract version, snapshot, hash, risk set, or evidence reference also abstains. The endpoint has no write path and does not persist results.

## Provider and UI limits

The specialist uses the existing Groq adapter, model, timeout, output cap, and opt-in protection. `GROQ_ADVISOR_ENABLED=true` and a non-empty `GROQ_API_KEY` are both required. The adapter checks opt-in before it reads the key and returns `provider_disabled` without HTTP when opt-in is absent or false. No credential was read or printed for this advance, and no live provider call was made.

The Control Room has an accessible **Request service assessment** card with the existing quota/cost notice. Provider availability and assessment status are separate. The card only shows `LIVE` for the current version with the expected contract, provider, model, and hash shape; a snapshot version change clears its result. The specialist has no order, reservation, delay-acceptance, power-selection, dispatch, or commit authority.

## Verification

- `python -m unittest discover -v`: 47 tests passed, including the explicit family-gap and stock-shortfall cases.
- `npm test`: 8 component tests passed, covering validated/stale/invalid provider state, separate provider and assessment statuses, evidence, the opt-in/cost notice, and disabled control behavior.
- `npm run lint` and `npm run build` passed for the web app.
- Python API tests inject a stub. They cover current evidence citations, minimal inputs, unsupported risk/evidence/citations, malformed payload, hash and version mismatches, explicit opt-in and missing-secret paths with no HTTP, provider failure without state mutation, snapshot drift, family compatibility gap, and dispatchable stock shortfall.
- The browser E2E used a local API with the provider opt-in explicitly disabled and a temporary SQLite database. No external provider call was made.

## Local browser observations

Final inspection used the local Chromium in-app browser with explicit viewport overrides after the comparison and service assessment had rendered. The API used temporary SQLite databases and `GROQ_ADVISOR_ENABLED=false`; no credentials were read and no external provider call was made. For the reset regression only, the local API factory received an injected `service_completion` stub that returned a synthetic valid response; this verified UI state handling and was not a live Groq result.

- At 1280×720, `window.innerWidth` was 1280 and `clientWidth`, document `scrollWidth`, and body `scrollWidth` were all 1265 px (the 15 px difference is the vertical scrollbar). No element extended past the client width; no horizontal overflow was observed.
- At 360×800, `window.innerWidth` was 360 and `clientWidth`, document `scrollWidth`, and body `scrollWidth` were all 345 px, again accounting for the vertical scrollbar. No overflowing elements were found. The service card and S01/S02 policy cards stack vertically and remain readable.
- Keyboard path: Tab focused **Run the grid squeeze** with a visible 3 px outline and 3 px offset; Enter created the run. Enter on **Run policy comparison** rendered both episodes, and Enter on **Request service assessment** returned Provider `UNAVAILABLE` / Assessment `ABSTAIN` for snapshot 0 while the opt-in remained disabled.
- Reset regression: the injected local stub first produced Provider `LIVE` / Assessment `OK` for snapshot 0. Pressing **Reset · start a new run** created another run at snapshot 0, and the panel returned to `NOT REQUESTED` / `ABSTAIN`; the prior run's assessment was cleared even though the version number repeated.
- S01 uses a buy price of R$0.35/kWh and reaches R$1.20/kWh sell. Policy A imported/exported 0.00/0.00 kWh with R$0.00 energy margin; B imported/exported 1.00/1.58 kWh with R$1.38; C imported/exported 2.96/2.50 kWh with R$0.75. All three served 1/1 swaps with zero violations.
- S02 buys at R$0.35/kWh and its sell price peaks at R$0.50/kWh, below B's R$0.60/kWh threshold. A exported 0.00 kWh with R$0.00 margin; B and C exported 0.00 kWh and each had -R$0.45 margin. All served 1/1 swaps with zero violations. Terminal stock differs, so these raw margins do not establish a superior policy.

## Reproduction

From the repository root:

```powershell
python -m unittest discover -v
```

From `apps/web`:

```powershell
npm test
npm run lint
npm run build
```

For a temporary-database browser check from the repository root, keep provider opt-in disabled, start the API with the following command, then start Vite using the existing README instructions:

```powershell
$env:GROQ_ADVISOR_ENABLED = "false"
python -c 'import tempfile; from pathlib import Path; import uvicorn; from api import create_app; temp = tempfile.TemporaryDirectory(prefix="swapgrid-service-e2e-"); uvicorn.run(create_app(Path(temp.name) / "runs.sqlite3"), host="127.0.0.1", port=8000)'
```

The temporary database directory is removed when the API process exits. Do not add `GROQ_ADVISOR_ENABLED=true` for this E2E check.

## Scope limits

These checks establish a synthetic local contract and disabled-provider UI flow only. They do not establish Groq response quality, live service behavior, future-charge feasibility, a dispatch decision, measured station performance, or hardware integration. No health specialist, dispatch decision-maker, multi-agent coordinator, failover, assessment persistence, or deployment was added.
