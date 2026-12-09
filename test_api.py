from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from api import create_app


class ApiContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "runs.sqlite3"
        self.client = TestClient(create_app(self.db_path), client=("127.0.0.1", 50000))
        self.client.__enter__()

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)
        self.temp_dir.cleanup()

    def create_run(self) -> str:
        response = self.client.post(
            "/v1/runs", json={"scenario_id": "appendix-a", "version": "2.0"}
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["run_id"]

    def test_health_scenario_and_run_contract(self) -> None:
        self.assertEqual(self.client.get("/healthz").json(), {"status": "ok"})
        self.assertEqual(self.client.get("/readyz").json(), {"status": "ready"})
        scenario = self.client.get("/v1/scenarios").json()["items"][0]
        self.assertEqual((scenario["id"], scenario["version"]), ("appendix-a", "2.0"))
        self.assertEqual(scenario["replay_intervals"], 96)
        self.assertEqual(scenario["interval_minutes"], 15)
        self.assertEqual(scenario["mpc_horizon_intervals"], 32)
        self.assertEqual(
            scenario["mpc_tariff_profile"]["version"], "appendix-a-variant-synthetic-v2"
        )
        self.assertEqual(len(scenario["mpc_tariff_profile"]["buy_prices_brl_per_kwh"]), 127)

        run_id = self.create_run()
        snapshot = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(snapshot["snapshot_version"], 0)
        self.assertEqual(snapshot["status"], "open")
        self.assertEqual(snapshot["mode"], "baseline")
        self.assertEqual(snapshot["strategy"], "deterministic-baseline")
        self.assertEqual(len(snapshot["packs"]), 3)
        self.assertNotIn("credentials", snapshot)

    def test_concurrent_step_retry_is_idempotent_and_next_interval_can_commit(self) -> None:
        run_id = self.create_run()
        request = {"expected_version": 0, "idempotency_key": "step-1"}
        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(
                lambda _: self.client.post(f"/v1/runs/{run_id}/step", json=request), range(4)
            ))

        self.assertTrue(all(response.status_code == 200 for response in responses))
        first = responses[0].json()
        self.assertTrue(all(response.json() == first for response in responses))
        self.assertAlmostEqual(first["metrics"]["export_kwh"], 0.75)
        self.assertAlmostEqual(first["metrics"]["margin_brl"], 0.10)
        self.assertEqual(first["snapshot_version"], 1)
        self.assertEqual(first["cursor"], 1)
        self.assertEqual(first["status"], "running")
        self.assertEqual(first["virtual_time"], "2026-01-01T17:15:00Z")
        first_state = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(len(first_state["ledger"]), 1)
        self.assertEqual(first_state["ledger"][0]["cursor"], 0)
        self.assertEqual(first_state["ledger"][0]["virtual_time"], "2026-01-01T17:00:00Z")
        self.assertEqual(first_state["ledger"][0]["sell_price_brl_per_kwh"], 0.20)
        step_trace = self.client.get(f"/v1/runs/{run_id}/trace").json()["items"][-1]["details"]
        self.assertEqual(step_trace["virtual_time"], first_state["ledger"][0]["virtual_time"])
        self.assertEqual(step_trace["buy_price_brl_per_kwh"], 0.35)
        self.assertEqual(step_trace["sell_price_brl_per_kwh"], 0.20)
        self.assertEqual(step_trace["tariff_profile_version"], "appendix-a-variant-synthetic-v2")

        changed_request = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 1, "idempotency_key": "step-1",
        })
        self.assertEqual(changed_request.status_code, 409)
        self.assertEqual(changed_request.json()["code"], "idempotency_conflict")

        second_key = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 1, "idempotency_key": "step-2",
        })
        self.assertEqual(second_key.status_code, 200, second_key.text)
        self.assertEqual(second_key.json()["cursor"], 2)
        self.assertEqual(len(self.client.get(f"/v1/runs/{run_id}").json()["ledger"]), 2)

    def test_replay_ends_after_96_steps_and_ledger_hash_repeats(self) -> None:
        hashes = []
        final_run = ""
        for replay in range(2):
            run_id = self.create_run()
            final_run = run_id
            for cursor in range(96):
                step = self.client.post(f"/v1/runs/{run_id}/step", json={
                    "expected_version": cursor,
                    "idempotency_key": f"replay-{replay}-step-{cursor}",
                })
                self.assertEqual(step.status_code, 200, step.text)
                self.assertEqual(step.json()["cursor"], cursor + 1)
            snapshot = self.client.get(f"/v1/runs/{run_id}").json()
            self.assertEqual(snapshot["status"], "completed")
            self.assertEqual(snapshot["cursor"], 96)
            self.assertEqual(snapshot["virtual_time"], "2026-01-02T17:00:00Z")
            self.assertEqual(len(snapshot["ledger"]), 96)
            self.assertEqual(snapshot["ledger"][-1]["cursor"], 95)
            self.assertEqual(snapshot["ledger"][-1]["virtual_time"], "2026-01-02T16:45:00Z")
            canonical = json.dumps(snapshot["ledger"], sort_keys=True, separators=(",", ":"))
            hashes.append(hashlib.sha256(canonical.encode()).hexdigest())
        self.assertEqual(hashes[0], hashes[1])

        completed = self.client.get(f"/v1/runs/{final_run}").json()
        rejected = self.client.post(f"/v1/runs/{final_run}/step", json={
            "expected_version": 96, "idempotency_key": "beyond-replay",
        })
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(rejected.json()["code"], "already_committed")
        after = self.client.get(f"/v1/runs/{final_run}").json()
        for key in ("packs", "ledger", "cursor", "virtual_time", "snapshot_version"):
            self.assertEqual(after[key], completed[key])
        report_response = self.client.get(f"/v1/runs/{final_run}/report")
        self.assertEqual(report_response.status_code, 200)
        report = report_response.json()
        self.assertEqual(report["cursor"], 96)
        self.assertEqual(report["units"], {"energy": "kWh", "power": "kW", "margin": "BRL"})
        self.assertEqual(report["trace_id"], final_run)
        self.assertEqual(len(report["trace"]), 97)

    def test_mpc_first_action_replans_and_events_invalidate_candidates(self) -> None:
        run_id = self.create_run()
        invalid_profile = self.client.post(
            f"/v1/runs/{run_id}/plan",
            json={"known_sell_prices_brl_per_kwh": [0.01] * 32},
        )
        self.assertEqual(invalid_profile.status_code, 422)

        first_plan = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(first_plan.status_code, 201, first_plan.text)
        first_candidate = first_plan.json()
        self.assertEqual(first_candidate["strategy"], "deterministic-mpc")
        self.assertEqual(first_candidate["cursor"], 0)
        self.assertEqual(first_candidate["virtual_time"], "2026-01-01T17:00:00Z")
        self.assertGreater(first_candidate["plan"]["action"]["import_kw"], 0.0)
        self.assertEqual(first_candidate["plan"]["action"]["export_kw"], 0.0)

        first_step = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 0,
            "idempotency_key": "mpc-step-1",
            "candidate_id": first_candidate["candidate_id"],
        })
        self.assertEqual(first_step.status_code, 200, first_step.text)
        self.assertEqual(first_step.json()["ledger_entry"]["mode"], "charge")
        after_step = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual((after_step["cursor"], after_step["snapshot_version"]), (1, 1))
        self.assertEqual(after_step["status"], "running")
        self.assertEqual(after_step["ledger"][0]["virtual_time"], "2026-01-01T17:00:00Z")

        second_plan = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(second_plan.status_code, 201, second_plan.text)
        self.assertEqual(second_plan.json()["snapshot_version"], 1)
        self.assertEqual(second_plan.json()["cursor"], 1)
        self.assertEqual(second_plan.json()["virtual_time"], "2026-01-01T17:15:00Z")
        self.assertNotEqual(second_plan.json()["input_hash"], first_candidate["input_hash"])

        event = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "pack.availability_changed",
            "expected_version": 1,
            "idempotency_key": "mpc-event-after-step",
            "pack_id": "C",
            "available": False,
        })
        self.assertEqual(event.status_code, 200, event.text)
        after_event = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(after_event["cursor"], 1)
        self.assertEqual(after_event["virtual_time"], after_step["virtual_time"])
        self.assertEqual(after_event["snapshot_version"], 2)

        stale = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 2,
            "idempotency_key": "mpc-stale-step",
            "candidate_id": second_plan.json()["candidate_id"],
        })
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["code"], "stale_candidate")
        unchanged = self.client.get(f"/v1/runs/{run_id}").json()
        for key in ("packs", "ledger", "cursor", "virtual_time", "snapshot_version"):
            self.assertEqual(unchanged[key], after_event[key])

        current_plan = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(current_plan.status_code, 201, current_plan.text)
        self.assertEqual(current_plan.json()["snapshot_version"], 2)
        self.assertNotEqual(current_plan.json()["input_hash"], second_plan.json()["input_hash"])
        committed = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 2,
            "idempotency_key": "mpc-step-2",
            "candidate_id": current_plan.json()["candidate_id"],
        })
        self.assertEqual(committed.status_code, 200, committed.text)
        self.assertEqual(committed.json()["cursor"], 2)
        self.assertEqual(committed.json()["status"], "running")
        self.assertEqual(len(self.client.get(f"/v1/runs/{run_id}").json()["ledger"]), 2)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["strategy"], "deterministic-mpc")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}/report").json()["strategy"],
                         "deterministic-mpc")

        baseline_run = self.create_run()
        baseline_event = {
            "type": "reservation.created",
            "expected_version": 0,
            "idempotency_key": "baseline-event-1",
            "reservation_id": "swap-b",
            "family": "X",
            "due_at": "17:15",
            "min_energy_kwh": 4.25,
        }
        self.assertEqual(
            self.client.post(f"/v1/runs/{baseline_run}/events", json=baseline_event).status_code,
            200,
        )
        baseline = self.client.post(f"/v1/runs/{baseline_run}/step", json={
            "expected_version": 1, "idempotency_key": "baseline-current-step",
        })
        self.assertEqual(baseline.status_code, 200, baseline.text)
        self.assertEqual(baseline.json()["strategy"], "deterministic-baseline")
        self.assertAlmostEqual(baseline.json()["ledger_entry"]["export_kwh"], 0.25)
        self.assertEqual(self.client.get(f"/v1/runs/{baseline_run}").json()["mode"], "baseline")
        self.assertEqual(self.client.get(f"/v1/runs/{baseline_run}/report").json()["strategy"],
                         "deterministic-baseline")

    def test_mpc_candidate_json_is_revalidated_before_commit(self) -> None:
        run_id = self.create_run()
        planned = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(planned.status_code, 201, planned.text)
        candidate_id = planned.json()["candidate_id"]
        payload = planned.json()["plan"]
        payload["action"]["packs"][0]["discharge_kw"] = 0.1
        payload["action"]["export_kw"] = 0.1
        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute(
                "UPDATE candidates SET candidate_json = ? WHERE candidate_id = ?",
                (json.dumps(payload), candidate_id),
            )
            connection.commit()
        finally:
            connection.close()

        rejected = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 0,
            "idempotency_key": "tampered-candidate",
            "candidate_id": candidate_id,
        })
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(rejected.json()["code"], "invalid_candidate")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["ledger"], [])

    def test_mpc_rejects_reservation_deadline_before_first_interval(self) -> None:
        run_id = self.create_run()
        event = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "reservation.created",
            "expected_version": 0,
            "idempotency_key": "early-deadline",
            "reservation_id": "swap-early",
            "family": "X",
            "due_at": "17:10",
            "min_energy_kwh": 4.25,
        })
        self.assertEqual(event.status_code, 200, event.text)
        plan = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(plan.status_code, 409)
        self.assertEqual(plan.json()["code"], "mpc_input_invalid")

    def test_events_advance_version_and_reject_stale_step(self) -> None:
        run_id = self.create_run()
        isolated_run_id = self.create_run()
        event = {
            "type": "reservation.created",
            "expected_version": 0,
            "idempotency_key": "event-1",
            "reservation_id": "swap-b",
            "family": "X",
            "due_at": "17:15",
            "min_energy_kwh": 4.25,
        }
        accepted = self.client.post(f"/v1/runs/{run_id}/events", json=event)
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(accepted.json()["snapshot_version"], 1)
        after_event = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(after_event["cursor"], 0)
        self.assertEqual(after_event["virtual_time"], "2026-01-01T17:00:00Z")
        self.assertEqual(self.client.get(f"/v1/runs/{isolated_run_id}").json()["snapshot_version"], 0)

        stale = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 0, "idempotency_key": "stale-step",
        })
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["code"], "version_conflict")
        unchanged = self.client.get(f"/v1/runs/{run_id}").json()
        for key in ("packs", "ledger", "cursor", "virtual_time", "snapshot_version"):
            self.assertEqual(unchanged[key], after_event[key])

        committed = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 1, "idempotency_key": "current-step",
        })
        self.assertEqual(committed.status_code, 200, committed.text)
        self.assertAlmostEqual(committed.json()["metrics"]["export_kwh"], 0.25)

    def test_validation_rejects_free_text_commands_and_missing_idempotency(self) -> None:
        run_id = self.create_run()
        before = self.client.get(f"/v1/runs/{run_id}").json()
        invalid = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "optimize",
            "command": "sell as much as possible",
            "expected_version": 0,
            "idempotency_key": "bad-event",
        })
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["code"], "invalid_request")
        after = self.client.get(f"/v1/runs/{run_id}").json()
        for key in ("packs", "ledger", "cursor", "virtual_time", "snapshot_version"):
            self.assertEqual(after[key], before[key])

        missing_key = self.client.post(f"/v1/runs/{run_id}/step", json={"expected_version": 0})
        self.assertEqual(missing_key.status_code, 422)

        string_boolean = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "pack.availability_changed",
            "expected_version": 0,
            "idempotency_key": "bad-type",
            "pack_id": "C",
            "available": "false",
        })
        self.assertEqual(string_boolean.status_code, 422)

    def test_run_state_and_trace_recover_after_app_restart(self) -> None:
        run_id = self.create_run()
        event = {
            "type": "pack.availability_changed",
            "expected_version": 0,
            "idempotency_key": "event-pack",
            "pack_id": "C",
            "available": False,
        }
        accepted = self.client.post(f"/v1/runs/{run_id}/events", json=event)
        accepted.raise_for_status()
        self.client.__exit__(None, None, None)

        self.client = TestClient(create_app(self.db_path), client=("127.0.0.1", 50000))
        self.client.__enter__()
        snapshot = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(snapshot["snapshot_version"], 1)
        self.assertEqual(snapshot["cursor"], 0)
        self.assertEqual(snapshot["virtual_time"], "2026-01-01T17:00:00Z")
        self.assertFalse(next(pack for pack in snapshot["packs"] if pack["id"] == "C")["available"])
        self.assertEqual(
            self.client.post(f"/v1/runs/{run_id}/events", json=event).json(), accepted.json()
        )
        trace = self.client.get(f"/v1/runs/{run_id}/trace?after=1").json()
        self.assertEqual([item["seq"] for item in trace["items"]], [2])
        self.assertEqual(trace["items"][0]["details"]["payload"], {"pack_id": "C", "available": False})

        step_request = {"expected_version": 1, "idempotency_key": "step-after-restart"}
        committed = self.client.post(f"/v1/runs/{run_id}/step", json=step_request)
        self.assertEqual(committed.status_code, 200, committed.text)
        self.assertAlmostEqual(committed.json()["metrics"]["export_kwh"], 0.5)
        self.assertEqual(
            [item["pack_id"] for item in committed.json()["ledger_entry"]["allocations"]], ["B"]
        )

        self.client.__exit__(None, None, None)
        self.client = TestClient(create_app(self.db_path), client=("127.0.0.1", 50000))
        self.client.__enter__()
        recovered = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(recovered["cursor"], 1)
        self.assertEqual(recovered["virtual_time"], "2026-01-01T17:15:00Z")
        self.assertEqual(len(recovered["ledger"]), 1)
        self.assertEqual(recovered["ledger"][0]["virtual_time"], "2026-01-01T17:00:00Z")
        self.assertEqual(
            self.client.post(f"/v1/runs/{run_id}/step", json=step_request).json(), committed.json()
        )
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["cursor"], 1)

        report = self.client.get(f"/v1/runs/{run_id}/report").json()
        self.assertEqual(report["trace_id"], run_id)
        self.assertEqual(report["units"]["energy"], "kWh")
        self.assertEqual([item["seq"] for item in report["trace"]], [1, 2, 3])

    def test_api_rejects_non_loopback_clients(self) -> None:
        remote = TestClient(create_app(self.db_path), client=("192.0.2.10", 50000))
        with remote:
            response = remote.get("/healthz")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "loopback_only")

    def test_cors_allows_only_local_web_origins_without_credentials(self) -> None:
        origin = "http://127.0.0.1:5173"
        preflight = self.client.options("/v1/runs", headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        })
        self.assertEqual(preflight.status_code, 200, preflight.text)
        self.assertEqual(preflight.headers["access-control-allow-origin"], origin)
        self.assertNotIn("access-control-allow-credentials", preflight.headers)

        public = self.client.get("/v1/scenarios", headers={"Origin": "https://example.com"})
        self.assertNotIn("access-control-allow-origin", public.headers)


if __name__ == "__main__":
    unittest.main()
