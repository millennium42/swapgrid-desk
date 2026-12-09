"""Synthetic deterministic scenarios exposed by SwapGrid Desk."""

from dataclasses import dataclass

from simulation import Pack, Reservation, Simulation


@dataclass(frozen=True)
class KnownTariffProfile:
    version: str
    start_at: str
    buy_prices_brl_per_kwh: tuple[float, ...]
    sell_prices_brl_per_kwh: tuple[float, ...]
    interval_minutes: int = 15


APPENDIX_A_MPC_PROFILE = KnownTariffProfile(
    "appendix-a-flat-synthetic-v1",
    "17:00",
    (1.60,) * 32,
    (1.20,) * 32,
)


def appendix_a() -> Simulation:
    return Simulation(
        packs=(
            Pack("A", "X", 4.40, 4.25, 2),
            Pack("B", "X", 4.60, 4.00, 2),
            Pack("C", "Y", 3.00, 2.50, 1),
        ),
        reservations=(Reservation("swap-a", "X", "17:30", 4.25, "A"),),
    )
