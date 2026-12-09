# SwapGrid Desk

SwapGrid Desk is a synthetic battery swap station (BSS) dispatch simulator. All prices, pack values, limits, and events in the current implementation are illustrative.

## What exists

- The original product specification is preserved at [`docs/spec/SwapGrid-Desk-Spec-Zyrelyx.md`](docs/spec/SwapGrid-Desk-Spec-Zyrelyx.md).
- A standard-library Python simulation covers the single 15-minute dispatch in Appendix A: packs A/B/C, a firm X-family reservation arriving before commit, stale-preview rejection, one ledger posting, and zero export when C becomes unavailable.
- The reproducible checks use Python 3.10+ and its built-in `unittest` runner; no third-party packages are required.
- Initial implementation baseline: 2026-12-09, using the fixture from specification version 2.0 dated 2026-12-08.

Run from the repository root:

```sh
python -m unittest discover -v
```

## Test matrix

| Case | Expected result | Evidence in test |
|---|---|---|
| Initial preview | B exports 2 kW and C exports 1 kW; total 0.75 kWh and R$0.85 margin | `test_reservation_replans_and_commits_once` |
| Firm X reservation arrives before commit | B is reserved; stale preview is rejected; replanned C export is 0.25 kWh and about R$0.2833 margin | `test_reservation_replans_and_commits_once` |
| Commit and retry | One in-memory simulation ledger entry; a second commit is rejected | `test_reservation_replans_and_commits_once` |
| C becomes unavailable after B is reserved | Export is zero and A/B reservations remain assigned | `test_losing_c_blocks_export_and_preserves_reservations` |

## Scope and limits

This is a one-step, deterministic fixture. It models AC export power over 0.25 hours, pack-side energy removal as AC energy divided by 0.90 discharge efficiency, residual-energy and pack/site power limits, and a synthetic wear charge of R$0.06 per DC kWh. Export margin includes only synthetic sale revenue, the configured per-kWh export fee (zero for this fixture), and wear. The R$1.60/kWh purchase tariff is recorded in the source specification but is not charged here because this slice performs no charging or import.

Calculations retain Python floating-point precision; the tests compare derived values with tolerances instead of rounding money or energy to display units.

The values are not measurements or calibrated hardware parameters. This slice does not establish electrical equivalence, battery-life accuracy, operational performance, or market profitability. It has no charging, time progression beyond this step, solver/MILP, agents/LLM, API, UI, database, or hardware connection. The complete product described by the specification remains unimplemented.
