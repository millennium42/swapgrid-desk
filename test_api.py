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
        self.assertEqual(
            scenario["mpc_tariff_profile"]["version"], "appendix-a-flat-synthetic-v1"
        )

        run_id = self.create_run()
        snapshot = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(snapshot["snapshot_version"], 0)
        self.assertEqual(snapshot["status"], "open")
        self.assertEqual(snapshot["mode"], "baseline")
        self.assertEqual(snapshot["strategy"], "deterministic-baseline")
        self.assertEqual(len(snapshot["packs"]), 3)
        self.assertNotIn("credentials", snapshot)

    def test_step_is_idempotent_and_only_commits_once(self) -> None:
        run_id = self.create_run()
        request = {"expected_version": 0, "idempotency_key": "step-1"}
        first = self.client.post(f"/v1/runs/{run_id}/step", json=request)
        retry = self.client.post(f"/v1/runs/{run_id}/step", json=request)

        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertEqual(retry.json(), first.json())
        self.assertAlmostEqual(first.json()["metrics"]["export_kwh"], 0.75)
        self.assertAlmostEqual(first.json()["metrics"]["margin_brl"], 0.85)
        self.assertEqual(first.json()["snapshot_version"], 1)

        changed_request = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 1, "idempotency_key": "step-1",
        })
        self.assertEqual(changed_request.status_code, 409)
        self.assertEqual(changed_request.json()["code"], "idempotency_conflict")

        second_key = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 1, "idempotency_key": "step-2",
        })
        self.assertEqual(second_key.status_code, 409)
        self.assertEqual(second_key.json()["code"], "already_committed")
        self.assertEqual(len(self.client.get(f"/v1/runs/{run_id}").json()["ledger"]), 1)

    def test_mpc_plan_invalidation_and_single_step_commit(self) -> None:
        run_id = self.create_run()
        invalid_profile = self.client.post(
            f"/v1/runs/{run_id}/plan", json={"known_sell_prices_brl_per_kwh": [0.01] * 32}
        )
        self.assertEqual(invalid_profile.status_code, 422)

        first_plan = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(first_plan.status_code, 201, first_plan.text)
        first_candidate = first_plan.json()
        self.assertEqual(first_candidate["strategy"], "deterministic-mpc")
        self.assertEqual(first_candidate["snapshot_version"], 0)
        self.assertEqual(first_candidate["plan"]["action"]["export_kw"], 0.0)

        event = {
            "type": "reservation.created",
            "expected_version": 0,
            "idempotency_key": "mpc-event-1",
            "reservation_id": "swap-b",
            "family": "X",
            "due_at": "17:15",
            "min_energy_kwh": 4.25,
        }
        accepted = self.client.post(f"/v1/runs/{run_id}/events", json=event)
        self.assertEqual(accepted.status_code, 200, accepted.text)

        stale = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 1,
            "idempotency_key": "mpc-stale-step",
            "candidate_id": first_candidate["candidate_id"],
        })
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["code"], "stale_candidate")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["ledger"], [])

        current_plan = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(current_plan.status_code, 201, current_plan.text)
        self.client.__exit__(None, None, None)
        self.client = TestClient(create_app(self.db_path), client=("127.0.0.1", 50000))
        self.client.__enter__()
        committed = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 1,
            "idempotency_key": "mpc-current-step",
            "candidate_id": current_plan.json()["candidate_id"],
        })
        self.assertEqual(committed.status_code, 200, committed.text)
        retry = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 1,
            "idempotency_key": "mpc-current-step",
            "candidate_id": current_plan.json()["candidate_id"],
        })
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertEqual(retry.json(), committed.json())
        self.assertEqual(committed.json()["strategy"], "deterministic-mpc")
        self.assertEqual(committed.json()["ledger_entry"]["export_kwh"], 0.0)
        self.assertEqual(
            self.client.get(f"/v1/runs/{run_id}").json()["strategy"], "deterministic-mpc"
        )
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}/report").json()["strategy"],
                         "deterministic-mpc")

        baseline_run = self.create_run()
        baseline_event = dict(event, idempotency_key="baseline-event-1")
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
        self.assertEqual(
            self.client.get(f"/v1/runs/{baseline_run}").json()["mode"], "baseline"
        )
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
        self.assertEqual(self.client.get(f"/v1/runs/{isolated_run_id}").json()["snapshot_version"], 0)

        stale = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 0, "idempotency_key": "stale-step",
        })
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["code"], "version_conflict")

        committed = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 1, "idempotency_key": "current-step",
        })
        self.assertEqual(committed.status_code, 200, committed.text)
        self.assertAlmostEqual(committed.json()["metrics"]["export_kwh"], 0.25)

    def test_validation_rejects_free_text_commands_and_missing_idempotency(self) -> None:
        run_id = self.create_run()
        invalid = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "optimize",
            "command": "sell as much as possible",
            "expected_version": 0,
            "idempotency_key": "bad-event",
        })
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["code"], "invalid_request")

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
        self.assertFalse(next(pack for pack in snapshot["packs"] if pack["id"] == "C")["available"])
        self.assertEqual(
            self.client.post(f"/v1/runs/{run_id}/events", json=event).json(), accepted.json()
        )
        trace = self.client.get(f"/v1/runs/{run_id}/trace?after=1").json()
        self.assertEqual([item["seq"] for item in trace["items"]], [2])
        self.assertEqual(trace["items"][0]["details"]["payload"], {"pack_id": "C", "available": False})

        committed = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 1, "idempotency_key": "step-after-restart",
        })
        self.assertEqual(committed.status_code, 200, committed.text)
        self.assertAlmostEqual(committed.json()["metrics"]["export_kwh"], 0.5)
        self.assertEqual(
            [item["pack_id"] for item in committed.json()["ledger_entry"]["allocations"]], ["B"]
        )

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
