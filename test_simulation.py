import unittest

from simulation import AlreadyCommitted, Pack, Reservation, Simulation, StalePreview


def appendix_a() -> Simulation:
    return Simulation(
        packs=(
            Pack("A", "X", 4.40, 4.25, 2),
            Pack("B", "X", 4.60, 4.00, 2),
            Pack("C", "Y", 3.00, 2.50, 1),
        ),
        reservations=(Reservation("swap-a", "X", "17:30", 4.25, "A"),),
    )


class AppendixATest(unittest.TestCase):
    def test_reservation_replans_and_commits_once(self) -> None:
        sim = appendix_a()
        first = sim.preview()
        self.assertEqual([(a.pack_id, a.power_kw) for a in first.allocations],
                         [("B", 2.0), ("C", 1.0)])
        self.assertAlmostEqual(first.export_kwh, 0.75)
        self.assertAlmostEqual(first.margin_brl, 0.85)
        self.assertAlmostEqual(first.allocations[0].energy_after_kwh, 4.0444444444, places=8)
        self.assertAlmostEqual(first.allocations[1].energy_after_kwh, 2.7222222222, places=8)

        with self.assertRaises(ValueError):
            sim.add_reservation(Reservation("invalid", "X", "17:15", 4.25, "A"))
        self.assertEqual(sim.version, 0)
        self.assertEqual(sim.preview(), first)

        sim.add_reservation(Reservation("swap-b", "X", "17:15", 4.25))
        with self.assertRaises(StalePreview):
            sim.commit(first)

        replanned = sim.preview()
        self.assertEqual([(a.pack_id, a.power_kw) for a in replanned.allocations],
                         [("C", 1.0)])
        self.assertAlmostEqual(replanned.export_kwh, 0.25)
        self.assertAlmostEqual(replanned.margin_brl, 0.2833333333, places=8)
        entry = sim.commit(replanned)
        self.assertAlmostEqual(sim.packs["C"].energy_kwh, 2.7222222222, places=8)
        self.assertEqual(sim.packs["B"].energy_kwh, 4.60)
        self.assertEqual(len(sim.ledger), 1)
        self.assertEqual(entry, sim.ledger[0])
        with self.assertRaises(AlreadyCommitted):
            sim.commit(replanned)
        self.assertEqual(len(sim.ledger), 1)

    def test_losing_c_blocks_export_and_preserves_reservations(self) -> None:
        sim = appendix_a()
        sim.add_reservation(Reservation("swap-b", "X", "17:15", 4.25))
        sim.set_pack_available("C", False)
        preview = sim.preview()
        self.assertEqual(preview.export_kwh, 0)
        self.assertEqual(preview.allocations, ())
        self.assertTrue(preview.service_feasible)
        entry = sim.commit(preview)
        self.assertEqual(entry.export_kwh, 0)
        self.assertEqual([item.pack_id for item in sim.reservations], ["A", "B"])
        self.assertEqual(len(sim.ledger), 1)


if __name__ == "__main__":
    unittest.main()
