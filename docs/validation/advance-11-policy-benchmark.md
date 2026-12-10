# Advance 11 — paired policy benchmark validation

All episodes, prices, pack states, and results below are synthetic. This is a deterministic comparison of two fixed 32-interval episodes (8 hours each), not a 24-hour distribution or evidence that one policy is superior.

## Benchmark inputs and policy parameters

- Source: `appendix-a-variant-synthetic-v2`; interval length: 15 minutes; deterministic seed: `0`.
- S01 starts at profile cursor 0. S02 starts at cursor 48. Each policy receives an isolated copy of the same initial state and episode input, including the same scheduled event at episode interval 2: one on-time X swap, returning 1.00 kWh into quarantine.
- A keeps the initial family stock targets fixed for the entire episode: X 9.00 kWh and Y 3.00 kWh. It never exports and charges below target when compatible charging capacity exists. The fixture has no X charging power, so the X target shortfall remains visible.
- B buys at or below R$0.35/kWh and sells at or above R$0.60/kWh. When both thresholds match, it sells first. It preserves one individually dispatchable pack per family at or above the fixed floors X 4.25 kWh and Y 2.50 kWh. These are explicit family policy floors, separate from each pack's physical `min_residual_kwh`.
- C is the existing deterministic rolling MPC. It receives only the next 32 prices available in the source profile at each planning step. In S02 the first supplied 32-price window is R$0.35 buy / R$0.50 sell; later rolling windows advance only through the same source profile.
- A/B pack ordering and the MPC solver order are deterministic. All committed actions pass `Simulation.commit`; MPC plans also pass `validate_plan`. A failed or infeasible MPC plan falls back to a validated reserve-recovery charge when needed, otherwise a zero-power HOLD.
- Margin is energy-only: sale proceeds minus purchase cost, export fees, and synthetic battery wear. Swap revenue is excluded. Results report total and dispatchable terminal family stock, target shortfall, swaps, violations, vetoes, and fallback use.

The endpoint was called twice in the deterministic API test and returned identical parsed JSON results. Within each episode all three policies shared the same input SHA-256 (`S01: ae9440d33de6b556d9fe1994fec7647eb8df15d7497cf27fda09230f6247f13c`; `S02: 14f341d4bf9c8bc47471829f8c43d3aa7f59044d24c17525cab2f310bc35440c`).

## Local API result

Observed from `POST /v1/benchmarks/policy-comparison` against the temporary local API after the fixed-target and per-pack floor changes. Energy values are kWh AC unless marked as stock (kWh in packs); margins are BRL. Rounding here is for display only.

| Episode | Policy | Imported | Exported | Net energy margin | Swaps on time / total | Terminal stock X / Y | Dispatchable X / Y | Target shortfall X / Y | Violations / vetoes / fallback | B floor violations |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| S01 | A | 0.00 | 0.00 | 0.0000 | 1 / 1 | 5.60 / 3.00 | 4.60 / 3.00 | 3.40 / 0.00 | 0 / 0 / 0 | — |
| S01 | B | 1.00 | 1.58 | 1.3810 | 1 / 1 | 5.25 / 2.50 | 4.25 / 2.50 | 3.75 / 0.50 | 0 / 0 / 0 | 0 |
| S01 | C | 2.96 | 2.50 | 0.7530 | 1 / 1 | 5.60 / 2.89 | 4.60 / 2.89 | 3.40 / 0.11 | 0 / 0 / 0 | — |
| S02 | A | 0.00 | 0.00 | 0.0000 | 1 / 1 | 5.60 / 3.00 | 4.60 / 3.00 | 3.40 / 0.00 | 0 / 0 / 0 | — |
| S02 | B | 1.11 | 0.00 | -0.4489 | 1 / 1 | 5.60 / 4.00 | 4.60 / 4.00 | 3.40 / 0.00 | 0 / 0 / 0 | 0 |
| S02 | C | 1.11 | 0.00 | -0.4489 | 1 / 1 | 5.60 / 4.00 | 4.60 / 4.00 | 3.40 / 0.00 | 0 / 0 / 0 | — |

These raw results have different terminal stocks and targets, so their margins are not equivalent outcomes. No policy is declared superior.

## Checks and browser evidence

- `python -m unittest discover -v`: 35 tests passed, including repeated-run determinism, identical input hashes, energy balance and kW/kWh units, event timing, policy A's fixed target/charge action, policy B's high-price sale and individual ready-pack floors, physical validation, and MPC failure/infeasibility fallbacks.
- `npm run lint`: passed.
- `npm run build`: passed.
- The local API's `/readyz` returned `{"status":"ready"}` using the temporary SQLite database `%TEMP%/swapgrid-desk-advance11.sqlite3`. The browser preview and API use loopback only.
- Final browser E2E was repeated on the rebuilt UI at `http://127.0.0.1:4173` against the temporary API/SQLite backend. Tab reached **Run policy comparison** with a visible roughly 3 px gold focus ring; Enter ran it and the status changed from “Comparing…” to “Synthetic S01/S02 comparison finished. No winner is declared.” Both result cards appeared with 32 × 15-minute durations and 1/1 on-time swaps. The S01 B disclosure showed zero ready-pack floor violations, floors and dispatchable stock X 4.25/Y 2.50 kWh, 32 validated intervals, zero planner failures, and a 4.44e-16 kWh balance error.

| Browser viewport | DOM client width / scroll width | Horizontal overflow | Layout and keyboard result | Console |
|---|---|---|---|---|
| 1280×720 | Not exposed by CUA | No horizontal bar or clipped content observed visually; width not measured in DOM | Three policy cards side by side; Tab focus visible; Enter displayed S01/S02 | Not read in final inspection |
| 360×800 | Not exposed by CUA | No horizontal bar or clipped content observed visually; width not measured in DOM | Cards stack in one column and text wraps; focus visible on the next disclosure; Enter displayed S01/S02 | Not read in final inspection |

The viewport was restored after inspection. The CUA browser did not expose `clientWidth`/`scrollWidth`, so this report records visual overflow inspection without reusing width numbers from an earlier build. These checks cover the synthetic local interface only; they do not establish assistive-technology user testing or hardware behavior.

No external deployment, LLM provider, local inference, hardware, or real operational data was used.
