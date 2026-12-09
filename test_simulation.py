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
        self.assertIs(sim.commit(replanned), entry)
        with self.assertRaises(AlreadyCommitted):
            sim.commit(first)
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

    def test_undercharged_reservation_imports_before_any_export(self) -> None:
        sim = Simulation(
            packs=(
                Pack("A", "X", 0.20, 0.10, 2, max_charge_kw=2,
                     eta_charge=0.90, max_energy_kwh=1.0),
                Pack("B", "Y", 1.00, 0.10, 2),
            ),
            reservations=(Reservation("swap-a", "X", "17:15", 0.60, "A"),),
            site_import_kw=2.0,
            site_export_kw=2.0,
            buy_price_brl_per_kwh=0.35,
        )

        preview = sim.preview()
        self.assertEqual(preview.mode, "charge")
        self.assertAlmostEqual(preview.import_kw, 1.7777777778, places=8)
        self.assertAlmostEqual(preview.import_kwh, 0.4444444444, places=8)
        self.assertAlmostEqual(preview.charge_allocations[0].energy_added_kwh, 0.40)
        self.assertEqual(preview.export_kw, 0)
        self.assertEqual(preview.export_kwh, 0)
        self.assertTrue(preview.service_feasible)

        entry = sim.commit(preview)
        self.assertAlmostEqual(sim.packs["A"].energy_kwh, 0.60)
        self.assertEqual(entry.import_kw, preview.import_kw)
        self.assertEqual(entry.export_kw, 0)

    def test_section_five_round_trip_arithmetic(self) -> None:
        def round_trip(sell_price: float) -> tuple[float, float, float]:
            charging = Simulation(
                packs=(Pack("P", "X", 0.0, 0.0, 3.24,
                            max_charge_kw=4.0, eta_charge=0.90,
                            max_energy_kwh=0.90),),
                reservations=(),
                site_import_kw=4.0,
                site_export_kw=0.0,
                buy_price_brl_per_kwh=0.35,
                sell_price_brl_per_kwh=sell_price,
            )
            charge_entry = charging.commit(charging.preview(charge=True))
            selling = Simulation(
                packs=(charging.packs["P"],),
                reservations=(),
                site_export_kw=3.24,
                sell_price_brl_per_kwh=sell_price,
                buy_price_brl_per_kwh=0.35,
            )
            sale_entry = selling.commit(selling.preview())
            self.assertAlmostEqual(charge_entry.import_kwh, 1.00)
            self.assertAlmostEqual(charge_entry.charge_allocations[0].energy_added_kwh, 0.90)
            self.assertEqual(charge_entry.export_kwh, 0)
            self.assertAlmostEqual(sale_entry.export_kwh, 0.81)
            self.assertAlmostEqual(sale_entry.allocations[0].energy_removed_kwh, 0.90)
            self.assertEqual(sale_entry.import_kwh, 0)
            return charge_entry.margin_brl, sale_entry.margin_brl, (
                charge_entry.margin_brl + sale_entry.margin_brl
            )

        charge_margin, sale_margin, total = round_trip(1.20)
        self.assertAlmostEqual(charge_margin, -0.404)
        self.assertAlmostEqual(sale_margin, 0.918)
        self.assertAlmostEqual(total, 0.514)

        _, _, low_price_total = round_trip(0.50)
        self.assertAlmostEqual(low_price_total, -0.053)


if __name__ == "__main__":
    unittest.main()
