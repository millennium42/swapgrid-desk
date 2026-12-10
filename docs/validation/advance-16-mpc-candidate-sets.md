# Advance 16 — Persisted MPC candidate sets

**Date:** 2026-12-10
**Scope:** Emit, compare, select, and commit MPC alternatives from one persisted synthetic snapshot. This increment leaves the product Goal open for advance 17.

## Delivered

- `POST /v1/runs/{id}/plan` returns `mpc-candidate-set.v2`. Each set row is attached to its run, snapshot version, and planner input hash. Its SHA-256 binds the set ID, snapshot version, input hash, canonically sorted candidate IDs, and each candidate hash. The response includes the cursor, and the SQLite write rechecks run version, cursor, and recomputed input hash inside one transaction.
- The deterministic planner currently produces up to two candidates: a service-conservative objective and an adjusted-margin objective that fixes the best achievable firm-reservation shortfall first. It omits a duplicate first action and explains unavailable objectives. The third stress criterion is omitted with `NO_STRESS_INPUTS`; this synthetic snapshot provides one deterministic tariff path, without uncertainty bounds or stress cases. The endpoint accepts at most three candidates and rejects ambiguous criteria or omission metadata.
- `POST /v1/runs/{id}/decision` accepts only the complete member list and hashes of one current persisted set. It reconstructs and independently validates each plan and first-action preview before ranking. Its deterministic order prioritizes reservation service, then adjusted margin, lower DC cycling, and fewer mode changes. It never combines candidates from separate emissions.
- A valid decision is a read-only `decision-agent.v2` quote with a one-use decision ID. The UI highlights the quoted candidate in the comparison. The one-step commit requires that decision ID and its candidate ID; inside one transaction, it rechecks snapshot and cursor, the complete set and its member hashes, and the chosen plan’s physical, service, and accounting guardrails, then consumes the grant with the idempotent step receipt. Snapshot-changing events invalidate unused grants.
- The Control Room compares alternatives only when the current set contains at least two distinct first actions. Semantic list/article and definition-list markup shows objective, reservation reachability and pack eligibility, shortfall in kWh, first-action service check, first-step energy margin in BRL, and site action in kW AC. Reservation evidence and omitted criteria are expandable. Snapshot changes clear the old comparison and evidence.
- Existing SQLite candidate rows migrate to deterministic singleton sets. Old decision rows, if present, are associated with the migrated set and outstanding grants are invalidated on initialization. The Decisor remains local and deterministic; no model is called.

## Automated verification

Executed against an isolated export of the staged advance-16 index (including the stable tie-break regression):

- `rtk python -m unittest discover -v`: **69 tests passed** across API, MPC, and simulation.
- `rtk npm run test` from `apps/web`: **23 tests passed**.
- `rtk npm run lint` from `apps/web`: passed.
- `rtk npm run build` from `apps/web`: passed; TypeScript and Vite production build completed.
- `rtk proxy git -c core.whitespace=cr-at-eol diff --cached --check`: passed after the follow-up evidence was added; `cr-at-eol` matches the repository's existing CRLF Markdown file.

Relevant API regressions cover legacy singleton migration, candidate grouping and duplicate actions, mixed-emission rejection, snapshot/input-hash staleness, repeated or tampered members, service priority, selected-candidate validation, and concurrent one-use grant consumption. UI regressions cover valid multi-option rendering, singleton/collapsed sets, stale snapshots, duplicate IDs, invalid quotes, and selection binding.

## Browser verification

Chrome inspected the local Control Room at `http://127.0.0.1:5174/` against the isolated API at `http://127.0.0.1:8001/`, using the temporary SQLite database `advance16-browser-test-20261210/runs.sqlite3`. The scenario, pack availability, tariffs, reservations, and results were synthetic. Chrome DevTools responsive emulation was used for the stated viewport sizes.

| Viewport | Observed result |
| --- | --- |
| 1280 × 720 | Two candidates were visible side by side in the same snapshot comparison. Tab focus on **Advance one step** showed a visible 3 px gold outline. No horizontal overflow was apparent in the rendered page. |
| 360 × 800 | Candidate cards stacked in one column; labels and evidence wrapped within the panel. Tab focus on **Advance one step** showed the same visible outline. No horizontal overflow was apparent in the rendered page. |

On a synthetic snapshot 0, the planner emitted two distinct first actions: service-conservative `HOLD · 0.00 kW AC` with R$0.00 first-step margin, and adjusted-margin `BUY · 4.00 kW AC` with −R$0.40. Both showed reservations feasible 1/1, eligible packs 1/1, and 0.00 kWh shortfall. The local Decisor quoted the service-first HOLD with a preview-only grant. After Pack C was marked unavailable in the simulator, the snapshot advanced, the prior quote and comparison details cleared, and the UI showed `STALE`. Replanning returned one distinct current candidate; the one-step action advanced that run to cursor 1/96 and created exactly one ledger row (`HOLD`, 0.00 kWh import/export, R$0.00 margin). The previous quote was consumed and the prior-snapshot grant invalidated.

A second synthetic run was used to inspect the comparison at both viewports and remained at cursor 0. The disposable database ended with two runs (cursor/ledger lengths 1/1 and 0/0), three persisted sets, and quote statuses `committed`, `invalidated`, and `issued`. The issued quote belongs to the second read-only comparison run; no second step was committed.

The first browser attempt used a temporary DB directory that disappeared before the API was ready and produced two 503 event-request entries in DevTools. That API process was stopped; a fresh isolated DB was created, `/readyz` returned `ready`, and the synthetic flow above was rerun successfully. Those historical console entries were not erased or treated as evidence of a clean console. No market, service, or health-capacity provider assessment was requested.

### Follow-up browser check — 2026-12-10

After the candidate tie-break and disclosure updates, Chrome was inspected again at both viewports. At 1280x720, `innerWidth` was 1280 and both document and body `clientWidth`/`scrollWidth` were 1265. At 360x800, `innerWidth` was 360 and both widths were 345. The difference is the browser's vertical scrollbar; neither viewport had horizontal overflow. The two candidate cards and completed comparison stayed inside the available content width, stacking at the mobile viewport.

The user independently supplied measurements for this same browser flow: document `clientWidth=scrollWidth` was 1265 at 1280x720 and 345 at 360x800. They reported `Tab` from the Rolling MPC option focusing **Advance one step** (`document.activeElement` was that button, `:focus-visible=true`, solid 3 px `rgb(242, 196, 119)` outline), followed by one `Enter` commit from version 0 to 1 and cursor 0 to 1/96. The result was HOLD, 0.00 kWh import/export, and R$0.00 margin; the prior quote became stale and its candidate/evidence details cleared. This is user-reported corroboration, not a new browser action in this audit.

At both viewport sizes, keyboard Tab moved focus to **Advance one step** and Enter invoked exactly one step: snapshot version 0 to 1, cursor 0 to 1/96, one ledger row, `HOLD`, 0.00 kWh imported/exported, and R$0.00 margin. `:focus-visible` was true and the control showed a 3 px solid `rgb(242, 196, 119)` outline. The prior candidate quote became `STALE`. The comparison was then run by keyboard and completed with **No winner is declared**.

| Synthetic scenario | Policy | Import / export (kWh) | Margin | Swaps on time / total | Terminal X / Y (kWh) |
| --- | --- | --- | --- | --- | --- |
| S01 | A | 0.00 / 0.00 | R$0.00 | 1 / 1 | 5.60 / 3.00 |
| S01 | B | 1.00 / 1.58 | R$1.38 | 1 / 1 | 5.25 / 2.50 |
| S01 | C | 2.96 / 2.50 | R$0.75 | 1 / 1 | 5.60 / 2.89 |
| S02 | A | 0.00 / 0.00 | R$0.00 | 1 / 1 | 5.60 / 3.00 |
| S02 | B | 1.11 / 0.00 | -R$0.45 | 1 / 1 | 5.60 / 4.00 |
| S02 | C | 1.11 / 0.00 | -R$0.45 | 1 / 1 | 5.60 / 4.00 |

The user reported that the existing **Run policy comparison** completed with **No winner is declared**, and that all six rows had zero violations, vetoes, and fallbacks with no internal overflow in the comparison panels at either viewport. The UI disclosed that values were synthetic, declared no winner, and warned that differing terminal stock is not equivalent. This comparison is local synthetic evidence only; it does not establish physical validation, statistical performance, profitability, or a C-versus-D benchmark result.

## Security, accessibility, and limits

- The code review followed the API’s existing loopback/CORS boundary and checked set/run association, exact membership, hashes, transaction scope, candidate and grant status, replay/idempotency handling, and first-action revalidation. The existing local-origin and non-loopback contract tests passed; the new concurrent grant-consumption test passed. No new external or model call was added.
- Keyboard inspection confirmed the visible `:focus-visible` outline on the one-step control at both requested viewport sizes. The candidate comparison uses labelled section/list/article structures and `<dl>`/`<dt>`/`<dd>` metrics. A screen-reader session and full contrast audit were not performed.
- The planner emits at most two alternatives today. Stress-based planning remains unavailable until the input contract contains real uncertainty or stress facts. Browser layout and API integration establish only this synthetic local flow; they do not validate equipment, calibration, live tariffs, or operational performance.
- No C-versus-D benchmark conclusion was added. No hardware command, local/remote model, provider request, key, cost, or deploy was used.
