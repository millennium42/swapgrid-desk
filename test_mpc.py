import unittest
import math
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import mpc

from mpc import (
    FirmReservation,
    InvalidPlan,
    MPCInput,
    PlanningError,
    SOLVER_TIME_LIMIT_MS,
    SOLVER_TIME_LIMIT_SECONDS,
    StalePlan,
    plan_mpc_candidate_set,
    plan_mpc,
    validate_plan,
)
from scenarios import APPENDIX_A_MPC_PROFILE, appendix_a
from simulation import Pack


def round_trip_input(version: int = 4) -> MPCInput:
    return MPCInput(
        version=version,
        packs=(Pack(
            "P", "X", 0.0, 0.0, 3.24, eta_discharge=0.90,
            max_charge_kw=4.0, eta_charge=0.90, max_energy_kwh=0.90,
        ),),
        reservations=(),
        site_import_kw=4.0,
        site_export_kw=3.24,
        known_buy_prices_brl_per_kwh=(0.35, 10.0) + (10.0,) * 30,
        known_sell_prices_brl_per_kwh=(0.0, 1.20) + (0.0,) * 30,
        wear_brl_per_dc_kwh=0.06,
    )


class MPCTest(unittest.TestCase):
    def test_candidate_set_contains_only_distinct_first_actions_for_one_input(self) -> None:
        data = round_trip_input()
        result = plan_mpc_candidate_set(data)

        self.assertEqual(
            [item.criterion_id for item in result.candidates],
            ["SERVICE_CONSERVATIVE", "ADJUSTED_MARGIN"],
        )
        self.assertNotEqual(result.candidates[0].plan.action,
                            result.candidates[1].plan.action)
        self.assertEqual(
            {item.plan.input_hash for item in result.candidates},
            {plan_mpc(data).input_hash},
        )
        for item in result.candidates:
            validate_plan(data, item.plan)
        self.assertEqual(
            [(item.criterion_id, item.reason_code) for item in result.omissions],
            [("OBSERVED_TARIFF_STRESS", "NO_STRESS_INPUTS")],
        )

    def test_candidate_set_keeps_best_service_and_explains_collapsed_objective(self) -> None:
        data = MPCInput(
            version=1,
            packs=(Pack("A", "X", 0.20, 0.10, 2.0, max_charge_kw=2.0,
                        eta_charge=0.90, max_energy_kwh=0.60),),
            reservations=(FirmReservation("swap-a", "X", "A", 1, 0.60),),
            site_import_kw=2.0,
            site_export_kw=2.0,
            known_buy_prices_brl_per_kwh=(1.60,) * 32,
            known_sell_prices_brl_per_kwh=(1.20,) * 32,
        )
        result = plan_mpc_candidate_set(data)

        self.assertEqual([item.criterion_id for item in result.candidates],
                         ["SERVICE_CONSERVATIVE"])
        self.assertTrue(result.candidates[0].plan.reservations[0].feasible)
        self.assertAlmostEqual(result.candidates[0].plan.action.import_kw,
                               1.7777777778, places=7)
        self.assertIn(("ADJUSTED_MARGIN", "DUPLICATE_FIRST_ACTION"), [
            (item.criterion_id, item.reason_code) for item in result.omissions
        ])
        for item in result.candidates:
            validate_plan(data, item.plan)

    def test_mpc_rejects_unknown_objective_criterion(self) -> None:
        with self.assertRaisesRegex(ValueError, "supported deterministic"):
            plan_mpc(round_trip_input(), "UNSUPPORTED_STRESS")

    def test_round_trip_objective_and_hold_comparison(self) -> None:
        data = round_trip_input()
        plan = plan_mpc(data)
        validate_plan(data, plan)

        self.assertAlmostEqual(plan.action.import_kw, 4.0)
        self.assertEqual(plan.action.export_kw, 0.0)
        self.assertAlmostEqual(plan.action.packs[0].charge_kw, 4.0)
        self.assertEqual(plan.action.packs[0].discharge_kw, 0.0)
        self.assertAlmostEqual(plan.horizon_economics.purchase_cost_brl, 0.350)
        self.assertAlmostEqual(plan.horizon_economics.sale_revenue_brl, 0.972)
        self.assertAlmostEqual(plan.horizon_economics.export_fees_brl, 0.0)
        self.assertAlmostEqual(plan.horizon_economics.synthetic_wear_brl, 0.108)
        self.assertAlmostEqual(plan.horizon_economics.net_margin_brl, 0.514)
        self.assertEqual(plan.action_economics.net_margin_brl, -0.404)
        self.assertEqual(plan.hold_reserves_feasible, True)
        self.assertGreater(plan.horizon_economics.net_margin_brl, 0.0)  # HOLD margin is R$0.
        self.assertEqual(plan.solver, "scipy.optimize.milp / HiGHS")
        self.assertEqual(plan.solver_message, "HiGHS optimal status verified.")
        self.assertEqual(plan.solver_status, "OPTIMAL")
        self.assertEqual(plan.solver_time_limit_ms, SOLVER_TIME_LIMIT_MS)
        self.assertTrue(plan.solver_solve_elapsed_ms)
        self.assertRegex(plan.scipy_version, r"^\d+\.\d+")
        self.assertRegex(plan.highs_version, r"^\d+\.\d+\.\d+$")
        low_sell = replace(
            data, known_sell_prices_brl_per_kwh=(0.0, 0.50) + (0.0,) * 30
        )
        rejected = plan_mpc(low_sell)
        self.assertAlmostEqual(rejected.horizon_economics.net_margin_brl, 0.0)
        self.assertEqual(rejected.action.import_kw, 0.0)
        self.assertEqual(rejected.action.export_kw, 0.0)

    def test_milp_uses_two_second_limit_and_records_elapsed_time(self) -> None:
        options_seen = {}
        original_milp = mpc.milp

        def capture_options(*args, **kwargs):
            options_seen.update(kwargs.get("options", {}))
            return original_milp(*args, **kwargs)

        with patch("mpc.milp", side_effect=capture_options):
            plan = plan_mpc(round_trip_input())

        self.assertEqual(options_seen, {
            "disp": False,
            "time_limit": SOLVER_TIME_LIMIT_SECONDS,
        })
        self.assertEqual(plan.solver_status, "OPTIMAL")
        self.assertEqual(plan.solver_time_limit_ms, 2000)
        self.assertEqual(len(plan.solver_solve_elapsed_ms), 1)
        self.assertGreaterEqual(plan.solver_solve_elapsed_ms[0], 0)

    def test_nonoptimal_result_with_filled_x_is_rejected_without_solver_text(self) -> None:
        result = SimpleNamespace(
            success=False,
            status=1,
            x=[0.0],
            fun=0.0,
            message="TIMEOUT private solver diagnostic",
        )
        with patch("mpc.milp", return_value=result) as solve:
            with self.assertRaises(PlanningError) as raised:
                plan_mpc(round_trip_input())

        self.assertEqual(solve.call_args.kwargs["options"]["time_limit"], 2.0)
        self.assertEqual(raised.exception.code, "solver_budget_exceeded")
        self.assertEqual(raised.exception.solver_status, "TIME_LIMIT")
        self.assertEqual(raised.exception.time_limit_ms, 2000)
        self.assertGreaterEqual(raised.exception.elapsed_ms, 0)
        self.assertNotIn("private solver diagnostic", str(raised.exception))

    def test_non_success_status_zero_is_not_reported_as_optimal(self) -> None:
        def non_success_result(*args, **kwargs):
            variable_count = len(kwargs["bounds"].lb)
            return SimpleNamespace(
                success=False,
                status=0,
                x=[0.0] * variable_count,
                fun=0.0,
                message="PRIVATE_SOLVER_DIAGNOSTIC",
            )

        with patch("mpc.milp", side_effect=non_success_result):
            with self.assertRaises(PlanningError) as raised:
                plan_mpc(round_trip_input())

        self.assertEqual(raised.exception.solver_status, "NON_OPTIMAL")
        self.assertEqual(raised.exception.code, "planner_unavailable")

    def test_wall_clock_overrun_rejects_even_an_optimal_result(self) -> None:
        def optimal_result(*args, **kwargs):
            variable_count = len(kwargs["bounds"].lb)
            return SimpleNamespace(
                success=True,
                status=0,
                x=[0.0] * variable_count,
                fun=0.0,
                message="PRIVATE_SOLVER_DIAGNOSTIC",
            )

        with (
            patch("mpc.milp", side_effect=optimal_result),
            patch("mpc.perf_counter", side_effect=[10.0, 12.001]),
        ):
            with self.assertRaises(PlanningError) as raised:
                plan_mpc(round_trip_input())

        self.assertEqual(raised.exception.solver_status, "TIME_LIMIT")
        self.assertEqual(raised.exception.code, "solver_budget_exceeded")
        self.assertEqual(raised.exception.elapsed_ms, 2001)

    def test_variant_profile_covers_s01_profitable_buy_and_s02_hold(self) -> None:
        profile = APPENDIX_A_MPC_PROFILE
        source = round_trip_input()

        s01 = replace(
            source,
            known_buy_prices_brl_per_kwh=profile.buy_prices_brl_per_kwh[:32],
            known_sell_prices_brl_per_kwh=profile.sell_prices_brl_per_kwh[:32],
        )
        buy = plan_mpc(s01)
        self.assertGreater(buy.action.import_kw, 0.0)
        self.assertEqual(buy.action.export_kw, 0.0)
        self.assertGreater(buy.horizon_economics.net_margin_brl, 0.0)

        s02 = replace(
            source,
            known_buy_prices_brl_per_kwh=profile.buy_prices_brl_per_kwh[48:80],
            known_sell_prices_brl_per_kwh=profile.sell_prices_brl_per_kwh[48:80],
        )
        hold = plan_mpc(s02)
        self.assertEqual(hold.action.import_kw, 0.0)
        self.assertEqual(hold.action.export_kw, 0.0)

    def test_appendix_a_limits_and_reservation_map_to_mpc_input(self) -> None:
        sim = appendix_a()
        data = MPCInput(
            version=sim.version,
            packs=tuple(sim.packs.values()),
            reservations=(FirmReservation("swap-a", "X", "A", 2, 4.25),),
            site_import_kw=sim.site_import_kw,
            site_export_kw=sim.site_export_kw,
            known_buy_prices_brl_per_kwh=(sim.buy_price_brl_per_kwh,) * 32,
            known_sell_prices_brl_per_kwh=(sim.sell_price_brl_per_kwh,) * 32,
            export_fee_brl_per_kwh=sim.export_fee_brl_per_kwh,
            wear_brl_per_dc_kwh=sim.wear_brl_per_dc_kwh,
        )
        plan = plan_mpc(data)
        self.assertTrue(plan.reservations[0].feasible)
        self.assertEqual(plan.action.import_kw, 0.0)
        self.assertEqual(plan.action.export_kw, 0.0)

    def test_firm_reserve_is_met_or_reported_infeasible(self) -> None:
        base = MPCInput(
            version=1,
            packs=(Pack("A", "X", 0.20, 0.10, 2.0, max_charge_kw=2.0,
                        eta_charge=0.90, max_energy_kwh=0.60),),
            reservations=(FirmReservation("swap-a", "X", "A", 1, 0.60),),
            site_import_kw=2.0,
            site_export_kw=2.0,
            known_buy_prices_brl_per_kwh=(1.60,) * 32,
            known_sell_prices_brl_per_kwh=(1.20,) * 32,
        )
        feasible = plan_mpc(base)
        self.assertTrue(feasible.reservations[0].feasible)
        self.assertAlmostEqual(feasible.reservations[0].energy_at_deadline_kwh, 0.60)
        self.assertAlmostEqual(feasible.action.import_kw, 1.7777777778, places=7)
        self.assertEqual(feasible.action.export_kw, 0.0)
        broken_reserve = replace(
            feasible,
            action=replace(
                feasible.action,
                packs=(replace(feasible.action.packs[0], charge_kw=0.0),),
                import_kw=0.0,
            ),
        )
        with self.assertRaisesRegex(InvalidPlan, "first action does not match reserve"):
            validate_plan(base, broken_reserve)

        impossible_input = replace(
            base, reservations=(FirmReservation("swap-a", "X", "A", 1, 0.70),)
        )
        impossible = plan_mpc(impossible_input)
        self.assertFalse(impossible.reservations[0].feasible)
        self.assertAlmostEqual(impossible.reservations[0].energy_at_deadline_kwh, 0.60)
        self.assertAlmostEqual(impossible.reservations[0].shortfall_kwh, 0.10)
        validate_plan(impossible_input, impossible)

    def test_plan_rejects_stale_snapshot_and_simultaneous_pack_modes(self) -> None:
        data = round_trip_input()
        plan = plan_mpc(data)

        with self.assertRaises(StalePlan):
            validate_plan(replace(data, version=data.version + 1), plan)
        changed_price = replace(
            data, known_buy_prices_brl_per_kwh=(0.36, 10.0) + (10.0,) * 30
        )
        with self.assertRaises(StalePlan):
            validate_plan(changed_price, plan)

        over_pack_limit = replace(
            plan,
            action=replace(
                plan.action,
                packs=(replace(plan.action.packs[0], charge_kw=4.1),),
                import_kw=4.1,
            ),
        )
        with self.assertRaisesRegex(InvalidPlan, "pack power"):
            validate_plan(data, over_pack_limit)

        mixed = replace(plan.action.packs[0], discharge_kw=0.2)
        invalid_plan = replace(
            plan,
            action=replace(plan.action, packs=(mixed,), export_kw=0.2),
        )
        with self.assertRaisesRegex(InvalidPlan, "cannot charge and discharge"):
            validate_plan(data, invalid_plan)

    def test_site_limits_and_site_exclusivity_are_checked(self) -> None:
        import_limited = replace(round_trip_input(), site_import_kw=2.0)
        charge_plan = plan_mpc(import_limited)
        self.assertAlmostEqual(charge_plan.action.import_kw, 2.0)
        self.assertLessEqual(charge_plan.action.packs[0].charge_kw,
                             import_limited.packs[0].max_charge_kw)
        excessive_import = replace(
            charge_plan,
            action=replace(
                charge_plan.action,
                packs=(replace(charge_plan.action.packs[0], charge_kw=2.5),),
                import_kw=2.5,
            ),
        )
        with self.assertRaisesRegex(InvalidPlan, "site power limit"):
            validate_plan(import_limited, excessive_import)

        export_input = MPCInput(
            version=1,
            packs=(Pack("P", "X", 0.90, 0.0, 3.24, max_charge_kw=4.0,
                        eta_charge=0.90, max_energy_kwh=0.90),),
            reservations=(),
            site_import_kw=4.0,
            site_export_kw=2.0,
            known_buy_prices_brl_per_kwh=(0.35, 0.35) + (10.0,) * 30,
            known_sell_prices_brl_per_kwh=(1.20,) + (0.0,) * 31,
        )
        sale_plan = plan_mpc(export_input)
        self.assertAlmostEqual(sale_plan.action.export_kw, 2.0)
        excessive_export = replace(
            sale_plan,
            action=replace(
                sale_plan.action,
                packs=(replace(sale_plan.action.packs[0], discharge_kw=2.5),),
                export_kw=2.5,
            ),
        )
        with self.assertRaisesRegex(InvalidPlan, "site power limit"):
            validate_plan(export_input, excessive_export)

        second_pack = Pack("Q", "Y", 0.90, 0.0, 3.24, max_charge_kw=4.0,
                           eta_charge=0.90, max_energy_kwh=1.80)
        base = round_trip_input()
        two_pack_input = replace(base, packs=(base.packs[0], second_pack))
        two_pack_plan = plan_mpc(two_pack_input)
        mixed_site_action = replace(
            two_pack_plan.action,
            packs=(two_pack_plan.action.packs[0],
                   replace(two_pack_plan.action.packs[1], discharge_kw=0.2)),
            export_kw=0.2,
        )
        with self.assertRaisesRegex(InvalidPlan, "site cannot import and export"):
            validate_plan(two_pack_input, replace(two_pack_plan, action=mixed_site_action))

    def test_known_tariff_vector_must_cover_the_supported_horizon(self) -> None:
        with self.assertRaisesRegex(ValueError, "exactly 32"):
            replace(round_trip_input(), known_sell_prices_brl_per_kwh=(1.20,) * 31)

    def test_zero_and_negative_tariffs_are_finite_and_use_signed_objective(self) -> None:
        source = round_trip_input()
        negative_buy = replace(
            source,
            known_buy_prices_brl_per_kwh=(-0.50,) * 32,
            known_sell_prices_brl_per_kwh=(-0.25,) * 32,
        )
        plan = plan_mpc(negative_buy)
        validate_plan(negative_buy, plan)

        self.assertGreater(plan.action.import_kw, 0)
        self.assertEqual(plan.action.export_kw, 0)
        self.assertLess(plan.action_economics.purchase_cost_brl, 0)
        self.assertAlmostEqual(plan.action_economics.purchase_cost_brl, -0.50)
        self.assertGreater(plan.action_economics.net_margin_brl, 0)
        self.assertTrue(math.isfinite(plan.horizon_economics.net_margin_brl))
        self.assertFalse(any(
            item.charge_kw > 0 and item.discharge_kw > 0
            for item in plan.action.packs
        ))
        self.assertFalse(plan.action.import_kw > 0 and plan.action.export_kw > 0)

        zero_prices = replace(
            source,
            known_buy_prices_brl_per_kwh=(0.0,) * 32,
            known_sell_prices_brl_per_kwh=(0.0,) * 32,
        )
        zero_plan = plan_mpc(zero_prices)
        self.assertEqual(zero_plan.action.import_kw, 0)
        self.assertEqual(zero_plan.action.export_kw, 0)
        self.assertEqual(zero_plan.action_economics.net_margin_brl, 0)

        full_pack = replace(source.packs[0], energy_kwh=0.90)
        negative_sale = replace(
            source,
            packs=(full_pack,),
            known_buy_prices_brl_per_kwh=(0.0,) * 32,
            known_sell_prices_brl_per_kwh=(-0.25,) * 32,
        )
        sale_plan = plan_mpc(negative_sale)
        self.assertEqual(sale_plan.action.export_kw, 0)
        self.assertEqual(sale_plan.action.import_kw, 0)

        with self.assertRaisesRegex(ValueError, "finite"):
            replace(
                source,
                known_buy_prices_brl_per_kwh=(float("inf"),) + (0.0,) * 31,
            )
        with self.assertRaisesRegex(ValueError, "non-negative"):
            replace(source, wear_brl_per_dc_kwh=-0.01)


if __name__ == "__main__":
    unittest.main()
