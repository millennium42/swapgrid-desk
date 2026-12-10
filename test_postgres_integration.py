"""Real PostgreSQL persistence/concurrency checks; run only with an explicit test DSN."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import os
import threading
import unittest
import uuid
from unittest.mock import patch
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import psycopg
from fastapi.testclient import TestClient

from api import CommandLeaseLost, Store, _assert_command_lease, create_app


TEST_DATABASE_URL = os.environ.get("SWAPGRID_TEST_DATABASE_URL")


@unittest.skipUnless(TEST_DATABASE_URL, "set SWAPGRID_TEST_DATABASE_URL to a disposable local PostgreSQL database")
class PostgreSQLIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.database_url = TEST_DATABASE_URL
        self.store = Store(profile="postgres", database_url=self.database_url)
        self.store.initialize()
        self.app = create_app(app_profile="postgres", database_url=self.database_url)
        self.client = TestClient(self.app, client=("127.0.0.1", 50000))
        self.client.__enter__()
        self.run_ids: list[str] = []
        self.session_ids: set[str] = set()
        self.run_id = self.create_run(self.client)

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)
        cleanup = Store(profile="postgres", database_url=self.database_url)
        for run_id in self.run_ids:
            with cleanup.transaction() as connection:
                connection.execute(
                    "DELETE FROM evaluation_briefs WHERE round_id IN "
                    "(SELECT round_id FROM evaluation_rounds WHERE run_id = ?)",
                    (run_id,),
                )
                connection.execute("DELETE FROM evaluation_rounds WHERE run_id = ?", (run_id,))
                for table in (
                    "decision_quotes", "candidates", "candidate_sets", "commands", "trace",
                ):
                    connection.execute(f"DELETE FROM {table} WHERE run_id = ?", (run_id,))
                connection.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))
        for session_id in self.session_ids:
            with cleanup.transaction() as connection:
                connection.execute(
                    "DELETE FROM session_credentials WHERE session_id = ?", (session_id,)
                )

    def create_run(self, client: TestClient) -> str:
        response = client.post(
            "/v1/runs", json={"scenario_id": "appendix-a", "version": "2.0"}
        )
        self.assertEqual(response.status_code, 201, response.text)
        run_id = response.json()["run_id"]
        self.run_ids.append(run_id)
        token = client.cookies.get("swapgrid_session")
        self.assertTrue(token)
        session = self.store.session_for_token(token, datetime.now(timezone.utc).isoformat())
        self.assertIsNotNone(session)
        self.session_ids.add(session[0])
        return run_id

    def test_readiness_reports_postgres_and_rejects_an_incompatible_migration_head(self) -> None:
        ready = self.client.get("/readyz")
        self.assertEqual(ready.status_code, 200, ready.text)
        self.assertEqual(ready.json()["profile"], "postgres")
        self.assertEqual(ready.json()["schema_version"], 4)
        self.assertTrue(ready.json()["database_version"].startswith("17."))

        with self.store.transaction() as connection:
            connection.execute(
                "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                (999, "future_schema", datetime.now(timezone.utc).isoformat()),
            )
        try:
            self.assertEqual(self.client.get("/readyz").status_code, 503)
        finally:
            with self.store.transaction() as connection:
                connection.execute("DELETE FROM schema_migrations WHERE version = ?", (999,))
        self.assertEqual(self.client.get("/readyz").status_code, 200)

    def test_persisted_evaluation_round_uses_postgres_checkpoints(self) -> None:
        settings = {"MODEL_ROUTE": "deterministic", "GROQ_ADVISOR_ENABLED": "false"}
        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            response = self.client.post(
                f"/v1/runs/{self.run_id}/evaluation-round", json={},
            )
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["pending_roles"], [])
        self.assertEqual({role["role"] for role in result["roles"]}, {
            "market", "service", "health_capacity",
        })
        self.assertEqual(len(result["roles"]), 3)
        with self.store.connection() as connection:
            round_row = connection.execute(
                "SELECT status, snapshot_version, input_hash FROM evaluation_rounds WHERE round_id = ?",
                (result["round_id"],),
            ).fetchone()
            completed = connection.execute(
                "SELECT COUNT(*) FROM evaluation_briefs WHERE round_id = ? AND status = 'completed'",
                (result["round_id"],),
            ).fetchone()[0]
        self.assertEqual(round_row["status"], "complete")
        self.assertEqual(round_row["snapshot_version"], result["snapshot_version"])
        self.assertEqual(round_row["input_hash"], result["input_hash"])
        self.assertEqual(completed, 3)

    def test_legacy_schema_migration_preserves_run_ledger_and_command_receipt(self) -> None:
        schema = f"swapgrid_legacy_{uuid.uuid4().hex}"
        parts = urlsplit(self.database_url)
        query = [(key, value) for key, value in parse_qsl(parts.query) if key != "options"]
        query.append(("options", f"-csearch_path={schema}"))
        legacy_dsn = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
        run_id = str(uuid.uuid4())
        key = "legacy-command-key"
        ledger_json = json.dumps({"cursor": 7, "ledger": [{"tick": 6, "margin_brl": 1.25}]})
        receipt_json = json.dumps({"run_id": run_id, "snapshot_version": 7, "receipt_marker": "kept"})
        try:
            with psycopg.connect(self.database_url, autocommit=True) as raw:
                raw.execute(f'CREATE SCHEMA "{schema}"')
                raw.execute(f'SET search_path TO "{schema}"')
                raw.execute(
                    "CREATE TABLE runs (run_id TEXT PRIMARY KEY, scenario_id TEXT NOT NULL, "
                    "scenario_version TEXT NOT NULL, snapshot_version INTEGER NOT NULL, "
                    "state_json TEXT NOT NULL, created_at TEXT NOT NULL)"
                )
                raw.execute(
                    "CREATE TABLE commands (run_id TEXT NOT NULL REFERENCES runs(run_id), "
                    "idempotency_key TEXT NOT NULL, operation TEXT NOT NULL, request_hash TEXT NOT NULL, "
                    "status_code INTEGER NOT NULL, response_json TEXT NOT NULL, "
                    "PRIMARY KEY (run_id, idempotency_key))"
                )
                raw.execute(
                    "INSERT INTO runs VALUES (%s, 'appendix-a', '2.0', 7, %s, %s)",
                    (run_id, ledger_json, datetime.now(timezone.utc).isoformat()),
                )
                raw.execute(
                    "INSERT INTO commands VALUES (%s, %s, 'step', %s, 200, %s)",
                    (run_id, key, hashlib.sha256(b"legacy").hexdigest(), receipt_json),
                )

            migrated = Store(profile="postgres", database_url=legacy_dsn)
            migrated.initialize()
            self.assertTrue(migrated.ready())
            with migrated.connection() as connection:
                run = connection.execute(
                    "SELECT state_json FROM runs WHERE run_id = ?", (run_id,)
                ).fetchone()
                command = connection.execute(
                    "SELECT response_json, receipt_json, status, command_id FROM commands "
                    "WHERE run_id = ? AND idempotency_key = ?", (run_id, key)
                ).fetchone()
            self.assertEqual(run["state_json"], ledger_json)
            self.assertEqual(command["response_json"], receipt_json)
            self.assertEqual(command["receipt_json"], receipt_json)
            self.assertEqual(command["status"], "applied")
            self.assertTrue(command["command_id"])
        finally:
            with psycopg.connect(self.database_url, autocommit=True) as raw:
                raw.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')

    def test_concurrent_idempotency_insert_and_lease_claim_are_database_atomic(self) -> None:
        key = f"pg-concurrent-{uuid.uuid4()}"
        request = {"expected_version": 0, "idempotency_key": key}
        barrier = threading.Barrier(8)

        def enqueue():
            barrier.wait(timeout=10)
            return self.store.enqueue_command(self.run_id, "step", key, 0, request)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: enqueue(), range(8)))
        command_ids = {row["command_id"] for row, _ in results}
        self.assertEqual(len(command_ids), 1)
        self.assertEqual(sum(1 for _, inserted in results if inserted), 1)
        command_id = next(iter(command_ids))
        with self.store.connection() as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM commands WHERE run_id = ? AND idempotency_key = ?",
                (self.run_id, key),
            ).fetchone()[0]
        self.assertEqual(count, 1)

        hostile_key = "probe'); DROP TABLE runs; --"
        hostile_row, _ = self.store.enqueue_command(
            self.run_id, "step", hostile_key, 0,
            {"expected_version": 0, "idempotency_key": hostile_key},
        )
        self.assertTrue(hostile_row["command_id"])
        with self.store.connection() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM runs WHERE run_id = ?", (self.run_id,)).fetchone()[0],
                1,
            )

        claim_barrier = threading.Barrier(8)

        def claim():
            claim_barrier.wait(timeout=10)
            return self.store.claim_command(command_id)

        with ThreadPoolExecutor(max_workers=8) as pool:
            first_claims = [result for result in pool.map(lambda _: claim(), range(8)) if result]
        self.assertEqual(len(first_claims), 1)
        first_token = int(first_claims[0]["fencing_token"])
        self.assertEqual(first_token, 1)
        with self.store.transaction() as connection:
            connection.execute(
                "UPDATE commands SET lease_until = ? WHERE command_id = ?",
                ("2000-01-01T00:00:00+00:00", command_id),
            )

        takeover_barrier = threading.Barrier(8)

        def reclaim():
            takeover_barrier.wait(timeout=10)
            return self.store.claim_command(command_id)

        with ThreadPoolExecutor(max_workers=8) as pool:
            second_claims = [result for result in pool.map(lambda _: reclaim(), range(8)) if result]
        self.assertEqual(len(second_claims), 1)
        second_token = int(second_claims[0]["fencing_token"])
        self.assertEqual(second_token, 2)
        with self.store.transaction() as connection:
            with self.assertRaises(CommandLeaseLost):
                _assert_command_lease(connection, command_id, first_token)
        with self.store.transaction() as connection:
            _assert_command_lease(connection, command_id, second_token)

    def test_concurrent_different_commands_on_one_run_commit_only_once(self) -> None:
        command_ids = []
        for index in range(2):
            key = f"pg-r06-race-{index}-{uuid.uuid4()}"
            row, inserted = self.store.enqueue_command(
                self.run_id, "step", key, 0,
                {"expected_version": 0, "idempotency_key": key},
            )
            self.assertTrue(inserted)
            command_ids.append(row["command_id"])

        barrier = threading.Barrier(2)

        def process(command_id: str) -> None:
            barrier.wait(timeout=10)
            self.app.state.command_worker(command_id)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(process, command_ids))

        commands = [
            self.store.command_for_run(self.run_id, command_id)
            for command_id in command_ids
        ]
        run = self.client.get(f"/v1/runs/{self.run_id}").json()
        self.assertEqual(sorted(command["status"] for command in commands), ["applied", "rejected"])
        self.assertEqual(run["snapshot_version"], 1)
        self.assertEqual(len(run["ledger"]), 1)

    def test_r04_recovery_and_event_commit_have_one_ledger_effect(self) -> None:
        key = f"pg-r04-{uuid.uuid4()}"
        request = {"expected_version": 0, "idempotency_key": key}
        row, inserted = self.store.enqueue_command(self.run_id, "step", key, 0, request)
        self.assertTrue(inserted)
        old_claim = self.store.claim_command(row["command_id"])
        self.assertEqual(old_claim["fencing_token"], 1)
        before = self.client.get(f"/v1/runs/{self.run_id}").json()
        self.assertEqual(before["ledger"], [])
        with self.store.transaction() as connection:
            connection.execute(
                "UPDATE commands SET lease_until = ? WHERE command_id = ?",
                ("2000-01-01T00:00:00+00:00", row["command_id"]),
            )

        self.app.state.command_worker(row["command_id"])
        command = self.store.command_for_run(self.run_id, row["command_id"])
        after_step = self.client.get(f"/v1/runs/{self.run_id}").json()
        self.assertEqual(command["status"], "applied")
        self.assertEqual(command["fencing_token"], 2)
        self.assertEqual(after_step["snapshot_version"], 1)
        self.assertEqual(len(after_step["ledger"]), 1)

        event_key = f"pg-event-{uuid.uuid4()}"
        event = self.client.post(f"/v1/runs/{self.run_id}/events", json={
            "type": "pack.availability_changed",
            "expected_version": 1,
            "idempotency_key": event_key,
            "pack_id": "A",
            "available": False,
        })
        self.assertEqual(event.status_code, 202, event.text)
        event_command_id = event.json()["command_id"]
        settled = self.client.get(
            f"/v1/runs/{self.run_id}/commands/{event_command_id}"
        ).json()
        after_event = self.client.get(f"/v1/runs/{self.run_id}").json()
        self.assertEqual(settled["status"], "applied")
        self.assertEqual(after_event["snapshot_version"], 2)
        self.assertEqual(len(after_event["ledger"]), 1)

    def test_r05_restart_replay_and_r06_session_isolation(self) -> None:
        key = f"pg-r05-{uuid.uuid4()}"
        step = {"expected_version": 0, "idempotency_key": key}
        first = self.client.post(f"/v1/runs/{self.run_id}/step", json=step)
        self.assertEqual(first.status_code, 202, first.text)
        command_id = first.json()["command_id"]
        settled = self.client.get(
            f"/v1/runs/{self.run_id}/commands/{command_id}"
        ).json()
        self.assertEqual(settled["status"], "applied")
        saved_receipt = settled["receipt"]
        saved_token = self.client.cookies.get("swapgrid_session")
        self.client.__exit__(None, None, None)

        self.app = create_app(app_profile="postgres", database_url=self.database_url)
        self.client = TestClient(self.app, client=("127.0.0.1", 50000))
        self.client.__enter__()
        self.client.cookies.set("swapgrid_session", saved_token)
        repeated = self.client.post(f"/v1/runs/{self.run_id}/step", json=step)
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertEqual(repeated.json()["command_id"], command_id)
        self.assertEqual(repeated.json()["receipt"], saved_receipt)
        recovered = self.client.get(f"/v1/runs/{self.run_id}").json()
        self.assertEqual(recovered["cursor"], 1)
        self.assertEqual(len(recovered["ledger"]), 1)

        isolated = TestClient(
            create_app(app_profile="postgres", database_url=self.database_url),
            client=("127.0.0.1", 50001),
        )
        isolated.__enter__()
        try:
            self.assertEqual(isolated.get(f"/v1/runs/{self.run_id}").status_code, 404)
            other_run = self.create_run(isolated)
            other_key = key
            other_command, _ = self.store.enqueue_command(
                other_run, "step", other_key, 0,
                {"expected_version": 0, "idempotency_key": other_key},
            )
            self.assertNotEqual(other_command["command_id"], command_id)
        finally:
            isolated.__exit__(None, None, None)


if __name__ == "__main__":
    unittest.main()
