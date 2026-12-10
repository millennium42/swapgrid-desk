# Advance 19: durable PostgreSQL profile

Date: 2026-12-10. Scope: specification §§7, 11.1, 11.3 and continuity tests R04/R05/R06/R09/R11. This advance adds a durable local PostgreSQL profile; SQLite remains the fast development profile. The public database is selected explicitly with `APP_PROFILE=postgres` and `DATABASE_URL`. SQLite and PostgreSQL use separate connections and storage; this work does not copy or relocate the existing SQLite evidence file from advance 16.

## Implementation

- Added a `psycopg` 3 adapter and explicit `sqlite`/`postgres` profile validation. PostgreSQL selection without a URL, and a URL paired with the SQLite profile, are rejected. The selected database is the only source of run state; there is no in-memory fallback.
- Added recorded schema migrations `001_core_tables`, `002_command_receipts_and_fencing`, and `003_candidate_sets_and_session_scope`. Existing run state, command responses/receipts, and candidate rows are preserved and backfilled. PostgreSQL startup takes an advisory migration lock. A schema version newer than this application or a failed migration holds readiness closed.
- `/readyz` opens the configured database, checks the database engine version, required tables and columns, and the complete migration head. It returns only profile/version facts and makes no provider call. `/healthz` remains independent of database state.
- PostgreSQL command insertion uses the `(run_id, idempotency_key)` uniqueness constraint with `ON CONFLICT DO NOTHING`. Claims increment attempt and fencing token atomically in one conditional `UPDATE`. During a commit, the worker locks its command row and run row, rechecks the live lease/fence and expected snapshot, then stores snapshot, trace, ledger effect, and stable receipt in one transaction. The run-row lock also serializes trace sequence allocation. PostgreSQL startup does not clear another worker's live lease; expired work can be reclaimed after its lease.
- Added Compose service `postgres` on loopback port 55432 with a named persistent volume and `pg_isready` healthcheck. The image reference is pinned to the locally present Postgres 17 Alpine repository digest recorded in `compose.yaml`. The existing Postgres container on 5432 was left untouched. `.env.example` contains only local placeholder values; no `.env` or provider credential was added.
- The Control Room footer now says “PERSISTED RUNS,” which is accurate for either selected storage profile.

## Verification

- SQLite suite: `python -m unittest discover -v` — 79 passed; the six PostgreSQL-only integration cases were skipped in this profile. SQLite database-path behavior, profile configuration, and old SQLite row migrations remain covered.
- PostgreSQL integration: `python -m unittest test_postgres_integration -v` against the Compose Postgres 17.11 service — 6 passed. It covered legacy state/receipt migration, eight concurrent inserts and claims across independent connections, monotonic fencing/takeover, malicious-looking idempotency text as a bound value, two different same-run commands racing (one applied, one rejected, one ledger row), R04 recovery after an abandoned lease, R05 same receipt on a new app instance, R06 session isolation, and incompatible migration-head readiness.
- R09/R11 container check: `python scripts/verify_postgres_continuity.py` stopped only this Compose project's Postgres service, observed `/readyz` return 503, restarted the service, then compared persisted run, trace, report, and receipt. Post-restart values matched: snapshot version 2, cursor 1, one ledger row, trace sequences `[1, 2, 3]`, same report and receipt, and same command ID after repeating the step. The service was left running and healthy.
- Browser E2E: `npm run test:e2e:advance19` on local Edge 158.0.4370.61 against the running PostgreSQL API. Observed run creation, step, dropped response after commit, same-key recovery, keyboard-created reservation event, and a fresh browser context receiving 404 for the other session's run. The run ended at snapshot version 2 with cursor 1 and one ledger row. No uncaught page errors were observed.
- Desktop viewport 1280×720: document/body width 1280; no horizontal overflow. Mobile viewport 360×800: document/body width 360; no horizontal overflow. Tab/Enter focus was visible on start, step, recovery, and event controls; focus returned to the step control after recovery. See the [browser evidence](advance-19/browser-evidence.json), [desktop screenshot](advance-19/desktop-1280x720.png), [mobile screenshot](advance-19/mobile-360x800.png), and [database restart evidence](advance-19/postgres-continuity-evidence.json).
- Web build `npm run build` and lint `npm run lint` passed. Python syntax checks passed.

## Evidence limits

- R04 was exercised by claiming a command, confirming no ledger effect, expiring that abandoned lease, and reclaiming it with a higher fence. The test did not kill an OS process at an arbitrary instruction boundary.
- R05 used a new FastAPI app instance against the same PostgreSQL database and verified the original receipt; it did not kill and relaunch the Uvicorn process. The browser test independently dropped the HTTP response after a persisted commit and recovered the same receipt.
- R06 covered separate PostgreSQL connections for duplicate insert/claim races and real browser-session isolation. The race used threads and independent database connections in one test process; a multi-host deployment was not exercised.
- R09 covered an actual local database outage/restart and an incompatible migration head. Known compatible older rows are upgraded automatically; no destructive rollback or production release was attempted.
- R11 covered a real Compose Postgres restart with an active session cookie, then compared run cursor/version, ledger, trace, report, and replayed command. It did not test managed-cloud failover or network partitions.
- Provider failover, live model calls, quota charging, public hosting/cold starts, production traffic, and hardware dispatch were outside this advance. In particular, R01–R03, R07–R08, R10, and R12 remain unverified. No provider/model call, deployment, external account, or paid resource was used.

## Reproduction

From the repository root in PowerShell, copy `.env.example` to `.env`, run `docker compose up -d --wait postgres`, set `$env:APP_PROFILE = "postgres"` and `$env:DATABASE_URL` to the example URL, then start the API and Vite. Run the Python integration command and `npm run test:e2e:advance19` as described in the README. Run `python scripts/verify_postgres_continuity.py` for the database stop/restart check; the script refuses URLs outside the local Compose database on port 55432.
