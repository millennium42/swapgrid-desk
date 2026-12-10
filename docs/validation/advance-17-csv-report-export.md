# Advance 17 — CSV report export and session isolation

Date: 2026-12-10  
Scope: add a versioned CSV report while preserving JSON and bind runs to an anonymous browser session. The previous Decisor work remains intact.

## Contract

`GET /v1/runs/{run_id}/report` remains JSON by default; `?format=json` is explicit JSON and `?format=csv` returns `text/csv; charset=utf-8` with an attachment filename based on the run UUID. Unsupported formats fail validation with HTTP 422.

The CSV schema is `swapgrid-report.csv.v1`. Its columns carry run ID, scenario ID/version, snapshot version, status, strategy, trace ID, sequence/cursor/time, metric name/value/unit, step power/energy/margin values, and JSON-encoded details. Rows are typed as `run`, `metric`, `step`, or `event`. Aggregate energy metrics use kWh and the energy-margin metric uses BRL; the run details retain the complete units map, including kW. Step and event details preserve the original records as JSON. The standard CSV writer quotes JSON details that contain commas and quotes.

Each `/v1` browser session receives a random 24-hour `HttpOnly`, `SameSite=Lax` cookie. SQLite stores the credential's SHA-256 hash, not the raw token. New runs carry the session ID; every run-ID route, including trace and both report formats, is restricted to that session. Missing and foreign runs share the same 404 response. Expired or missing credentials create a fresh session without access to prior runs. CORS accepts credentials only from the configured local web origins; preflight requests reach CORS without requiring a run cookie.

The Run trace panel offers separate JSON and CSV downloads using the current run, reports success/failure through the existing status path, and restores keyboard focus to the initiating button after the browser starts a download.

## Verification

- API regressions cover the versioned CSV header and records, JSON compatibility, units, content headers, unsupported format, CSV quoting/parsing of comma/quote/newline details, and a committed ledger step.
- Session regressions cover the 24-hour anonymous cookie, hash-only credential storage, expired-cookie rotation, same-session access, cross-session 404s for run state/trace/report/step, and credentialed CORS including a run-route preflight.
- `python -m unittest discover -v`: **72 tests passed** (API, MPC, and simulation suites).
- From `apps/web`: `npm test`: **23 passed**; `npm run lint`: passed; `npm run build`: passed (TypeScript and Vite, 22 modules).
- Browser E2E used a disposable SQLite database and local Vite/API servers in Microsoft Edge **158.0.4370.61**. The app created a run and committed one synthetic step (cursor 1); the owner context read it with its HttpOnly/Lax cookie and a fresh context received 404 for the same run.
- At **1280×720**, `document.documentElement.scrollWidth` was **1280**. Keyboard Tab moved from JSON to CSV with `:focus-visible` true and a solid 3 px outline. Enter downloaded `swapgrid-report-<run-prefix>.csv`; the CSV contained `run`, `metric`, `step`, and `event` records. JSON downloaded with the matching run trace ID. Focus returned to each initiating button and both success notices appeared.
- At **360×800**, `scrollWidth` was **360**. The two export buttons were vertically stacked at 302 px wide. Keyboard focus on CSV remained visible with a solid 3 px outline; Enter downloaded the CSV and focus returned to the button.
- `git diff --check`: passed.

## Scope limits

This advance adds a report representation, local download controls, and anonymous local-session ownership. It uses only synthetic run data; no live telemetry, hardware, cloud service, model, provider key, or paid API was used. No deployment was performed. This is run isolation, not the complete queued-command, quota, or production session-recovery design in the wider specification. Runs created before session ownership are not reassigned to a new session. Later specification work remains open.
