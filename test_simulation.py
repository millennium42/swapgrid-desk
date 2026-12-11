import unittest
from dataclasses import replace

from simulation import AlreadyCommitted, InvalidPreview, Pack, Reservation, Simulation, StalePreview
from scenarios import appendix_a


class AppendixATest(unittest.TestCase):
    def test_swap_fulfillment_replaces_stock_and_quarantines_return(self) -> None:
        sim = appendix_a()
        preview = sim.preview()
        energy_before = sum(pack.energy_kwh for pack in sim.packs.values())

        entry = sim.fulfill_swap("swap-a", "A", "return-swap-a", 1.5)

        self.assertEqual(entry.version, 1)
        self.assertEqual(entry.delivered_energy_kwh, 4.40)
        self.assertEqual(entry.returned_energy_kwh, 1.5)
        self.assertNotIn("A", sim.packs)
        self.assertEqual(set(sim.packs), {"B", "C", "return-swap-a"})
        self.assertEqual(sim.reservations, [])
        returned = sim.packs["return-swap-a"]
        self.assertEqual(returned.family, "X")
        self.assertFalse(returned.available)
        self.assertTrue(returned.quarantined)
        self.assertAlmostEqual(
            sum(pack.energy_kwh for pack in sim.packs.values()),
            energy_before - entry.delivered_energy_kwh + entry.returned_energy_kwh,
        )
        self.assertEqual([item.pack_id for item in sim.preview().allocations], ["B", "C"])
        self.assertEqual(sim.ledger, [])
        with self.assertRaises(StalePreview):
            sim.commit(preview)
        with self.assertRaisesRegex(ValueError, "inspection"):
            sim.set_pack_available("return-swap-a", True)
        with self.assertRaisesRegex(ValueError, "boolean"):
            sim.set_pack_available("B", "false")
        self.assertFalse(sim.packs["return-swap-a"].available)
        self.assertTrue(sim.packs["B"].available)
        self.assertEqual(sim.version, 1)

    def test_swap_rejects_wrong_family_energy_and_duplicate_return_atomically(self) -> None:
        sim = appendix_a()
        before = (dict(sim.packs), list(sim.reservations), sim.version)
        with self.assertRaisesRegex(ValueError, "compatible"):
            sim.fulfill_swap("swap-a", "C", "return-swap-a", 1.5)
        with self.assertRaisesRegex(ValueError, "distinct"):
            sim.fulfill_swap("swap-a", "A", "B", 1.5)
        self.assertEqual((sim.packs, sim.reservations, sim.version), before)

        undercharged = Simulation(
            packs=(Pack("A", "X", 4.0, 3.9, 2.0),),
            reservations=(Reservation("swap-a", "X", "17:30", 4.25, "A"),),
        )
        undercharged_before = (
            dict(undercharged.packs), list(undercharged.reservations), undercharged.version,
        )
        with self.assertRaisesRegex(ValueError, "energy"):
            undercharged.fulfill_swap("swap-a", "A", "return-swap-a", 1.5)
        self.assertEqual(
            (undercharged.packs, undercharged.reservations, undercharged.version),
            undercharged_before,
        )

    def test_swap_preserves_the_24_pack_limit_without_false_rejection(self) -> None:
        packs = (Pack("A", "X", 1.0, 0.0, 1.0),) + tuple(
            Pack(f"P-{index}", "X", 1.0, 0.0, 1.0) for index in range(1, 24)
        )
        sim = Simulation(
            packs=packs,
            reservations=(Reservation("swap-a", "X", "17:30", 1.0, "A"),),
        )
        sim.fulfill_swap("swap-a", "A", "return-swap-a", 0.5)
        self.assertEqual(len(sim.packs), 24)

    def test_swap_history_prevents_reservation_and_pack_identity_reuse(self) -> None:
        sim = appendix_a()
        sim.fulfill_swap("swap-a", "A", "return-swap-a", 1.5)
        with self.assertRaisesRegex(ValueError, "duplicate reservation"):
            sim.add_reservation(Reservation("swap-a", "X", "17:30", 4.25))
        sim.add_reservation(Reservation("swap-b", "X", "17:30", 4.0, "B"))
        before = (dict(sim.packs), list(sim.reservations), sim.version, list(sim.swap_ledger))
        with self.assertRaisesRegex(ValueError, "distinct"):
            sim.fulfill_swap("swap-b", "B", "A", 1.0)
        self.assertEqual(
            (sim.packs, sim.reservations, sim.version, sim.swap_ledger), before,
        )

    def test_runtime_site_export_limit_reduces_and_stales_preview(self) -> None:
        sim = appendix_a()
        original = sim.preview()
        self.assertEqual(original.export_kw, 3.0)

        sim.reduce_site_export_limit(1.0)
        self.assertEqual(sim.site_export_kw, 1.0)
        self.assertEqual(sim.version, 1)
        with self.assertRaises(StalePreview):
            sim.commit(original)

        for invalid in (-0.1, float("nan"), True):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                sim.reduce_site_export_limit(invalid)
        with self.assertRaisesRegex(ValueError, "cannot increase"):
            sim.reduce_site_export_limit(1.01)
        self.assertEqual(sim.site_export_kw, 1.0)
        self.assertEqual(sim.version, 1)

        replanned = sim.preview()
        self.assertLessEqual(replanned.export_kw, 1.0)
        entry = sim.commit(replanned)
        self.assertLessEqual(entry.export_kw, 1.0)
        self.assertEqual(len(sim.ledger), 1)

    def test_expired_telemetry_invalidates_preview_and_commits_zero_export(self) -> None:
        sim = appendix_a()
        old_preview = sim.preview()
        self.assertEqual(old_preview.export_kw, 3.0)

        sim.expire_telemetry()

        self.assertTrue(sim.telemetry_expired)
        self.assertEqual(sim.site_export_kw, 3.0)
        self.assertEqual(sim.effective_site_export_kw, 0.0)
        self.assertEqual(sim.version, 1)
        with self.assertRaises(StalePreview):
            sim.commit(old_preview)

        safe_preview = sim.preview()
        self.assertEqual(safe_preview.export_kw, 0.0)
        self.assertTrue(safe_preview.service_feasible)
        forged_export = replace(safe_preview, export_kw=0.01)
        with self.assertRaisesRegex(InvalidPreview, "site power limit"):
            sim.commit(forged_export, planned=True)
        entry = sim.commit(safe_preview)
        self.assertEqual(entry.export_kw, 0.0)
        self.assertTrue(entry.service_feasible)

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
        self.assertEqual({item.id: item.pack_id for item in sim.reservations},
                         {"swap-a": "A", "swap-b": "B"})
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

        next_step = Simulation(
            packs=tuple(sim.packs.values()),
            reservations=tuple(sim.reservations),
            step_hours=sim.step_hours,
            site_export_kw=sim.site_export_kw,
            sell_price_brl_per_kwh=sim.sell_price_brl_per_kwh,
            export_fee_brl_per_kwh=sim.export_fee_brl_per_kwh,
            wear_brl_per_dc_kwh=sim.wear_brl_per_dc_kwh,
            site_import_kw=sim.site_import_kw,
            buy_price_brl_per_kwh=sim.buy_price_brl_per_kwh,
        )
        next_step.set_pack_available("C", False)
        safe = next_step.preview()
        self.assertEqual(safe.export_kw, 0)
        self.assertEqual(safe.export_kwh, 0)
        self.assertEqual(safe.allocations, ())
        self.assertTrue(safe.service_feasible)
        safe_entry = next_step.commit(safe)
        self.assertEqual(safe_entry.export_kwh, 0)
        self.assertEqual({item.id: item.pack_id for item in next_step.reservations},
                         {"swap-a": "A", "swap-b": "B"})
        self.assertEqual(len(next_step.ledger), 1)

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

    def test_zero_and_negative_tariffs_keep_signed_energy_accounting(self) -> None:
        charging = Simulation(
            packs=(Pack("P", "X", 0.0, 0.0, 3.24,
                        max_charge_kw=4.0, eta_charge=0.90,
                        max_energy_kwh=0.90),),
            reservations=(),
            site_import_kw=4.0,
            site_export_kw=0.0,
            buy_price_brl_per_kwh=-0.50,
            sell_price_brl_per_kwh=-0.25,
        )
        imported = charging.preview(charge=True)
        self.assertEqual(imported.import_kwh, 1.0)
        self.assertEqual(imported.export_kwh, 0)
        self.assertAlmostEqual(imported.margin_brl, 0.446)

        selling = Simulation(
            packs=(Pack("P", "X", 0.90, 0.0, 3.24,
                        max_charge_kw=4.0, eta_charge=0.90,
                        max_energy_kwh=0.90),),
            reservations=(),
            site_export_kw=3.24,
            sell_price_brl_per_kwh=-0.50,
            buy_price_brl_per_kwh=0.0,
        )
        exported = selling.preview()
        self.assertEqual(exported.import_kwh, 0)
        self.assertAlmostEqual(exported.export_kwh, 0.81)
        self.assertAlmostEqual(exported.margin_brl, -0.459)


if __name__ == "__main__":
    unittest.main()
