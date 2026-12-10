# Advance 15 — Local deterministic Decisor

**Date:** 2026-12-10  
**Scope:** First read-only Decisor over planner-emitted candidates in the current synthetic Appendix A replay.

## Delivered

- Added the typed `decision-agent.v1` contract and `POST /v1/runs/{run_id}/decision`.
- The endpoint binds the request to the current snapshot, recomputed MPC input hash, and candidate-set hash. It loads only persisted candidates for that run and snapshot, revalidates the stored MPC plan and first-step service preview, and derives `BUY`, `HOLD`, or `SELL` from that first action.
- The policy is local and deterministic. Its order is physical validity, lexicographic reservation/service feasibility, validated adjusted first-action margin, lower DC cycling, fewer mode changes, then candidate ID. Responses carry closed reason codes and server-derived evidence IDs checked against an allowlist.
- The current planner emits one candidate per plan response. The decision endpoint now rejects multi-ID requests: it will not combine candidate IDs from separate plan emissions. The contract test covers that case.
- `QUOTE` is preview-only and does not modify the ledger, run state, candidate status, or trace. The existing one-step control commits only after the same client validation checks the run, snapshot, candidate, hashes, action, and evidence; the server revalidates the candidate on commit.
- The Control Room shows `NOT REQUESTED`, `STALE`, `ABSTAIN`, `DEGRADED`, or `OK`; it clears old candidate/evidence facts on snapshot or run changes. Invalid client responses show `INVALID_RESPONSE` and cannot authorize a step. The evidence disclosure is keyboard-operable.
- No model, provider, credential, paid dependency, deployment, or live control was used. Other agents’ contracts and modes were not changed.

## Security and accessibility review

- Request schemas reject extra fields, duplicate IDs, malformed hashes, and invalid versions. The endpoint caps the request size, scopes candidate lookup to the current run, checks snapshot/input/profile/status, revalidates stored plan contents and service feasibility, and rechecks snapshot/hash before returning.
- Caller-supplied action values and evidence are not accepted. Invalid, stale, absent, and all-infeasible cases abstain without a selected candidate or recommended action.
- The Decisor panel uses a labelled section, a polite live status, native `<details>/<summary>`, and a visible 3 px focus outline. Keyboard activation was checked in the browser. At both requested viewports, the document had no horizontal overflow.
- `honest-verification` was applied. `e2e-testing-patterns` and `wcag-audit-patterns` are scoped by their local instructions to Millani Artes/Tauri, so their workflows were not imported into this SwapGrid web app; the requested browser and accessibility checks were performed directly.

## Verification

### Automated checks

The final test run recorded 58 Python tests and 19 web component tests passing. `npm run lint`, `npm run build` (`tsc -b` and Vite production build), and `git diff --check` also passed.

The focused contract tests `test_decision_rejects_candidates_combined_from_separate_plan_emissions` and `test_decision_abstains_when_first_action_service_preview_is_infeasible` passed. The former covers candidate-set binding; the latter covers the all-infeasible fallback when the first-step service preview fails.

### Manual browser inspection

Environment: Chrome on `http://127.0.0.1:5173/`, using the local API at `127.0.0.1:8000` and synthetic Appendix A data. Provider assessments were not requested.

| Viewport | Observations |
| --- | --- |
| 1280 × 720 | `innerWidth=1280`, `innerHeight=720`; document/body `clientWidth` and `scrollWidth` were 1265 px, with no horizontal overflow. Tab focused “Run the grid squeeze” with a solid 3 px amber outline. Enter started the run. The planner produced candidate `3261d918-37ab-4fb5-871a-d38e0d466798`; the Decisor returned `DEGRADED / QUOTE / BUY`, the candidate-set hash began `bded400c`, and 11 allowlisted evidence items were available. Before commit the ledger remained 0/96. Pressing Enter on “Advance one step” committed only interval 1: 1.00 kWh imported, 0.00 kWh exported, and −R$0.40 margin. The panel changed to `STALE` and cleared the previous candidate and evidence. |
| 360 × 800 | `innerWidth=360`, `innerHeight=800`; document/body `clientWidth` and `scrollWidth` were 345 px, with no horizontal overflow. The decision panel measured 287 px wide from x=29 to x=316. Enter opened “Allowlisted decision evidence (11)”; focus was on the summary with a solid 3 px amber outline, and the 11 evidence items were visible. The candidate hash wrapped within the panel. |

After the step, a current snapshot-1 plan returned `OK / QUOTE / HOLD`, with the same first-step validation and no second ledger entry. Marking Pack C unavailable advanced the snapshot to version 2; the panel showed `STALE` and removed the prior candidate ID. Reset opened a new version-0 run with a fresh empty ledger and `NOT REQUESTED` decision state; the prior run remained stored.

After the server-side singleton-set guard and client evidence checks were added, a final browser pass against the restarted local API used only synthetic data. At 1280 × 720, `innerWidth=1280` and document `clientWidth`/`scrollWidth=1265` (vertical scrollbar only); keyboard Enter started the run and requested the MPC preview. The Decisor returned `DEGRADED / QUOTE / BUY` for snapshot 0. Enter expanded the 11-item evidence disclosure, and the summary retained its visible 3 px amber focus outline. Marking Pack C unavailable advanced the run to snapshot 1; the panel showed `STALE` and omitted the old candidate facts. At 360 × 800, `innerWidth=360`, document/body `clientWidth` and `scrollWidth=345`, and the panel measured 287 px wide at x=29. Replanning produced `OK / QUOTE / HOLD` for snapshot 1; the candidate hash fit its 255 px content box without overflow. The ledger remained at 0/96 in this final pass, no dispatch step was committed, browser console errors were empty, and the temporary viewport override was reset. The initial smoke pass had reached an already-running API with the prior response status; the panel failed closed, and the check was repeated successfully after restarting the local API from this checkout. The two-emission aggregation case was verified by the focused API contract test.

## Limits

The planner currently emits a singleton candidate set, so a live comparison among competing candidates and cycling/mode-change tie-breaks is not exercised in this increment. The policy does not generate an alternative or conservative fallback plan; on missing, stale, invalid, or all-infeasible input it returns an explicit abstention. All observed values are synthetic and do not validate physical equipment or a real dispatch system.
