# SwapGrid Desk

SwapGrid Desk is a synthetic battery swap station (BSS) dispatch simulator. All prices, pack values, limits, and events in the current implementation are illustrative.

## What exists

- The original product specification is preserved at [`docs/spec/SwapGrid-Desk-Spec-Zyrelyx.md`](docs/spec/SwapGrid-Desk-Spec-Zyrelyx.md).
- A standard-library Python simulation covers the single 15-minute dispatch in Appendix A, AC import and pack charging, and AC export with DC pack depletion. An undercharged firm reservation is charged before any export; stale previews are rejected and an identical commit retry returns the original ledger entry.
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
| Commit and retry | One in-memory ledger entry; identical retry returns it and a different preview is rejected | `test_reservation_replans_and_commits_once` |
| C becomes unavailable after B is reserved | Export is zero and A/B reservations remain assigned | `test_losing_c_blocks_export_and_preserves_reservations` |
| Undercharged firm reservation | Imports only enough AC to meet its DC energy target; no pack exports in that step | `test_undercharged_reservation_imports_before_any_export` |
| Section 5 round trip | 1.00 kWh bought at R$0.35 yields 0.90 kWh DC; selling 0.81 kWh at R$1.20 gives R$0.514 total, while R$0.50 gives −R$0.053 | `test_section_five_round_trip_arithmetic` |

## Scope and limits

This is a one-step, deterministic fixture. It models either AC import or AC export over 0.25 hours, per-pack power limits, charge/discharge efficiencies, pack-side DC energy changes, capacity/residual limits, and a synthetic wear charge of R$0.06 per DC kWh of throughput. Margin includes synthetic sale revenue, purchase cost, the configured per-kWh export fee (zero for this fixture), and wear. Import and export cannot occur in the same step. The section 5 arithmetic test runs a charging step and a separate selling step to preserve that constraint; it is not a multi-step simulation or a demo benchmark.

Calculations retain Python floating-point precision; the tests compare derived values with tolerances instead of rounding money or energy to display units.

The values are not measurements or calibrated hardware parameters. This slice does not establish electrical equivalence, battery-life accuracy, operational performance, or market profitability. It has no multi-step clock, solver/MILP, agents/LLM, API, UI, database, or hardware connection. The complete product described by the specification remains unimplemented.
