"""Synthetic deterministic scenarios exposed by SwapGrid Desk."""

from dataclasses import dataclass

from simulation import Pack, Reservation, Simulation


REPLAY_INTERVALS = 96
MPC_HORIZON_INTERVALS = 32


@dataclass(frozen=True)
class KnownTariffProfile:
    version: str
    start_at: str
    buy_prices_brl_per_kwh: tuple[float, ...]
    sell_prices_brl_per_kwh: tuple[float, ...]
    interval_minutes: int = 15
    replay_intervals: int = REPLAY_INTERVALS


_buy_prices = [1.60] * (REPLAY_INTERVALS + MPC_HORIZON_INTERVALS - 1)
_sell_prices = [1.20] * len(_buy_prices)
_buy_prices[0], _sell_prices[0] = 0.35, 0.20
_buy_prices[1:8], _sell_prices[1:8] = [0.80] * 7, [0.20] * 7
_buy_prices[8:16], _sell_prices[8:16] = [0.80] * 8, [1.20] * 8
_buy_prices[48:80], _sell_prices[48:80] = [0.35] * 32, [0.50] * 32

APPENDIX_A_MPC_PROFILE = KnownTariffProfile(
    "appendix-a-variant-synthetic-v2",
    "2026-01-01T17:00:00Z",
    tuple(_buy_prices),
    tuple(_sell_prices),
)


def appendix_a() -> Simulation:
    return Simulation(
        packs=(
            Pack("A", "X", 4.40, 4.25, 2),
            Pack("B", "X", 4.60, 4.00, 2),
            Pack("C", "Y", 3.00, 2.50, 1, max_charge_kw=4.0,
                 max_energy_kwh=4.0),
        ),
        reservations=(Reservation("swap-a", "X", "17:30", 4.25, "A"),),
        site_import_kw=4.0,
    )
