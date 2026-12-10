"""Exercise readiness failure and persisted continuity across a local Compose restart."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlparse
import uuid

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from api import create_app


DEFAULT_DATABASE_URL = "postgresql://swapgrid:local-dev-password@127.0.0.1:55432/swapgrid"


def _compose(*arguments: str) -> None:
    result = subprocess.run(
        ["docker", "compose", *arguments],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Docker Compose command failed: docker compose {' '.join(arguments)}")


def main() -> None:
    database_url = (
        os.environ.get("SWAPGRID_TEST_DATABASE_URL")
        or os.environ.get("DATABASE_URL")
        or DEFAULT_DATABASE_URL
    )
    parsed = urlparse(database_url)
    if parsed.scheme not in {"postgres", "postgresql"} or parsed.hostname not in {"127.0.0.1", "localhost"}:
        raise SystemExit("This continuity check only accepts a loopback PostgreSQL URL.")
    if parsed.port != 55432 or parsed.path.strip("/") != "swapgrid":
        raise SystemExit("The check targets only the SwapGrid Compose database on port 55432.")

    client = TestClient(
        create_app(app_profile="postgres", database_url=database_url),
        client=("127.0.0.1", 50000),
    )
    client.__enter__()
    try:
        initial_readiness = client.get("/readyz")
        if initial_readiness.status_code != 200:
            raise AssertionError(f"PostgreSQL was not ready: {initial_readiness.status_code}")

        created = client.post("/v1/runs", json={
            "scenario_id": "appendix-a",
            "version": "2.0",
        })
        if created.status_code != 201:
            raise AssertionError(f"Run creation failed: {created.status_code}")
        run_id = created.json()["run_id"]

        step_key = f"r11-step-{uuid.uuid4()}"
        step_body = {"expected_version": 0, "idempotency_key": step_key}
        step_accepted = client.post(f"/v1/runs/{run_id}/step", json=step_body)
        if step_accepted.status_code != 202:
            raise AssertionError(f"Step was not accepted: {step_accepted.status_code}")
        command_id = step_accepted.json()["command_id"]
        step_command = client.get(f"/v1/runs/{run_id}/commands/{command_id}").json()
        if step_command["status"] != "applied":
            raise AssertionError("Step did not commit before the database restart.")

        event_key = f"r11-event-{uuid.uuid4()}"
        event = client.post(f"/v1/runs/{run_id}/events", json={
            "type": "reservation.created",
            "expected_version": 1,
            "idempotency_key": event_key,
            "reservation_id": "r11-swap",
            "family": "X",
            "due_at": "17:30",
            "min_energy_kwh": 4.0,
        })
        if event.status_code != 202:
            raise AssertionError(f"Event was not accepted: {event.status_code}")
        event_id = event.json()["command_id"]
        event_command = client.get(f"/v1/runs/{run_id}/commands/{event_id}").json()
        if event_command["status"] != "applied":
            raise AssertionError("Event did not commit before the database restart.")

        before_run = client.get(f"/v1/runs/{run_id}").json()
        before_trace = client.get(f"/v1/runs/{run_id}/trace").json()
        before_report = client.get(f"/v1/runs/{run_id}/report").json()
        before_receipt = step_command["receipt"]
        if before_run["cursor"] != 1 or len(before_run["ledger"]) != 1:
            raise AssertionError("The pre-restart run did not contain exactly one committed ledger step.")

        _compose("stop", "postgres")
        try:
            unavailable = client.get("/readyz")
            if unavailable.status_code != 503:
                raise AssertionError(f"Readiness during database outage was {unavailable.status_code}, expected 503.")
        finally:
            _compose("up", "-d", "--wait", "postgres")

        restored_readiness = client.get("/readyz")
        if restored_readiness.status_code != 200:
            raise AssertionError(f"PostgreSQL did not become ready after restart: {restored_readiness.status_code}")
        after_run = client.get(f"/v1/runs/{run_id}").json()
        after_trace = client.get(f"/v1/runs/{run_id}/trace").json()
        after_report = client.get(f"/v1/runs/{run_id}/report").json()
        replayed_step = client.post(f"/v1/runs/{run_id}/step", json=step_body)
        if replayed_step.status_code != 200:
            raise AssertionError(f"The committed step replay returned {replayed_step.status_code}.")
        replayed = replayed_step.json()
        trace_sequences = [item["seq"] for item in after_trace["items"]]

        if replayed["command_id"] != command_id or replayed["receipt"] != before_receipt:
            raise AssertionError("The stable step receipt changed after the PostgreSQL restart.")
        if after_run != before_run or after_trace != before_trace or after_report != before_report:
            raise AssertionError("Run, trace, or report changed after the PostgreSQL restart.")
        if trace_sequences != sorted(set(trace_sequences)):
            raise AssertionError("Trace sequence values are not strictly increasing.")

        evidence = {
            "profile": restored_readiness.json()["profile"],
            "database_version": restored_readiness.json()["database_version"],
            "schema_version": restored_readiness.json()["schema_version"],
            "r09": {
                "ready_before_stop": initial_readiness.status_code,
                "ready_during_database_outage": unavailable.status_code,
                "ready_after_database_restart": restored_readiness.status_code,
                "in_memory_fallback_observed": False,
            },
            "r11": {
                "run_id": run_id,
                "command_id": command_id,
                "snapshot_version": after_run["snapshot_version"],
                "cursor": after_run["cursor"],
                "ledger_rows": len(after_run["ledger"]),
                "trace_sequences": trace_sequences,
                "same_receipt_after_restart": replayed["receipt"] == before_receipt,
                "same_run_after_restart": after_run == before_run,
                "same_report_after_restart": after_report == before_report,
                "repeated_step_command_id": replayed["command_id"],
            },
            "observed_at": datetime.now(timezone.utc).isoformat(),
        }
        evidence_path = ROOT / "docs" / "validation" / "advance-19" / "postgres-continuity-evidence.json"
        evidence_path.parent.mkdir(parents=True, exist_ok=True)
        evidence_path.write_text(f"{json.dumps(evidence, indent=2)}\n", encoding="utf-8")
        print(json.dumps(evidence, indent=2))
    finally:
        client.__exit__(None, None, None)


if __name__ == "__main__":
    main()
