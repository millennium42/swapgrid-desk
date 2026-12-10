# Advance 14 — Health & Capacity

**Date:** 2026-12-10

**Scope:** Section 6 Health & Capacity specialist. The Decisor is not part of this advance.

## Delivered

- Added the versioned `health-capacity-assessment.v1` contract and read-only `POST /v1/runs/{run_id}/health-capacity-assessment` endpoint.
- Assessment uses deterministic local rules over the current synthetic run and ledger. It does not use a local or remote model, Groq, credentials, sensor telemetry, or an equipment interface.
- Server validates the snapshot version, SHA-256 input hash, risk codes, recommendation citations, and allowlisted evidence, then rereads the snapshot and hash before returning. Invalid input, response drift, and snapshot changes fail safe as `ABSTAIN` without risks, observations, evidence, or recommendations.
- Outcomes are `OK`, `DEGRADED`, and `ABSTAIN`. Closed risks are `PACK_UNAVAILABLE`, `PACK_QUARANTINED`, and `NO_EXPORT_HEADROOM`; recommendations preserve unavailability/quarantine or advise zero export. The endpoint does not mutate run state, pack flags, limits, quarantine, ledger, or trace.
- Throughput is an exposure proxy calculated as cumulative pack-side charged energy plus exported energy in the synthetic ledger. It is not SoH, remaining life, measured degradation, or a diagnosis. Missing maximum stored energy is shown as “Not modeled.”
- Export headroom is a synthetic pack-level physical upper bound before service matching. It is not service-matched or site dispatch capacity. No state-of-charge is inferred.
- The UI labels results `LOCAL SYNTHETIC`, displays the proxy method, conservative recommendations, and allowlisted evidence, and clears results when the run or snapshot changes. The request button remains local and read-only.

## Verification

Commands run after the implementation changes:

- Repository root: `rtk proxy python -m unittest discover -v` — 52 passed.
- `apps/web`: `rtk npm test` — 13 passed; `rtk npm run lint` — passed; `rtk npm run build` — passed.
- Repository root: `rtk proxy git diff --check` — passed.

Manual browser inspection used the local Vite app and API with synthetic data only. No model/provider call was made and no deployment was performed.

| Viewport | Findings |
| --- | --- |
| 1280×720 | `clientWidth` and `scrollWidth` were both 1265 px (vertical scrollbar); no element extended beyond the viewport. Tab focused the run action with a 3 px amber outline and 3 px offset. Enter opened a synthetic run and the assessment returned `OK`, snapshot 0, with three pack observations and nine allowlisted evidence IDs. |
| 360×800 | `clientWidth`, document `scrollWidth`, and body `scrollWidth` were all 345 px (vertical scrollbar); no overflowing elements. The specialist and pack cards used a single column; panel width was 319 px with 13 px side gutters. The evidence disclosure retained the 3 px amber keyboard-focus outline and expanded with Enter. |

Keyboard and snapshot flow:

1. Tab and Enter started a new synthetic run and requested the assessment.
2. Marking Pack C unavailable in the simulation advanced the snapshot to version 1 and immediately cleared the prior result. A new request returned `DEGRADED` with `PACK_UNAVAILABLE`, recommendation `KEEP_UNAVAILABLE`, and evidence `health.pack.C.state`; the UI explicitly stated that no changes were applied.
3. Resetting the simulation created a new run at version 0 and cleared the result. Pack C returned to its initial synthetic state.
4. The evidence disclosure is keyboard reachable, visibly focused, and exposes the nine evidence IDs when expanded. The new panel’s spacing and status treatment were compared with the adjacent read-only service panel; the three pack cards collapse to one column on mobile.

## Validation setup note

The first live browser check encountered an already-running local API process serving the pre-rename `dispatchable_headroom_kwh` field. The UI rejected that response and showed `ABSTAIN`, as designed. After restarting only the local test API from the current source, the final browser checks above returned validated `OK` and `DEGRADED` assessments. This was a stale validation process; no compatibility fallback was added for the obsolete field.

## Limits

These checks establish behavior against the current synthetic simulation only. They do not establish real telemetry quality, battery health, safe operating capability, operational dispatch suitability, or equipment control. The existing Groq opt-in remains unchanged and disabled by default; this specialist does not access it.
