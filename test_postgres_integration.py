"""Real PostgreSQL persistence/concurrency checks; run only with an explicit test DSN."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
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

from api import (
    CommandLeaseLost,
    POSTGRES_MIGRATIONS,
    ProviderRoutingError,
    Store,
    _assert_command_lease,
    _claim_evaluation_role,
    _evaluate_round_role,
    _save_evaluation_role_claim,
    create_app,
)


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
        self.assertEqual(ready.json()["schema_version"], 7)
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

    def test_postgres_live_session_quota_and_concurrency_reservations_are_atomic(self) -> None:
        session_id = f"routing-quota-{uuid.uuid4()}"
        budget_ids = [str(uuid.uuid4()) for _ in range(4)]
        now = datetime(2020, 1, 2, 12, tzinfo=timezone.utc)
        limits = {
            "attempts_per_round": 8,
            "initial_calls_per_round": 4,
            "attempts_per_day": 120,
            "groq_attempts_per_day": 120,
            "cloudflare_attempts_per_day": 120,
            "gemini_attempts_per_day": 120,
            "rounds_per_session": 3,
            "session_window_seconds": 900,
            "max_concurrent_rounds": 2,
        }
        for index, budget_id in enumerate(budget_ids):
            self.store.ensure_model_routing_budget(
                budget_id, session_id, 0, f"{index + 1:064x}", now.isoformat(),
                (now + timedelta(seconds=12)).isoformat(),
            )

        def reserve(index: int) -> str | object:
            local = Store(profile="postgres", database_url=self.database_url)
            try:
                return local.reserve_model_provider_attempt(
                    budget_id=budget_ids[index], session_id=session_id, role="market",
                    task_id=f"pg-quota-{index}", provider="groq", model="openai/gpt-oss-20b",
                    limits=limits, now=now,
                )
            except ProviderRoutingError as error:
                return error.reason

        try:
            with ThreadPoolExecutor(max_workers=3) as pool:
                first_wave = list(pool.map(reserve, range(3)))
            accepted = [index for index, result in enumerate(first_wave) if not isinstance(result, str)]
            self.assertEqual(len(accepted), 2)
            self.assertEqual([item for item in first_wave if isinstance(item, str)], ["live_concurrency_limited"])
            for index in accepted:
                self.store.release_live_round(budget_ids[index], evaluation_round=False)

            concurrency_rejected = next(
                index for index, result in enumerate(first_wave) if isinstance(result, str)
            )
            unused = next(index for index in range(4) if index not in accepted and index != concurrency_rejected)
            with ThreadPoolExecutor(max_workers=2) as pool:
                final_wave = list(pool.map(reserve, (concurrency_rejected, unused)))
            self.assertEqual(sum(not isinstance(item, str) for item in final_wave), 1, final_wave)
            self.assertEqual([item for item in final_wave if isinstance(item, str)], ["live_quota_exhausted"])
            accepted_final = next(
                index for index, result in zip((concurrency_rejected, unused), final_wave)
                if not isinstance(result, str)
            )
            self.store.release_live_round(budget_ids[accepted_final], evaluation_round=False)
            with self.store.connection() as connection:
                reservations = connection.execute(
                    "SELECT COUNT(*) FROM live_round_reservations WHERE session_id = ?", (session_id,),
                ).fetchone()[0]
                daily = connection.execute(
                    "SELECT attempts FROM model_daily_quotas WHERE quota_day = ?", (now.date().isoformat(),),
                ).fetchone()[0]
            self.assertEqual((reservations, daily), (3, 3))
        finally:
            with self.store.transaction() as connection:
                connection.execute(
                    "UPDATE live_round_slots SET budget_id = NULL, expires_at = NULL WHERE budget_id = ANY(?)",
                    (budget_ids,),
                )
                connection.execute("DELETE FROM model_provider_attempts WHERE budget_id = ANY(?)", (budget_ids,))
                connection.execute("DELETE FROM model_role_continuations WHERE budget_id = ANY(?)", (budget_ids,))
                connection.execute("DELETE FROM live_round_reservations WHERE budget_id = ANY(?)", (budget_ids,))
                connection.execute("DELETE FROM model_routing_budgets WHERE budget_id = ANY(?)", (budget_ids,))
                connection.execute("DELETE FROM model_session_quota_locks WHERE session_id = ?", (session_id,))
                connection.execute("DELETE FROM model_provider_daily_quotas WHERE quota_day = ?", (now.date().isoformat(),))
                connection.execute("DELETE FROM model_daily_quotas WHERE quota_day = ?", (now.date().isoformat(),))

    def test_schema_four_migration_adds_claim_fields_without_losing_checkpoints(self) -> None:
        schema = f"swapgrid_v4_{uuid.uuid4().hex}"
        parts = urlsplit(self.database_url)
        query = [(key, value) for key, value in parse_qsl(parts.query) if key != "options"]
        query.append(("options", f"-csearch_path={schema}"))
        legacy_dsn = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
        run_id = str(uuid.uuid4())
        round_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        try:
            with psycopg.connect(self.database_url, autocommit=True) as raw:
                raw.execute(f'CREATE SCHEMA "{schema}"')
            legacy = Store(profile="postgres", database_url=legacy_dsn)
            with legacy.connection() as connection:
                with connection.raw.transaction():
                    connection.execute(
                        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, "
                        "name TEXT NOT NULL, applied_at TEXT NOT NULL)"
                    )
                    for version, name in POSTGRES_MIGRATIONS[:4]:
                        if version == 1:
                            Store._postgres_migration_1(connection)
                        elif version == 2:
                            legacy._postgres_migration_2(connection)
                        elif version == 3:
                            legacy._postgres_migration_3(connection)
                        elif version == 4:
                            Store._postgres_migration_4(connection)
                        connection.execute(
                            "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                            (version, name, now),
                        )
                    connection.execute(
                        "INSERT INTO runs(run_id, scenario_id, scenario_version, snapshot_version, "
                        "state_json, created_at, session_id) VALUES (?, 'appendix-a', '2.0', 0, '{}', ?, NULL)",
                        (run_id, now),
                    )
                    connection.execute(
                        "INSERT INTO evaluation_rounds(round_id, run_id, snapshot_version, input_hash, "
                        "status, created_at, updated_at) VALUES (?, ?, 0, 'v4-round-hash', 'complete', ?, ?)",
                        (round_id, run_id, now, now),
                    )
                    connection.execute(
                        "INSERT INTO evaluation_briefs(round_id, role, status, role_input_hash, "
                        "brief_json, failure_code, updated_at) VALUES (?, 'market', 'completed', "
                        "'v4-role-hash', '{\"preserved\":true}', NULL, ?)",
                        (round_id, now),
                    )

            migrated = Store(profile="postgres", database_url=legacy_dsn)
            migrated.initialize()
            self.assertTrue(migrated.ready())
            ready = migrated.readiness_info()
            self.assertIsNotNone(ready)
            self.assertEqual(ready["schema_version"], 7)
            with migrated.connection() as connection:
                migrated_round = connection.execute(
                    "SELECT status FROM evaluation_rounds WHERE round_id = ?", (round_id,),
                ).fetchone()
                decision_role = connection.execute(
                    "SELECT status FROM evaluation_briefs WHERE round_id = ? AND role = 'decision'",
                    (round_id,),
                ).fetchone()
                migration_versions = {
                    row["version"] for row in connection.execute(
                        "SELECT version FROM schema_migrations",
                    ).fetchall()
                }
            self.assertEqual(migrated_round["status"], "retry")
            self.assertEqual(decision_role["status"], "pending")
            self.assertEqual(migration_versions, {1, 2, 3, 4, 5, 6, 7})
            with migrated.connection() as connection:
                saved = connection.execute(
                    "SELECT status, brief_json, attempt, fencing_token, lease_until, worker_id "
                    "FROM evaluation_briefs WHERE round_id = ? AND role = 'market'",
                    (round_id,),
                ).fetchone()
            self.assertEqual(saved["status"], "completed")
            self.assertEqual(json.loads(saved["brief_json"]), {"preserved": True})
            self.assertEqual((saved["attempt"], saved["fencing_token"]), (0, 0))
            self.assertIsNone(saved["lease_until"])
            self.assertIsNone(saved["worker_id"])
        finally:
            with psycopg.connect(self.database_url, autocommit=True) as raw:
                raw.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')

    def test_persisted_evaluation_round_uses_postgres_checkpoints(self) -> None:
        settings = {"MODEL_ROUTE": "deterministic", "GROQ_ADVISOR_ENABLED": "false"}
        before_run = self.client.get(f"/v1/runs/{self.run_id}").json()
        before_trace = self.client.get(f"/v1/runs/{self.run_id}/trace").json()
        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            response = self.client.post(
                f"/v1/runs/{self.run_id}/evaluation-round", json={},
            )
            repeated = self.client.post(
                f"/v1/runs/{self.run_id}/evaluation-round", json={},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(repeated.status_code, 200, repeated.text)
        result = response.json()
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["pending_roles"], [])
        self.assertEqual(repeated.json()["roles"], result["roles"])
        self.assertEqual({role["role"] for role in result["roles"]}, {
            "market", "service", "health_capacity", "decision",
        })
        self.assertEqual(len(result["roles"]), 4)
        with self.store.connection() as connection:
            round_row = connection.execute(
                "SELECT status, snapshot_version, input_hash FROM evaluation_rounds WHERE round_id = ?",
                (result["round_id"],),
            ).fetchone()
            completed = connection.execute(
                "SELECT COUNT(*) FROM evaluation_briefs WHERE round_id = ? AND status = 'completed'",
                (result["round_id"],),
            ).fetchone()[0]
            migration_versions = {
                row["version"] for row in connection.execute("SELECT version FROM schema_migrations").fetchall()
            }
            candidate_sets = connection.execute(
                "SELECT COUNT(*) FROM candidate_sets WHERE run_id = ?", (self.run_id,),
            ).fetchone()[0]
            quotes = connection.execute(
                "SELECT COUNT(*) FROM decision_quotes WHERE run_id = ?", (self.run_id,),
            ).fetchone()[0]
        self.assertEqual(round_row["status"], "complete")
        self.assertEqual(round_row["snapshot_version"], result["snapshot_version"])
        self.assertEqual(round_row["input_hash"], result["input_hash"])
        self.assertEqual(completed, 4)
        self.assertEqual(migration_versions, {1, 2, 3, 4, 5, 6, 7})
        self.assertEqual(candidate_sets, 1)
        self.assertEqual(quotes, 1)
        self.assertEqual(self.client.get(f"/v1/runs/{self.run_id}").json(), before_run)
        trace_after = self.client.get(f"/v1/runs/{self.run_id}/trace").json()
        new_events = [item for item in trace_after["items"] if item["seq"] > len(before_trace["items"])]
        self.assertEqual([item["type"] for item in new_events], ["plan.set_created"])

    def test_postgres_v4_completed_round_migrates_to_decision_retry(self) -> None:
        schema = f"swapgrid_round_v4_{uuid.uuid4().hex}"
        parts = urlsplit(self.database_url)
        query = [(key, value) for key, value in parse_qsl(parts.query) if key != "options"]
        query.append(("options", f"-csearch_path={schema}"))
        legacy_dsn = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
        run_id = str(uuid.uuid4())
        round_id = str(uuid.uuid4())
        migration_time = datetime.now(timezone.utc).isoformat()
        try:
            with psycopg.connect(self.database_url, autocommit=True) as raw:
                raw.execute(f'CREATE SCHEMA "{schema}"')
                raw.execute(f'SET search_path TO "{schema}"')
                raw.execute(
                    "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
                )
                raw.cursor().executemany(
                    "INSERT INTO schema_migrations(version, name, applied_at) VALUES (%s, %s, %s)",
                    [(version, f"migration_{version}", migration_time) for version in range(1, 5)],
                )
                raw.execute(
                    "CREATE TABLE runs (run_id TEXT PRIMARY KEY, scenario_id TEXT NOT NULL, "
                    "scenario_version TEXT NOT NULL, snapshot_version INTEGER NOT NULL, "
                    "state_json TEXT NOT NULL, created_at TEXT NOT NULL)"
                )
                raw.execute(
                    "INSERT INTO runs VALUES (%s, 'appendix-a', '2.0', 0, '{}', %s)",
                    (run_id, migration_time),
                )
                raw.execute(
                    "CREATE TABLE evaluation_rounds (round_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(run_id), "
                    "snapshot_version INTEGER NOT NULL, input_hash TEXT NOT NULL, "
                    "status TEXT NOT NULL CHECK (status IN ('running', 'retry', 'complete', 'stale')), "
                    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(run_id, snapshot_version, input_hash))"
                )
                raw.execute(
                    "INSERT INTO evaluation_rounds VALUES (%s, %s, 0, %s, 'complete', %s, %s)",
                    (round_id, run_id, "a" * 64, migration_time, migration_time),
                )
                raw.execute(
                    "CREATE TABLE evaluation_briefs (round_id TEXT NOT NULL REFERENCES evaluation_rounds(round_id), "
                    "role TEXT NOT NULL CHECK (role IN ('market', 'service', 'health_capacity')), "
                    "status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'retry', 'completed', 'stale')), "
                    "role_input_hash TEXT, brief_json TEXT, failure_code TEXT, updated_at TEXT NOT NULL, "
                    "PRIMARY KEY(round_id, role), CHECK ((status = 'completed' AND brief_json IS NOT NULL) OR "
                    "(status <> 'completed' AND brief_json IS NULL)))"
                )
                raw.cursor().executemany(
                    "INSERT INTO evaluation_briefs(round_id, role, status, role_input_hash, brief_json, failure_code, updated_at) "
                    "VALUES (%s, %s, 'completed', %s, '{}', NULL, %s)",
                    [(round_id, role, "b" * 64, migration_time) for role in ("market", "service", "health_capacity")],
                )

            migrated = Store(profile="postgres", database_url=legacy_dsn)
            migrated.initialize()
            with migrated.connection() as connection:
                round_status = connection.execute(
                    "SELECT status FROM evaluation_rounds WHERE round_id = ?", (round_id,),
                ).fetchone()["status"]
                role_status = {
                    row["role"]: row["status"] for row in connection.execute(
                        "SELECT role, status FROM evaluation_briefs WHERE round_id = ?", (round_id,),
                    ).fetchall()
                }
                versions = {
                    row["version"] for row in connection.execute(
                        "SELECT version FROM schema_migrations",
                    ).fetchall()
                }
            self.assertEqual(round_status, "retry")
            self.assertEqual(role_status, {
                "market": "completed", "service": "completed", "health_capacity": "completed",
                "decision": "pending",
            })
            self.assertEqual(versions, {1, 2, 3, 4, 5, 6, 7})
        finally:
            with psycopg.connect(self.database_url, autocommit=True) as raw:
                raw.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')

    def test_postgres_round_reopen_retries_only_incomplete_roles(self) -> None:
        settings: dict[str, str] = {"GROQ_ADVISOR_ENABLED": "false"}
        failed_roles: set[str] = set()

        def fail_two_roles_once(role, requested_run_id, handlers):
            if role in {"market", "service"} and role not in failed_roles:
                failed_roles.add(role)
                raise RuntimeError("stubbed role worker interruption")
            return _evaluate_round_role(role, requested_run_id, handlers)

        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            with patch("api._evaluate_round_role", side_effect=fail_two_roles_once) as evaluate_role:
                first = self.client.post(
                    f"/v1/runs/{self.run_id}/evaluation-round", json={},
                )
                self.assertEqual(first.status_code, 200, first.text)
                first_result = first.json()
                self.assertEqual(first_result["status"], "retry")
                self.assertEqual(first_result["pending_roles"], ["market", "service"])
                self.assertEqual(
                    [call.args[0] for call in evaluate_role.call_args_list],
                    ["market", "service", "health_capacity", "decision"],
                )

                settings["MODEL_ROUTE"] = "deterministic"
                reopened = TestClient(
                    create_app(app_profile="postgres", database_url=self.database_url),
                    client=("127.0.0.1", 50001),
                )
                session_token = self.client.cookies.get("swapgrid_session")
                self.assertTrue(session_token)
                reopened.cookies.set("swapgrid_session", session_token)
                with reopened:
                    resumed = reopened.post(
                        f"/v1/runs/{self.run_id}/evaluation-round", json={},
                    )
                    self.assertEqual(resumed.status_code, 200, resumed.text)

                resumed_result = resumed.json()
                self.assertEqual(resumed_result["round_id"], first_result["round_id"])
                self.assertEqual(resumed_result["status"], "complete")
                self.assertEqual(resumed_result["pending_roles"], [])
                self.assertEqual(
                    [call.args[0] for call in evaluate_role.call_args_list],
                    ["market", "service", "health_capacity", "decision", "market", "service"],
                )
                with self.store.connection() as connection:
                    attempts = connection.execute(
                        "SELECT role, attempt, fencing_token FROM evaluation_briefs "
                        "WHERE round_id = ? ORDER BY role",
                        (first_result["round_id"],),
                    ).fetchall()
                self.assertEqual(
                    [(row["role"], row["attempt"], row["fencing_token"]) for row in attempts],
                    [("decision", 1, 1), ("health_capacity", 1, 1),
                     ("market", 2, 2), ("service", 2, 2)],
                )

    def test_evaluation_role_claims_are_atomic_and_fence_takeover_across_instances(self) -> None:
        run_before = self.client.get(f"/v1/runs/{self.run_id}").json()
        trace_before = self.client.get(f"/v1/runs/{self.run_id}/trace").json()
        settings = {"MODEL_ROUTE": "deterministic", "GROQ_ADVISOR_ENABLED": "false"}
        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            response = self.client.post(f"/v1/runs/{self.run_id}/evaluation-round", json={})
        self.assertEqual(response.status_code, 200, response.text)
        round_id = response.json()["round_id"]
        with self.store.transaction() as connection:
            brief = connection.execute(
                "SELECT role_input_hash FROM evaluation_briefs WHERE round_id = ? AND role = 'market'",
                (round_id,),
            ).fetchone()
            self.assertIsNotNone(brief)
            connection.execute(
                "UPDATE evaluation_briefs SET status = 'pending', role_input_hash = NULL, "
                "brief_json = NULL, failure_code = NULL, attempt = 0, fencing_token = 0, "
                "lease_until = NULL, worker_id = NULL WHERE round_id = ? AND role = 'market'",
                (round_id,),
            )
            connection.execute(
                "UPDATE evaluation_rounds SET status = 'retry' WHERE round_id = ?", (round_id,),
            )

        stores = [Store(profile="postgres", database_url=self.database_url) for _ in range(8)]
        claim_barrier = threading.Barrier(len(stores))

        def claim(store: Store):
            claim_barrier.wait(timeout=10)
            with store.transaction() as connection:
                return _claim_evaluation_role(connection, round_id, "market", "market-role-hash")

        with ThreadPoolExecutor(max_workers=len(stores)) as pool:
            first_claims = [result for result in pool.map(claim, stores) if result is not None]
        self.assertEqual(len(first_claims), 1)
        first_token, first_worker = first_claims[0]
        self.assertEqual(first_token, 1)

        with self.store.transaction() as connection:
            connection.execute(
                "UPDATE evaluation_briefs SET lease_until = ? "
                "WHERE round_id = ? AND role = 'market'",
                ("2000-01-01T00:00:00+00:00", round_id),
            )
        takeover_barrier = threading.Barrier(len(stores))

        def reclaim(store: Store):
            takeover_barrier.wait(timeout=10)
            with store.transaction() as connection:
                return _claim_evaluation_role(connection, round_id, "market", "market-role-hash")

        with ThreadPoolExecutor(max_workers=len(stores)) as pool:
            second_claims = [result for result in pool.map(reclaim, stores) if result is not None]
        self.assertEqual(len(second_claims), 1)
        second_token, second_worker = second_claims[0]
        self.assertEqual(second_token, 2)
        self.assertNotEqual(first_worker, second_worker)

        with self.store.transaction() as connection:
            old_saved = _save_evaluation_role_claim(
                connection, round_id, "market", first_token, first_worker,
                status="completed", brief_json='{"summary":"expired"}', failure_code=None,
            )
            new_saved = _save_evaluation_role_claim(
                connection, round_id, "market", second_token, second_worker,
                status="completed", brief_json='{"summary":"current"}', failure_code=None,
            )
        self.assertFalse(old_saved)
        self.assertTrue(new_saved)
        with self.store.connection() as connection:
            saved = connection.execute(
                "SELECT status, attempt, fencing_token, brief_json FROM evaluation_briefs "
                "WHERE round_id = ? AND role = 'market'",
                (round_id,),
            ).fetchone()
        self.assertEqual((saved["status"], saved["attempt"], saved["fencing_token"]),
                         ("completed", 2, 2))
        self.assertEqual(json.loads(saved["brief_json"]), {"summary": "current"})
        self.assertEqual(self.client.get(f"/v1/runs/{self.run_id}").json(), run_before)
        trace_after = self.client.get(f"/v1/runs/{self.run_id}/trace").json()
        new_events = [item for item in trace_after["items"] if item["seq"] > len(trace_before["items"])]
        self.assertEqual([item["type"] for item in new_events], ["plan.set_created"])

    def test_late_postgres_round_result_after_snapshot_change_is_discarded(self) -> None:
        run_before = self.client.get(f"/v1/runs/{self.run_id}").json()
        trace_before = self.client.get(f"/v1/runs/{self.run_id}/trace").json()
        settings = {"MODEL_ROUTE": "deterministic", "GROQ_ADVISOR_ENABLED": "false"}
        state_after_event: dict[str, object] = {}

        def return_late_result(role, requested_run_id, handlers):
            result = _evaluate_round_role(role, requested_run_id, handlers)
            if role == "market":
                changed = self.client.post(f"/v1/runs/{self.run_id}/events", json={
                    "type": "reservation.created",
                    "expected_version": 0,
                    "idempotency_key": f"pg-round-stale-{uuid.uuid4()}",
                    "reservation_id": "pg-round-stale-swap",
                    "family": "X",
                    "due_at": "17:15",
                    "min_energy_kwh": 4.25,
                })
                self.assertEqual(changed.status_code, 202, changed.text)
                settled = self.client.get(
                    f"/v1/runs/{self.run_id}/commands/{changed.json()['command_id']}"
                )
                self.assertEqual(settled.status_code, 200, settled.text)
                self.assertEqual(settled.json()["status"], "applied")
                state_after_event["run"] = self.client.get(f"/v1/runs/{self.run_id}").json()
                state_after_event["trace"] = self.client.get(f"/v1/runs/{self.run_id}/trace").json()
            return result

        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            with patch("api._evaluate_round_role", side_effect=return_late_result):
                response = self.client.post(
                    f"/v1/runs/{self.run_id}/evaluation-round", json={},
                )
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["status"], "stale")
        market = next(item for item in result["roles"] if item["role"] == "market")
        self.assertEqual(market["status"], "stale")
        self.assertIsNone(market["brief"])
        self.assertEqual(market["failure_code"], "snapshot_changed")
        self.assertEqual(self.client.get(f"/v1/runs/{self.run_id}").json(), state_after_event["run"])
        self.assertEqual(self.client.get(f"/v1/runs/{self.run_id}/trace").json(), state_after_event["trace"])
        self.assertEqual(state_after_event["run"]["ledger"], run_before["ledger"])
        self.assertEqual(
            state_after_event["trace"]["items"][:len(trace_before["items"])],
            trace_before["items"],
        )
        self.assertEqual(self.client.get(f"/v1/runs/{self.run_id}/evaluation-round").json(), {"round": None})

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
