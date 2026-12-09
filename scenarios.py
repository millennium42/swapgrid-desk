"""Synthetic deterministic scenarios exposed by SwapGrid Desk."""

from simulation import Pack, Reservation, Simulation


def appendix_a() -> Simulation:
    return Simulation(
        packs=(
            Pack("A", "X", 4.40, 4.25, 2),
            Pack("B", "X", 4.60, 4.00, 2),
            Pack("C", "Y", 3.00, 2.50, 1),
        ),
        reservations=(Reservation("swap-a", "X", "17:30", 4.25, "A"),),
    )
