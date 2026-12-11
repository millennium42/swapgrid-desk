from concurrent.futures import ThreadPoolExecutor
import csv
import hashlib
import io
import json
import sqlite3
import tempfile
import threading
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from contextlib import closing
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from provider_routing import ProviderCompletion
from api import (
    CommandLeaseLost,
    DeterministicAssessmentCompletion,
    _assert_command_lease,
    _decision_candidate_set_hash,
    _evaluation_round_input_hash,
    _select_decision_candidate,
    _benchmark_action,
    _build_health_capacity_assessment,
    _evaluation_role_context,
    _evaluate_round_role,
    _health_capacity_assessment_input,
    HEALTH_CAPACITY_SPECIALIST_VERSION,
    _preview_mpc_action,
    _state_from_simulation,
    Store,
    ProviderRoutingError,
    create_app,
)
from mpc import MPCPlanSet, PlannedCandidate, PlanningError, plan_mpc_candidate_set
from simulation import Pack, Reservation, Simulation


class ReceiptTestClient(TestClient):
    """Expose the completed receipt to legacy domain tests; contract tests use post_raw."""

    def post_raw(self, url: str, *args, **kwargs):
        return super().post(url, *args, **kwargs)

    def post(self, url: str, *args, **kwargs):
        response = super().post(url, *args, **kwargs)
        if not (url.endswith("/step") or url.endswith("/events")):
            return response
        try:
            accepted = response.json()
        except ValueError:
            return response
        command_id = accepted.get("command_id") if isinstance(accepted, dict) else None
        run_id = accepted.get("run_id") if isinstance(accepted, dict) else None
        if not command_id or not run_id:
            return response
        for _ in range(3):
            state_response = super().get(f"/v1/runs/{run_id}/commands/{command_id}")
            if state_response.status_code != 200:
                return state_response
            state = state_response.json()
            if state["status"] in {"applied", "rejected"}:
                return httpx.Response(
                    status_code=state["receipt_status_code"],
                    json=state["receipt"],
                    request=response.request,
                )
        return response


class StubProviderResponse:
    def __init__(self, body: bytes) -> None:
        self.status = 200
        self.headers = {"content-type": "application/json"}
        self._body = BytesIO(body)

    def __enter__(self):
        return self

    def __exit__(self, *_: object) -> None:
        self._body.close()

    def read(self, limit: int) -> bytes:
        return self._body.read(limit)


def health_specialist_provider_stub(mode: str = "valid"):
    calls: list[dict[str, object]] = []

    def transport(request, *, timeout: float):
        body = json.loads(request.data.decode("utf-8"))
        user_content = str(body["messages"][1]["content"])
        payload_text = user_content.rsplit("Assessment input:\n", 1)[-1]
        payload = json.loads(payload_text)
        role = payload["routing_contract"]["role"]
        calls.append({
            "role": role,
            "snapshot_version": payload["snapshot_version"],
            "input_hash": payload["input_hash"],
            "timeout": timeout,
        })
        if role == "market":
            result = {
                "contract_version": "market-assessment.v2",
                "snapshot_version": payload["snapshot_version"],
                "input_hash": payload["input_hash"],
                "status": "ABSTAIN",
                "summary": "Assessment deferred.",
                "risk_codes": [],
                "evidence_ids": [],
            }
        elif role == "service":
            result = {
                "contract_version": "service-assessment.v2",
                "snapshot_version": payload["snapshot_version"],
                "input_hash": payload["input_hash"],
                "status": "ABSTAIN",
                "risk_codes": [],
                "evidence_ids": [],
            }
        elif role == "health_capacity":
            if mode == "timeout":
                raise TimeoutError("local test timeout")
            if mode == "rate_limited":
                raise HTTPError(request.full_url, 429, "local test rate limit", {}, BytesIO(b""))
            result = {
                "contract_version": HEALTH_CAPACITY_SPECIALIST_VERSION,
                "snapshot_version": payload["snapshot_version"],
                "input_hash": payload["input_hash"],
                "status": "DEGRADED" if payload["allowed_risk_codes"] else "OK",
                "risk_codes": payload["allowed_risk_codes"],
                "evidence_ids": payload["allowed_evidence_ids"],
            }
            if mode == "abstain":
                result.update(status="ABSTAIN", risk_codes=[], evidence_ids=[])
            if mode == "wrong_hash":
                result["input_hash"] = "0" * 64
            elif mode == "wrong_version":
                result["contract_version"] = "health-capacity-specialist.v2"
            elif mode == "unknown_evidence":
                result["evidence_ids"] = ["health.pack.not-allowed.state"]
        else:
            raise AssertionError(f"unexpected provider role: {role}")

        response_body = json.dumps({
            "choices": [{"message": {"content": json.dumps(result, separators=(",", ":"))}}],
            "usage": {"prompt_tokens": 17, "completion_tokens": 9},
        }, separators=(",", ":")).encode("utf-8")
        return StubProviderResponse(response_body)

    return calls, transport


class ApiContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "runs.sqlite3"
        self.client = ReceiptTestClient(create_app(self.db_path), client=("127.0.0.1", 50000))
        self.client.__enter__()

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)
        self.temp_dir.cleanup()

    def test_static_release_serves_spa_routes_without_hijacking_api_or_assets(self) -> None:
        static_dir = Path(self.temp_dir.name) / "web"
        replay_dir = static_dir / "replay"
        replay_dir.mkdir(parents=True)
        (static_dir / "index.html").write_text("<main>control-room</main>", encoding="utf-8")
        (replay_dir / "index.html").write_text("<main>synthetic-replay</main>", encoding="utf-8")
        client = TestClient(
            create_app(self.db_path, static_dir=static_dir),
            client=("127.0.0.1", 50001),
        )
        with client:
            self.assertEqual(client.get("/").text, "<main>control-room</main>")
            self.assertEqual(client.get("/control-room/runs/fixture").text, "<main>control-room</main>")
            self.assertEqual(client.get("/replay/").text, "<main>synthetic-replay</main>")
            self.assertEqual(client.get("/v1/scenarios").status_code, 200)
            missing_api = client.get("/v1/unknown")
            self.assertEqual(missing_api.status_code, 404)
            self.assertNotIn("control-room", missing_api.text)
            self.assertEqual(client.get("/assets/missing.js").status_code, 404)

    def test_hosted_profile_allows_only_configured_hostname_and_https_origin(self) -> None:
        app = create_app(
            self.db_path,
            runtime_mode="hosted",
            public_host="swapgrid-desk.onrender.com",
        )
        client = TestClient(
            app,
            base_url="https://swapgrid-desk.onrender.com",
            client=("198.51.100.24", 443),
        )
        with client:
            self.assertEqual(client.get("/healthz").json(), {"status": "ok"})
            same_origin = client.get(
                "/v1/scenarios",
                headers={"Origin": "https://swapgrid-desk.onrender.com"},
            )
            self.assertEqual(same_origin.status_code, 200)
            self.assertIn("secure", same_origin.headers.get("set-cookie", "").lower())
            self.assertEqual(
                client.get("/healthz", headers={"Origin": "https://attacker.example"}).status_code,
                403,
            )
            self.assertNotEqual(
                client.get("/healthz", headers={"Host": "attacker.example"}).status_code,
                200,
            )

    def test_origin_configuration_rejects_wildcards_and_non_origins(self) -> None:
        with self.assertRaisesRegex(ValueError, "exact HTTP"):
            create_app(self.db_path, web_origins=["*"])
        with self.assertRaisesRegex(ValueError, "exact HTTP"):
            create_app(self.db_path, web_origins=["https://example.test/path"])
        with self.assertRaisesRegex(ValueError, "exact DNS hostname"):
            create_app(self.db_path, runtime_mode="hosted", public_host="https://example.test")
        with self.assertRaisesRegex(ValueError, "exact private IP"):
            create_app(self.db_path, trusted_loopback_peers=["8.8.8.8"])
        with self.assertRaisesRegex(ValueError, "exact private IP"):
            create_app(self.db_path, trusted_loopback_peers=["172.22.0.0/16"])

    def test_live_round_slots_and_session_window_quotas_are_atomic(self) -> None:
        store = Store(self.db_path)
        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        deadline = (now + timedelta(seconds=12)).isoformat()
        session_id = "quota-session-fixture"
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
        budget_ids = [str(uuid.uuid4()) for _ in range(4)]
        for index, budget_id in enumerate(budget_ids):
            store.ensure_model_routing_budget(
                budget_id, session_id, 0, f"{index + 1:064x}", now_text, deadline,
            )

        def reserve(index: int):
            local = Store(self.db_path)
            try:
                return local.reserve_model_provider_attempt(
                    budget_id=budget_ids[index], session_id=session_id, role="market",
                    task_id=f"task-{index}", provider="groq", model="openai/gpt-oss-20b",
                    limits=limits, now=now,
                )
            except ProviderRoutingError as error:
                return error.reason

        with ThreadPoolExecutor(max_workers=3) as pool:
            first_wave = list(pool.map(reserve, range(3)))
        accepted = [index for index, value in enumerate(first_wave) if not isinstance(value, str)]
        denied = [value for value in first_wave if isinstance(value, str)]
        self.assertEqual(len(accepted), 2)
        self.assertEqual(denied, ["live_concurrency_limited"])

        for index in accepted:
            store.release_live_round(budget_ids[index], evaluation_round=False)
        third = reserve(first_wave.index("live_concurrency_limited"))
        self.assertNotIsInstance(third, str)
        store.release_live_round(budget_ids[first_wave.index("live_concurrency_limited")], evaluation_round=False)

        fourth = reserve(3)
        self.assertEqual(fourth, "live_quota_exhausted")
        with store.connection() as connection:
            counters = connection.execute(
                "SELECT attempts FROM model_daily_quotas WHERE quota_day = ?",
                (now.date().isoformat(),),
            ).fetchone()
            live_rounds = connection.execute(
                "SELECT COUNT(*) FROM live_round_reservations WHERE session_id = ?",
                (session_id,),
            ).fetchone()[0]
        self.assertEqual(counters["attempts"], 3)
        self.assertEqual(live_rounds, 3)

    def test_global_and_provider_daily_attempt_limits_are_persisted(self) -> None:
        store = Store(self.db_path)
        now = datetime.now(timezone.utc)
        deadline = (now + timedelta(seconds=12)).isoformat()
        limits = {
            "attempts_per_round": 8,
            "initial_calls_per_round": 4,
            "attempts_per_day": 2,
            "groq_attempts_per_day": 1,
            "cloudflare_attempts_per_day": 1,
            "gemini_attempts_per_day": 2,
            "rounds_per_session": 3,
            "session_window_seconds": 900,
            "max_concurrent_rounds": 2,
        }
        budget_ids = [str(uuid.uuid4()) for _ in range(4)]
        for index, budget_id in enumerate(budget_ids):
            store.ensure_model_routing_budget(
                budget_id, f"daily-session-{index}", 0, f"{index + 1:064x}",
                now.isoformat(), deadline,
            )

        def reserve(index: int, provider: str):
            try:
                return store.reserve_model_provider_attempt(
                    budget_id=budget_ids[index], session_id=f"daily-session-{index}",
                    role="market", task_id=f"daily-task-{index}", provider=provider,
                    model={
                        "groq": "openai/gpt-oss-20b",
                        "cloudflare": "@cf/openai/gpt-oss-20b",
                        "gemini": "gemini-3.5-flash-lite",
                    }[provider],
                    limits=limits, now=now,
                )
            except ProviderRoutingError as error:
                return error.reason

        groq_attempt = reserve(0, "groq")
        self.assertNotIsInstance(groq_attempt, str)
        store.release_live_round(budget_ids[0], evaluation_round=False)
        self.assertEqual(reserve(1, "groq"), "provider_daily_quota_exhausted")
        cloudflare_attempt = reserve(2, "cloudflare")
        self.assertNotIsInstance(cloudflare_attempt, str)
        store.release_live_round(budget_ids[2], evaluation_round=False)
        self.assertEqual(reserve(3, "gemini"), "daily_quota_exhausted")

        self.assertTrue(store.reserve_model_continuation(budget_ids[0], "market"))
        self.assertFalse(store.reserve_model_continuation(budget_ids[0], "market"))

    def test_provider_retry_after_zero_and_long_delay_persist_exact_cooldown(self) -> None:
        store = Store(self.db_path)
        limits = {
            "attempts_per_round": 8,
            "initial_calls_per_round": 4,
            "attempts_per_day": 120,
            "groq_attempts_per_day": 120,
            "cloudflare_attempts_per_day": 120,
            "rounds_per_session": 3,
            "session_window_seconds": 900,
            "max_concurrent_rounds": 2,
        }
        for provider, model, delay in (
            ("groq", "openai/gpt-oss-20b", 0.0),
            ("cloudflare", "@cf/openai/gpt-oss-20b", 172_800.0),
        ):
            now = datetime.now(timezone.utc)
            budget_id = str(uuid.uuid4())
            session_id = f"retry-after-{provider}"
            store.ensure_model_routing_budget(
                budget_id, session_id, 0, hashlib.sha256(provider.encode()).hexdigest(),
                now.isoformat(), (now + timedelta(seconds=12)).isoformat(),
            )
            reservation = store.reserve_model_provider_attempt(
                budget_id=budget_id, session_id=session_id, role="market",
                task_id=f"retry-after-{provider}", provider=provider, model=model,
                limits=limits, now=now,
            )
            expected = datetime.now(timezone.utc) + timedelta(seconds=delay)
            store.finish_model_provider_attempt(
                reservation, provider, "rate_limited", {}, 0, delay,
            )
            with store.connection() as connection:
                state = connection.execute(
                    "SELECT cooldown_until FROM model_provider_state WHERE provider = ?",
                    (provider,),
                ).fetchone()
            persisted = datetime.fromisoformat(str(state["cooldown_until"]))
            self.assertAlmostEqual((persisted - expected).total_seconds(), 0.0, delta=2.0)
            store.release_live_round(budget_id, evaluation_round=False)

    def test_round_initial_live_attempts_cover_each_role_once_with_four_call_cap(self) -> None:
        store = Store(self.db_path)
        now = datetime.now(timezone.utc)
        budget_id = str(uuid.uuid4())
        session_id = "four-role-initial-session"
        store.ensure_model_routing_budget(
            budget_id, session_id, 0, "e" * 64, now.isoformat(),
            (now + timedelta(seconds=12)).isoformat(),
        )
        limits = {
            "attempts_per_round": 8,
            "initial_calls_per_round": 4,
            "attempts_per_day": 120,
            "groq_attempts_per_day": 120,
            "rounds_per_session": 3,
            "session_window_seconds": 900,
            "max_concurrent_rounds": 2,
        }
        for role in ("market", "service", "health_capacity", "decision"):
            store.reserve_model_provider_attempt(
                budget_id=budget_id, session_id=session_id, role=role,
                task_id=f"initial-{role}", provider="groq", model="openai/gpt-oss-20b",
                limits=limits, now=now,
            )
        with store.connection() as connection:
            attempts = connection.execute(
                "SELECT role, attempt_kind FROM model_provider_attempts WHERE budget_id = ? "
                "ORDER BY attempt_index", (budget_id,),
            ).fetchall()
        self.assertEqual([(row["role"], row["attempt_kind"]) for row in attempts], [
            ("market", "initial"), ("service", "initial"),
            ("health_capacity", "initial"), ("decision", "initial"),
        ])

    def test_model_unavailable_disables_provider_and_persists_alert(self) -> None:
        store = Store(self.db_path)
        now = datetime.now(timezone.utc)
        budget_id = str(uuid.uuid4())
        store.ensure_model_routing_budget(
            budget_id, "model-alert-session", 0, "f" * 64, now.isoformat(),
            (now + timedelta(seconds=12)).isoformat(),
        )
        reservation = store.reserve_model_provider_attempt(
            budget_id=budget_id, session_id="model-alert-session", role="market",
            task_id="model-unavailable-test", provider="groq", model="missing-model",
            limits={
                "attempts_per_round": 8,
                "initial_calls_per_round": 4,
                "attempts_per_day": 120,
                "groq_attempts_per_day": 120,
                "rounds_per_session": 3,
                "session_window_seconds": 900,
                "max_concurrent_rounds": 2,
            },
            now=now,
        )
        store.finish_model_provider_attempt(
            reservation, "groq", "model_unavailable", {"total_tokens": None}, 7, None,
        )
        with store.connection() as connection:
            state = connection.execute(
                "SELECT disabled, alert_code FROM model_provider_state WHERE provider = 'groq'",
            ).fetchone()
            alert = connection.execute(
                "SELECT provider, code FROM model_route_alerts ORDER BY alert_id DESC LIMIT 1",
            ).fetchone()
            attempt = connection.execute(
                "SELECT status, latency_ms, usage_json FROM model_provider_attempts WHERE attempt_id = ?",
                (reservation.attempt_id,),
            ).fetchone()
        self.assertTrue(state["disabled"])
        self.assertEqual(state["alert_code"], "provider_model_unavailable")
        self.assertEqual((alert["provider"], alert["code"]), ("groq", "provider_model_unavailable"))
        self.assertEqual((attempt["status"], attempt["latency_ms"]), ("model_unavailable", 7))
        self.assertEqual(json.loads(attempt["usage_json"]), {"total_tokens": None})

    def test_exhausted_global_daily_quota_returns_deterministic_without_transport(self) -> None:
        run_id = self.create_run()
        today = datetime.now(timezone.utc).date().isoformat()
        with Store(self.db_path).transaction() as connection:
            connection.execute(
                "INSERT INTO model_daily_quotas(quota_day, attempts) VALUES (?, 120) "
                "ON CONFLICT(quota_day) DO UPDATE SET attempts = 120",
                (today,),
            )
        calls: list[str] = []

        def transport(request, timeout: float):
            calls.append(request.full_url)
            raise AssertionError("an exhausted global quota must fall back before HTTP")

        settings = {
            "MODEL_ROUTE": "groq,deterministic",
            "GROQ_ADVISOR_ENABLED": "true",
            "GROQ_API_KEY": "fake-quota-test-key",
        }
        client = self.new_client(create_app(self.db_path, provider_transport=transport))
        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            with client:
                response = client.post(f"/v1/runs/{run_id}/market-assessment", json={})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["availability"], "DETERMINISTIC")
        self.assertEqual(result["fallback_reason"], "daily_quota_exhausted")
        self.assertEqual(calls, [])

    def test_storage_profile_rejects_missing_or_mixed_database_configuration(self) -> None:
        with self.assertRaises(ValueError):
            Store(profile="postgres")
        with self.assertRaises(ValueError):
            Store(profile="postgres", database_url="sqlite:///runs.sqlite3")
        with self.assertRaises(ValueError):
            Store(profile="sqlite", database_url="postgresql://localhost/swapgrid")

    def create_run(self) -> str:
        response = self.client.post(
            "/v1/runs", json={"scenario_id": "appendix-a", "version": "2.0"}
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["run_id"]

    def new_client(self, app):
        client = ReceiptTestClient(app, client=("127.0.0.1", 50000))
        session_token = self.client.cookies.get("swapgrid_session")
        if session_token:
            client.cookies.set("swapgrid_session", session_token)
        return client

    def post_decision(self, run_id: str, candidate: dict[str, object]):
        return self.client.post(f"/v1/runs/{run_id}/decision", json={
            "snapshot_version": candidate["snapshot_version"],
            "candidate_set_id": candidate["candidate_set_id"],
            "candidate_ids": candidate["candidate_ids"],
            "candidate_hashes": candidate["candidate_hashes"],
            "input_hash": candidate["input_hash"],
            "candidate_set_hash": candidate["candidate_set_hash"],
        })

    def test_s07_model_unavailable_latches_validated_hold_and_only_clean_round_recovers(self) -> None:
        run_id = self.create_run()
        planned = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(planned.status_code, 201, planned.text)
        candidate_set = planned.json()
        quote = self.issue_decision(run_id, candidate_set)
        self.assertEqual(quote["decision"], "QUOTE")

        def unavailable(_router, _role, _payload, _schema, _prompt, validate, fallback):
            content = fallback()
            validate(content)
            return DeterministicAssessmentCompletion(content, "provider_unavailable")

        before = self.client.get(f"/v1/runs/{run_id}").json()
        with patch("api._routed_completion", side_effect=unavailable):
            response = self.client.post(f"/v1/runs/{run_id}/evaluation-round", json={})

        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["safety_fallback"], {
            "mode": "HOLD",
            "effective_export_kw": 0.0,
            "reason_code": "MODEL_UNAVAILABLE",
            "message": "No model provider completed the assessment. Dispatch is held at zero export until a new evaluation succeeds.",
        })
        decision_role = next(item for item in result["roles"] if item["role"] == "decision")
        self.assertEqual(decision_role["brief"]["assessment"]["decision"], "ABSTAIN")
        self.assertEqual(decision_role["brief"]["assessment"]["reason_codes"], ["MODEL_UNAVAILABLE"])
        self.assertIsNone(decision_role["brief"]["assessment"]["selected_candidate_id"])
        self.assertEqual(
            self.client.get(f"/v1/runs/{run_id}/evaluation-round").json()["round"]["safety_fallback"],
            result["safety_fallback"],
        )
        blocked_plan = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        blocked_quote = self.post_decision(run_id, candidate_set)
        blocked_step = self.client.post_raw(f"/v1/runs/{run_id}/step", json={
            "expected_version": 0, "idempotency_key": "s07-model-unavailable-step",
        })
        self.assertEqual((blocked_plan.status_code, blocked_quote.status_code, blocked_step.status_code),
                         (409, 409, 409))
        self.assertTrue(all(item.json()["code"] == "model_unavailable_hold" for item in (
            blocked_plan, blocked_quote, blocked_step,
        )))
        after = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(after["snapshot_version"], before["snapshot_version"])
        self.assertEqual(after["cursor"], before["cursor"])
        self.assertEqual(after["ledger"], [])
        with Store(self.db_path).connection() as connection:
            self.assertEqual(connection.execute(
                "SELECT status FROM decision_quotes WHERE decision_id = ?", (quote["decision_id"],),
            ).fetchone()[0], "invalidated")
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM commands WHERE run_id = ? AND operation = 'step'",
                (run_id,),
            ).fetchone()[0], 0)

        event = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "site.export_limit_reduced", "expected_version": 0,
            "idempotency_key": "s07-model-recovery-snapshot", "site_export_kw": 2.0,
        })
        self.assertEqual(event.status_code, 200, event.text)
        still_blocked = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(still_blocked.status_code, 409)

        def disabled_provider(_router, _role, _payload, _schema, _prompt, validate, fallback):
            content = fallback()
            validate(content)
            return DeterministicAssessmentCompletion(content, "provider_disabled")

        with patch("api._routed_completion", side_effect=disabled_provider):
            disabled_round = self.client.post(f"/v1/runs/{run_id}/evaluation-round", json={})
        self.assertEqual(disabled_round.status_code, 200, disabled_round.text)
        self.assertEqual(disabled_round.json()["safety_fallback"]["reason_code"], "MODEL_UNAVAILABLE")
        self.assertEqual(self.client.post(f"/v1/runs/{run_id}/plan", json={}).status_code, 409)
        second_event = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "site.export_limit_reduced", "expected_version": 1,
            "idempotency_key": "s07-model-recovery-snapshot-again", "site_export_kw": 1.5,
        })
        self.assertEqual(second_event.status_code, 200, second_event.text)

        def healthy_provider(_router, role, payload, _schema, _prompt, validate, fallback):
            content = fallback()
            validate(content)
            return ProviderCompletion(
                content, "groq", "openai/gpt-oss-20b", False,
                task_id=f"stub-{role}", input_version=payload["snapshot_version"],
                input_hash=payload["input_hash"],
            )

        with patch("api._routed_completion", side_effect=healthy_provider):
            recovered = self.client.post(f"/v1/runs/{run_id}/evaluation-round", json={})
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertIsNone(recovered.json()["safety_fallback"])
        allowed_plan = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(allowed_plan.status_code, 201, allowed_plan.text)

    def test_s07_non_unavailability_fallback_reason_does_not_latch_hold(self) -> None:
        run_id = self.create_run()

        def invalid_output(_router, _role, _payload, _schema, _prompt, validate, fallback):
            content = fallback()
            validate(content)
            return DeterministicAssessmentCompletion(content, "invalid_response")

        with patch("api._routed_completion", side_effect=invalid_output):
            response = self.client.post(f"/v1/runs/{run_id}/evaluation-round", json={})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()["safety_fallback"])
        self.assertEqual(
            self.client.post(f"/v1/runs/{run_id}/plan", json={}).status_code, 201,
        )

    def issue_decision(self, run_id: str, candidate: dict[str, object]) -> dict[str, object]:
        response = self.post_decision(run_id, candidate)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_decision_quote_is_local_read_only_and_bound_to_the_planner_candidate(self) -> None:
        run_id = self.create_run()
        planned = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(planned.status_code, 201, planned.text)
        candidate = planned.json()
        self.assertEqual(candidate["contract_version"], "mpc-candidate-set.v2")
        self.assertNotIn("candidate_id", candidate)
        self.assertNotIn("plan", candidate)
        self.assertEqual(len(candidate["candidate_ids"]), 2)
        self.assertEqual(len(candidate["candidates"]), 2)
        self.assertEqual(set(candidate["candidate_hashes"]), set(candidate["candidate_ids"]))
        self.assertEqual(
            candidate["candidate_set_hash"],
            _decision_candidate_set_hash(
                candidate["candidate_set_id"], candidate["snapshot_version"], candidate["input_hash"],
                candidate["candidate_ids"], candidate["candidate_hashes"],
            ),
        )
        before = self.client.get(f"/v1/runs/{run_id}").json()
        trace_before = self.client.get(f"/v1/runs/{run_id}/trace").json()
        emitted = next(item for item in trace_before["items"]
                       if item["type"] == "plan.set_created")
        self.assertEqual(emitted["details"]["candidate_set_id"], candidate["candidate_set_id"])
        self.assertEqual(emitted["details"]["candidate_ids"], candidate["candidate_ids"])

        with patch("provider_routing.ProviderRouter.complete") as external_client:
            response = self.post_decision(run_id, candidate)
            repeated = self.post_decision(run_id, candidate)
            external_client.assert_not_called()

        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result, repeated.json())
        self.assertEqual(result["contract_version"], "decision-agent.v2")
        self.assertEqual(result["source"], "LOCAL_DETERMINISTIC_POLICY")
        self.assertIn(result["status"], {"OK", "DEGRADED"})
        self.assertEqual(result["decision"], "QUOTE")
        self.assertTrue(result["preview_only"])
        self.assertEqual(result["snapshot_version"], candidate["snapshot_version"])
        self.assertEqual(result["input_hash"], candidate["input_hash"])
        self.assertEqual(result["candidate_set_id"], candidate["candidate_set_id"])
        self.assertEqual(result["candidate_ids"], candidate["candidate_ids"])
        self.assertEqual(result["candidate_set_hash"], candidate["candidate_set_hash"])
        self.assertIn(result["candidate_id"], candidate["candidate_ids"])
        self.assertEqual(result["candidate_hash"], candidate["candidate_hashes"][result["candidate_id"]])
        self.assertEqual(result["candidate_count"], 2)
        self.assertEqual(len(result["decision_id"]), 36)
        self.assertIn(result["recommended_action"], {"BUY", "HOLD", "SELL"})
        self.assertIn("PHYSICAL_VALIDATED", result["reason_codes"])
        self.assertIn("SERVICE_PRIORITY", result["reason_codes"])
        self.assertIn("ADJUSTED_MARGIN", result["reason_codes"])
        self.assertIn("QUOTE_ONLY", result["reason_codes"])
        evidence_ids = {item["evidence_id"] for item in result["evidence"]}
        self.assertIn("decision.snapshot.version", evidence_ids)
        evidence = {item["evidence_id"]: item["value"] for item in result["evidence"]}
        self.assertEqual(evidence["decision.snapshot.version"], candidate["snapshot_version"])
        selected_margin = evidence[f"decision.candidate.{result['candidate_id']}.margin_brl"]
        self.assertEqual(result["status"], "DEGRADED" if selected_margin < -1e-9 else "OK")
        selected_option = next(
            item for item in candidate["candidates"]
            if item["candidate_id"] == result["candidate_id"]
        )
        self.assertEqual(selected_option["candidate_hash"], result["candidate_hash"])
        self.assertEqual(
            evidence[f"decision.candidate.{result['candidate_id']}.action"],
            result["recommended_action"],
        )
        for candidate_id in candidate["candidate_ids"]:
            self.assertIn(f"decision.candidate.{candidate_id}.physical", evidence_ids)
            self.assertIn(f"decision.candidate.{candidate_id}.margin_brl", evidence_ids)
        self.assertTrue(all(item.startswith("decision.") for item in evidence_ids))
        self.assertNotIn("provider", result)
        self.assertNotIn("model", result)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), before)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}/trace").json(), trace_before)

        connection = sqlite3.connect(self.db_path)
        try:
            status = connection.execute(
                "SELECT status FROM candidates WHERE candidate_id = ?",
                (result["candidate_id"],),
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(status, "valid")
        connection = sqlite3.connect(self.db_path)
        try:
            quote_status, quote_set_id = connection.execute(
                "SELECT status, candidate_set_id FROM decision_quotes WHERE decision_id = ?",
                (result["decision_id"],),
            ).fetchone()
            set_status = connection.execute(
                "SELECT status FROM candidate_sets WHERE candidate_set_id = ?",
                (quote_set_id,),
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(quote_status, "issued")
        self.assertEqual(quote_set_id, candidate["candidate_set_id"])
        self.assertEqual(set_status, "valid")
        with closing(sqlite3.connect(self.db_path)) as connection:
            memberships = connection.execute(
                "SELECT candidate_set_id FROM candidates WHERE candidate_id IN (?, ?)",
                tuple(candidate["candidate_ids"]),
            ).fetchall()
        self.assertEqual(len(memberships), 2)
        self.assertEqual({row[0] for row in memberships}, {candidate["candidate_set_id"]})

    def test_decision_prioritizes_service_feasibility_over_margin(self) -> None:
        run_id = self.create_run()
        planned = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(planned.status_code, 201, planned.text)
        candidate_set = planned.json()

        # Synthetic first-action service checks isolate the ordering rule: the
        # profitable option is infeasible, while the lower-margin option passes.
        with patch(
            "api._preview_mpc_action",
            side_effect=[
                SimpleNamespace(service_feasible=False),
                SimpleNamespace(service_feasible=True),
            ],
        ):
            result = self.post_decision(run_id, candidate_set).json()

        self.assertEqual(result["candidate_id"], candidate_set["candidate_ids"][1])
        self.assertEqual(result["recommended_action"], "BUY")
        self.assertEqual(result["status"], "DEGRADED")
        evidence = {item["evidence_id"]: item["value"] for item in result["evidence"]}
        self.assertFalse(evidence[f"decision.candidate.{candidate_set['candidate_ids'][0]}.service"])
        self.assertTrue(evidence[f"decision.candidate.{candidate_set['candidate_ids'][1]}.service"])
        self.assertIn("SERVICE_PRIORITY", result["reason_codes"])

    def test_decision_tie_uses_stable_candidate_order_not_random_ids(self) -> None:
        service_first = {
            "candidate_id": "ffffffff-ffff-4fff-8fff-ffffffffffff",
            "criterion_id": "SERVICE_CONSERVATIVE",
            "service_profile": ((1, 0.0),),
            "margin": 0.0,
            "cycling_kwh": 0.0,
            "mode_changes": 0,
        }
        adjusted_margin = {
            **service_first,
            "candidate_id": "00000000-0000-4000-8000-000000000000",
            "criterion_id": "ADJUSTED_MARGIN",
        }

        selected = _select_decision_candidate([service_first, adjusted_margin])

        self.assertEqual(selected["criterion_id"], "SERVICE_CONSERVATIVE")

    def test_decision_abstains_for_stale_unemitted_or_unbound_candidate_sets(self) -> None:
        run_id = self.create_run()
        other_run_id = self.create_run()
        planned = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(planned.status_code, 201, planned.text)
        candidate = planned.json()

        bad_set = dict(candidate)
        bad_set["candidate_set_hash"] = "0" * 64
        rejected_hash = self.post_decision(run_id, bad_set).json()
        self.assertEqual(rejected_hash["status"], "ABSTAIN")
        self.assertEqual(rejected_hash["fallback_code"], "INVALID_CANDIDATE_SET")
        self.assertIsNone(rejected_hash["candidate_id"])

        other_run = self.post_decision(other_run_id, candidate).json()
        self.assertEqual(other_run["status"], "ABSTAIN")
        self.assertEqual(other_run["fallback_code"], "CANDIDATE_NOT_EMITTED")
        self.assertIsNone(other_run["candidate_id"])

        event = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "pack.availability_changed",
            "expected_version": 0,
            "idempotency_key": "decision-stale-event",
            "pack_id": "C",
            "available": False,
        })
        self.assertEqual(event.status_code, 200, event.text)
        trace_before = self.client.get(f"/v1/runs/{run_id}/trace").json()
        stale = self.post_decision(run_id, candidate).json()
        self.assertEqual(stale["status"], "ABSTAIN")
        self.assertEqual(stale["fallback_code"], "STALE_PLAN")
        self.assertEqual(stale["reason_codes"], ["STALE_SNAPSHOT"])
        self.assertEqual(stale["snapshot_version"], 1)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}/trace").json(), trace_before)

        invalid_request = self.client.post(f"/v1/runs/{run_id}/decision", json={
            "snapshot_version": 1,
            "candidate_ids": candidate["candidate_ids"],
            "input_hash": candidate["input_hash"],
            "candidate_set_hash": candidate["candidate_set_hash"],
            "export_kw": 99,
        })
        self.assertEqual(invalid_request.status_code, 422)

    def test_decision_rejects_candidates_combined_from_separate_plan_emissions(self) -> None:
        run_id = self.create_run()
        first_response = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        second_response = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(first_response.status_code, 201, first_response.text)
        self.assertEqual(second_response.status_code, 201, second_response.text)
        first = first_response.json()
        second = second_response.json()
        self.assertNotEqual(first["candidate_set_id"], second["candidate_set_id"])

        combined = dict(first)
        second_id = second["candidate_ids"][0]
        combined["candidate_ids"] = [first["candidate_ids"][0], second_id]
        combined["candidate_hashes"] = {
            first["candidate_ids"][0]: first["candidate_hashes"][first["candidate_ids"][0]],
            second_id: second["candidate_hashes"][second_id],
        }
        combined["candidate_set_hash"] = _decision_candidate_set_hash(
            combined["candidate_set_id"],
            combined["snapshot_version"], combined["input_hash"],
            combined["candidate_ids"], combined["candidate_hashes"],
        )
        result = self.post_decision(run_id, combined).json()

        self.assertEqual(result["status"], "ABSTAIN")
        self.assertEqual(result["fallback_code"], "INVALID_CANDIDATE_SET")
        self.assertEqual(result["reason_codes"], ["CANDIDATE_SET_INVALID"])
        self.assertIsNone(result["candidate_id"])
        self.assertIsNone(result["recommended_action"])

    def test_decision_falls_back_when_stored_candidate_fails_validation(self) -> None:
        run_id = self.create_run()
        planned = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(planned.status_code, 201, planned.text)
        candidate = planned.json()
        selected_candidate = candidate["candidates"][0]
        tampered = dict(selected_candidate)
        tampered["plan"] = dict(selected_candidate["plan"])
        # Retain the candidate envelope but alter the plan that the digest binds.
        tampered["plan"]["action"] = dict(tampered["plan"]["action"])
        tampered["plan"]["action"]["export_kw"] = 99.0
        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute(
                "UPDATE candidates SET candidate_json = ? WHERE candidate_id = ?",
                (json.dumps({key: value for key, value in tampered.items()
                             if key not in {"candidate_id", "candidate_hash"}}),
                 selected_candidate["candidate_id"]),
            )
            connection.commit()
        finally:
            connection.close()

        result = self.post_decision(run_id, candidate).json()
        self.assertEqual(result["status"], "ABSTAIN")
        self.assertEqual(result["fallback_code"], "INVALID_PLAN")
        self.assertEqual(result["reason_codes"], ["CANDIDATE_INVALID"])
        self.assertIsNone(result["candidate_id"])
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["ledger"], [])

    def test_decision_abstains_without_export_approval_when_service_is_infeasible(self) -> None:
        run_id = self.create_run()
        event = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "pack.availability_changed",
            "expected_version": 0,
            "idempotency_key": "decision-unavailable-reserved-pack",
            "pack_id": "A",
            "available": False,
        })
        self.assertEqual(event.status_code, 200, event.text)
        planned = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(planned.status_code, 201, planned.text)
        before = self.client.get(f"/v1/runs/{run_id}").json()
        trace_before = self.client.get(f"/v1/runs/{run_id}/trace").json()

        result = self.post_decision(run_id, planned.json()).json()
        self.assertEqual(result["status"], "ABSTAIN")
        self.assertEqual(result["fallback_code"], "ALL_CANDIDATES_INFEASIBLE")
        self.assertEqual(result["reason_codes"], ["ALL_CANDIDATES_INFEASIBLE"])
        self.assertIsNone(result["candidate_id"])
        evidence = {item["evidence_id"]: item["value"] for item in result["evidence"]}
        for candidate_id in planned.json()["candidate_ids"]:
            self.assertFalse(evidence[f"decision.candidate.{candidate_id}.service"])
            self.assertFalse(evidence[
                f"decision.candidate.{candidate_id}.reservation.swap-a.assigned_pack_eligible"
            ])
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), before)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}/trace").json(), trace_before)

    def test_decision_abstains_when_first_action_service_preview_is_infeasible(self) -> None:
        run_id = self.create_run()
        planned = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(planned.status_code, 201, planned.text)
        candidate = planned.json()

        with patch("api._preview_mpc_action", return_value=SimpleNamespace(service_feasible=False)):
            result = self.post_decision(run_id, candidate).json()

        self.assertEqual(result["status"], "ABSTAIN")
        self.assertEqual(result["fallback_code"], "ALL_CANDIDATES_INFEASIBLE")
        self.assertEqual(result["reason_codes"], ["ALL_CANDIDATES_INFEASIBLE"])
        self.assertIsNone(result["candidate_id"])
        self.assertIsNone(result["recommended_action"])
        evidence = {item["evidence_id"]: item["value"] for item in result["evidence"]}
        for candidate_id in candidate["candidate_ids"]:
            self.assertFalse(evidence[f"decision.candidate.{candidate_id}.service"])
            self.assertFalse(evidence[
                f"decision.candidate.{candidate_id}.first_action_service"
            ])

    def test_decision_rejects_repeated_candidate_ids(self) -> None:
        run_id = self.create_run()
        planned = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(planned.status_code, 201, planned.text)
        candidate = planned.json()
        duplicated = self.client.post(f"/v1/runs/{run_id}/decision", json={
            "snapshot_version": candidate["snapshot_version"],
            "candidate_set_id": candidate["candidate_set_id"],
            "candidate_ids": [candidate["candidate_ids"][0], candidate["candidate_ids"][0]],
            "candidate_hashes": {candidate["candidate_ids"][0]: candidate["candidate_hashes"][candidate["candidate_ids"][0]]},
            "input_hash": candidate["input_hash"],
            "candidate_set_hash": candidate["candidate_set_hash"],
        })
        self.assertEqual(duplicated.status_code, 422)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["ledger"], [])

    def test_plan_deduplicates_identical_first_actions_before_persisting(self) -> None:
        run_id = self.create_run()

        def duplicate_first_action(data):
            original = plan_mpc_candidate_set(data)
            first = original.candidates[0]
            duplicate = PlannedCandidate(
                "ADJUSTED_MARGIN", "Duplicate margin profile",
                "Synthetic duplicate used to exercise API set validation.", first.plan,
            )
            return MPCPlanSet((first, duplicate), original.omissions)

        with patch("api.plan_mpc_candidate_set", side_effect=duplicate_first_action):
            planned = self.client.post(f"/v1/runs/{run_id}/plan", json={})

        self.assertEqual(planned.status_code, 201, planned.text)
        result = planned.json()
        self.assertEqual(result["candidate_count"], 1)
        self.assertEqual(len(result["candidate_ids"]), 1)
        duplicate = next(item for item in result["omissions"]
                         if item["reason_code"] == "DUPLICATE_FIRST_ACTION")
        self.assertEqual(duplicate["criterion_id"], "ADJUSTED_MARGIN")
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM candidates WHERE candidate_set_id = ?",
                (result["candidate_set_id"],),
            ).fetchone()[0], 1)

    def test_plan_rechecks_input_hash_inside_persistence_transaction(self) -> None:
        run_id = self.create_run()

        def change_snapshot_without_version(data):
            result = plan_mpc_candidate_set(data)
            connection = sqlite3.connect(self.db_path)
            try:
                row = connection.execute(
                    "SELECT state_json FROM runs WHERE run_id = ?", (run_id,),
                ).fetchone()
                state = json.loads(row[0])
                state["packs"][-1]["available"] = False
                connection.execute(
                    "UPDATE runs SET state_json = ? WHERE run_id = ?",
                    (json.dumps(state), run_id),
                )
                connection.commit()
            finally:
                connection.close()
            return result

        with patch("api.plan_mpc_candidate_set", side_effect=change_snapshot_without_version):
            response = self.client.post(f"/v1/runs/{run_id}/plan", json={})

        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["code"], "version_conflict")
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM candidate_sets WHERE run_id = ?", (run_id,),
            ).fetchone()[0], 0)

    def test_solver_budget_failure_is_visible_and_leaves_no_partial_plan(self) -> None:
        run_id = self.create_run()
        failure = PlanningError("TIME_LIMIT", 1234)
        with patch("api.plan_mpc_candidate_set", side_effect=failure):
            response = self.client.post(f"/v1/runs/{run_id}/plan", json={})

        self.assertEqual(response.status_code, 503, response.text)
        body = response.json()
        self.assertEqual(body["code"], "solver_budget_exceeded")
        self.assertTrue(body["retryable"])
        self.assertEqual(body["details"]["solver"], {
            "status": "TIME_LIMIT",
            "elapsed_ms": 1234,
            "time_limit_ms": 2000,
        })
        self.assertNotIn("solver", body["message"])

        snapshot = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(snapshot["ledger"], [])
        trace = self.client.get(f"/v1/runs/{run_id}/trace").json()
        failed = [item for item in trace["items"] if item["type"] == "planner.unavailable"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["details"]["code"], "solver_budget_exceeded")
        self.assertEqual(failed[0]["details"]["solver"], body["details"]["solver"])

        with closing(sqlite3.connect(self.db_path)) as connection:
            for table in ("candidate_sets", "candidates", "decision_quotes"):
                self.assertEqual(connection.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE run_id = ?", (run_id,),
                ).fetchone()[0], 0, table)

    def test_s05_site_export_limit_event_invalidates_and_replans_before_ledger(self) -> None:
        run_id = self.create_run()
        forecast = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "forecast.corrected",
            "expected_version": 0,
            "idempotency_key": "s05-profitable-current-window",
            "start_offset": 0,
            "buy_prices_brl_per_kwh": [0.35],
            "sell_prices_brl_per_kwh": [10.0],
        })
        self.assertEqual(forecast.status_code, 200, forecast.text)

        before_plan_response = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(before_plan_response.status_code, 201, before_plan_response.text)
        before_plan = before_plan_response.json()
        before_decision = self.issue_decision(run_id, before_plan)
        selected_old = next(
            item for item in before_plan["candidates"]
            if item["candidate_id"] == before_decision["candidate_id"]
        )
        self.assertGreater(selected_old["plan"]["action"]["export_kw"], 0.5)

        reduction_body = {
            "type": "site.export_limit_reduced",
            "expected_version": 1,
            "idempotency_key": "s05-site-limit-reduction",
            "site_export_kw": 0.5,
        }
        reduced = self.client.post(f"/v1/runs/{run_id}/events", json=reduction_body)
        self.assertEqual(reduced.status_code, 200, reduced.text)
        updated = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(updated["snapshot_version"], 2)
        self.assertEqual(updated["site_export_kw"], 0.5)
        self.assertEqual(updated["ledger"], [])

        repeated = self.client.post(f"/v1/runs/{run_id}/events", json=reduction_body)
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["snapshot_version"], 2)
        trace = self.client.get(f"/v1/runs/{run_id}/trace").json()["items"]
        self.assertEqual(
            sum(item["type"] == "site.export_limit_reduced" for item in trace), 1,
        )
        event_trace = next(item for item in trace if item["type"] == "site.export_limit_reduced")
        self.assertEqual(event_trace["snapshot_version"], 2)
        self.assertEqual(event_trace["details"]["payload"]["site_export_kw"], 0.5)

        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute(
                "SELECT status FROM candidate_sets WHERE candidate_set_id = ?",
                (before_plan["candidate_set_id"],),
            ).fetchone()[0], "invalidated")
            self.assertEqual(connection.execute(
                "SELECT status FROM candidates WHERE candidate_id = ?",
                (before_decision["candidate_id"],),
            ).fetchone()[0], "invalidated")
            self.assertEqual(connection.execute(
                "SELECT status FROM decision_quotes WHERE decision_id = ?",
                (before_decision["decision_id"],),
            ).fetchone()[0], "invalidated")

        stale_step = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 2,
            "idempotency_key": "s05-stale-over-cap-choice",
            "decision_id": before_decision["decision_id"],
            "candidate_id": before_decision["candidate_id"],
        })
        self.assertEqual(stale_step.status_code, 409, stale_step.text)
        self.assertEqual(stale_step.json()["code"], "stale_decision")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["ledger"], [])

        increase = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "site.export_limit_reduced",
            "expected_version": 2,
            "idempotency_key": "s05-reject-increase",
            "site_export_kw": 1.5,
        })
        self.assertEqual(increase.status_code, 422, increase.text)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["snapshot_version"], 2)

        after_plan_response = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(after_plan_response.status_code, 201, after_plan_response.text)
        after_plan = after_plan_response.json()
        self.assertTrue(after_plan["candidates"])
        self.assertTrue(all(
            item["plan"]["action"]["export_kw"] <= 0.5 + 1e-9
            for item in after_plan["candidates"]
        ))
        after_decision = self.issue_decision(run_id, after_plan)
        selected_new = next(
            item for item in after_plan["candidates"]
            if item["candidate_id"] == after_decision["candidate_id"]
        )
        self.assertLessEqual(selected_new["plan"]["action"]["export_kw"], 0.5 + 1e-9)
        committed = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 2,
            "idempotency_key": "s05-commit-under-new-limit",
            "decision_id": after_decision["decision_id"],
            "candidate_id": after_decision["candidate_id"],
        })
        self.assertEqual(committed.status_code, 200, committed.text)
        self.assertLessEqual(committed.json()["ledger_entry"]["export_kw"], 0.5 + 1e-9)
        final = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(final["snapshot_version"], 3)
        self.assertEqual(final["site_export_kw"], 0.5)
        self.assertEqual(len(final["ledger"]), 1)
        self.assertLessEqual(final["ledger"][0]["export_kw"], final["site_export_kw"] + 1e-9)

    def test_s07_expired_telemetry_persists_invalidates_and_forces_zero_export(self) -> None:
        run_id = self.create_run()
        forecast = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "forecast.corrected",
            "expected_version": 0,
            "idempotency_key": "s07-profitable-current-window",
            "start_offset": 0,
            "buy_prices_brl_per_kwh": [0.35],
            "sell_prices_brl_per_kwh": [10.0],
        })
        self.assertEqual(forecast.status_code, 200, forecast.text)

        old_plan_response = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(old_plan_response.status_code, 201, old_plan_response.text)
        old_plan = old_plan_response.json()
        old_decision = self.issue_decision(run_id, old_plan)
        old_candidate = next(
            item for item in old_plan["candidates"]
            if item["candidate_id"] == old_decision["candidate_id"]
        )
        self.assertGreater(old_candidate["plan"]["action"]["export_kw"], 0.5)

        expiry_body = {
            "type": "telemetry.expired",
            "expected_version": 1,
            "idempotency_key": "s07-operator-telemetry-expired",
        }
        expired = self.client.post(f"/v1/runs/{run_id}/events", json=expiry_body)
        self.assertEqual(expired.status_code, 200, expired.text)
        updated = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(updated["snapshot_version"], 2)
        self.assertTrue(updated["telemetry_expired"])
        self.assertEqual(updated["site_export_kw"], 3.0)
        self.assertEqual(updated["effective_site_export_kw"], 0.0)
        self.assertEqual(updated["fallback_reason"], "telemetry_expired")
        self.assertEqual(updated["ledger"], [])

        retried = self.client.post(f"/v1/runs/{run_id}/events", json=expiry_body)
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(retried.json(), expired.json(),
                         f"retry={retried.text}; first={expired.text}")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["snapshot_version"], 2)
        trace = self.client.get(f"/v1/runs/{run_id}/trace").json()["items"]
        expiry_events = [item for item in trace if item["type"] == "telemetry.expired"]
        self.assertEqual(len(expiry_events), 1)
        self.assertEqual(expiry_events[0]["snapshot_version"], 2)
        self.assertEqual(expiry_events[0]["details"]["fallback_mode"], "EXPORT_ZERO")
        self.assertEqual(expiry_events[0]["details"]["fallback_reason"], "telemetry_expired")
        self.assertTrue(expiry_events[0]["details"]["synthetic_scenario_event"])

        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute(
                "SELECT status FROM candidate_sets WHERE candidate_set_id = ?",
                (old_plan["candidate_set_id"],),
            ).fetchone()[0], "invalidated")
            self.assertEqual(connection.execute(
                "SELECT status FROM candidates WHERE candidate_id = ?",
                (old_decision["candidate_id"],),
            ).fetchone()[0], "invalidated")
            self.assertEqual(connection.execute(
                "SELECT status FROM decision_quotes WHERE decision_id = ?",
                (old_decision["decision_id"],),
            ).fetchone()[0], "invalidated")

        stale_step = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 2,
            "idempotency_key": "s07-reject-pre-expiry-decision",
            "decision_id": old_decision["decision_id"],
            "candidate_id": old_decision["candidate_id"],
        })
        self.assertEqual(stale_step.status_code, 409, stale_step.text)
        self.assertEqual(stale_step.json()["code"], "stale_decision")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["ledger"], [])

        new_plan_response = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(new_plan_response.status_code, 201, new_plan_response.text)
        new_plan = new_plan_response.json()
        self.assertTrue(new_plan["candidates"])
        self.assertTrue(all(
            item["plan"]["action"]["export_kw"] == 0.0
            for item in new_plan["candidates"]
        ))
        self.assertTrue(all(
            item["service"]["first_action_feasible"]
            and item["service"]["reservation_feasible_count"]
            == item["service"]["reservation_count"]
            for item in new_plan["candidates"]
        ))
        new_decision = self.issue_decision(run_id, new_plan)
        committed = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 2,
            "idempotency_key": "s07-commit-zero-export-plan",
            "decision_id": new_decision["decision_id"],
            "candidate_id": new_decision["candidate_id"],
        })
        self.assertEqual(committed.status_code, 200, committed.text)
        self.assertEqual(committed.json()["ledger_entry"]["export_kw"], 0.0)
        self.assertTrue(committed.json()["ledger_entry"]["service_feasible"])
        final = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(final["snapshot_version"], 3)
        self.assertEqual(final["effective_site_export_kw"], 0.0)
        self.assertEqual(len(final["ledger"]), 1)

        reopened = self.new_client(create_app(self.db_path))
        persisted = reopened.get(f"/v1/runs/{run_id}").json()
        self.assertTrue(persisted["telemetry_expired"])
        self.assertEqual(persisted["fallback_reason"], "telemetry_expired")
        self.assertEqual(persisted["ledger"][0]["export_kw"], 0.0)

    def test_s07_infeasible_firm_reservation_abstains_without_side_effects(self) -> None:
        run_id = self.create_run()
        created = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "reservation.created",
            "expected_version": 0,
            "idempotency_key": "s07-unreachable-firm-reservation",
            "reservation_id": "swap-tight-deadline",
            "family": "Y",
            "due_at": "17:15",
            "min_energy_kwh": 4.0,
            "pack_id": "C",
        })
        self.assertEqual(created.status_code, 200, created.text)
        before_plan = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(before_plan["snapshot_version"], 1)
        self.assertEqual(before_plan["cursor"], 0)
        self.assertEqual(before_plan["ledger"], [])
        reservation = next(item for item in before_plan["reservations"]
                           if item["id"] == "swap-tight-deadline")
        self.assertEqual(reservation["pack_id"], "C")
        self.assertEqual(reservation["min_energy_kwh"], 4.0)

        planned = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(planned.status_code, 201, planned.text)
        candidate_set = planned.json()
        self.assertTrue(candidate_set["candidates"])
        for candidate in candidate_set["candidates"]:
            impossible = next(
                item for item in candidate["plan"]["reservations"]
                if item["reservation_id"] == "swap-tight-deadline"
            )
            self.assertFalse(impossible["feasible"])
            self.assertGreater(impossible["shortfall_kwh"], 0)
            self.assertEqual(candidate["plan"]["action"]["export_kw"], 0)

        state_before_decision = self.client.get(f"/v1/runs/{run_id}").json()
        trace_before_decision = self.client.get(f"/v1/runs/{run_id}/trace").json()["items"]
        decision = self.post_decision(run_id, candidate_set)
        self.assertEqual(decision.status_code, 200, decision.text)
        self.assertEqual(decision.json()["status"], "ABSTAIN")
        self.assertEqual(
            decision.json()["fallback_code"], "ALL_CANDIDATES_INFEASIBLE",
        )
        self.assertEqual(
            decision.json()["reason_codes"], ["ALL_CANDIDATES_INFEASIBLE"],
        )
        self.assertIsNone(decision.json()["decision_id"])
        self.assertIsNone(decision.json()["candidate_id"])
        self.assertEqual(
            self.client.get(f"/v1/runs/{run_id}").json(), state_before_decision,
        )
        final_trace = self.client.get(f"/v1/runs/{run_id}/trace").json()["items"]
        self.assertEqual(final_trace, trace_before_decision)
        self.assertFalse(any(item["type"] == "step.committed" for item in final_trace))
        with Store(self.db_path).connection() as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM decision_quotes WHERE run_id = ?", (run_id,),
            ).fetchone()[0], 0)
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM commands WHERE run_id = ? AND operation = 'step'",
                (run_id,),
            ).fetchone()[0], 0)

    def test_s08_forecast_correction_and_withdrawal_preserve_committed_history(self) -> None:
        run_id = self.create_run()

        first_step = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 0,
            "idempotency_key": "s08-history-first-step",
        })
        self.assertEqual(first_step.status_code, 200, first_step.text)
        before = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(len(before["ledger"]), 1)
        committed_before = before["ledger"][0]
        self.assertEqual(committed_before["buy_price_brl_per_kwh"], 0.35)
        self.assertEqual(committed_before["sell_price_brl_per_kwh"], 0.20)
        trace_before = self.client.get(f"/v1/runs/{run_id}/trace").json()["items"]
        plan_before_event = self.client.post(f"/v1/runs/{run_id}/plan", json={}).json()
        quote_before_event = self.post_decision(run_id, plan_before_event).json()
        self.assertNotEqual(quote_before_event["status"], "ABSTAIN")

        created = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "reservation.created",
            "expected_version": 1,
            "idempotency_key": "s08-future-reservation",
            "reservation_id": "s08-withdraw-me",
            "family": "X",
            "due_at": "17:30",
            "min_energy_kwh": 3.5,
            "pack_id": "B",
        })
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(
            self.client.get(f"/v1/runs/{run_id}").json()["ledger"],
            before["ledger"],
        )
        before_correction_plan = self.client.post(f"/v1/runs/{run_id}/plan", json={}).json()
        before_correction_quote = self.post_decision(run_id, before_correction_plan).json()
        self.assertNotEqual(before_correction_quote["status"], "ABSTAIN")

        corrected = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "forecast.corrected",
            "expected_version": 2,
            "idempotency_key": "s08-price-correction",
            "start_offset": 0,
            "buy_prices_brl_per_kwh": [-0.50, 0.0],
            "sell_prices_brl_per_kwh": [-0.25, 0.0],
        })
        self.assertEqual(corrected.status_code, 200, corrected.text)
        corrected_snapshot = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(corrected_snapshot["ledger"], before["ledger"])
        self.assertEqual(
            corrected_snapshot["tariff_overrides"],
            {
                "1": {
                    "buy_price_brl_per_kwh": -0.5,
                    "sell_price_brl_per_kwh": -0.25,
                },
                "2": {
                    "buy_price_brl_per_kwh": 0.0,
                    "sell_price_brl_per_kwh": 0.0,
                },
            },
        )
        trace_after_correction = self.client.get(f"/v1/runs/{run_id}/trace").json()["items"]
        self.assertEqual(trace_after_correction[:len(trace_before)], trace_before)
        corrected_stale_decision = self.post_decision(
            run_id, before_correction_plan,
        ).json()
        self.assertEqual(corrected_stale_decision["status"], "ABSTAIN")
        self.assertEqual(corrected_stale_decision["fallback_code"], "STALE_PLAN")
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute(
                "SELECT status FROM candidate_sets WHERE candidate_set_id = ?",
                (before_correction_plan["candidate_set_id"],),
            ).fetchone()[0], "invalidated")
            self.assertEqual(connection.execute(
                "SELECT status FROM decision_quotes WHERE decision_id = ?",
                (before_correction_quote["decision_id"],),
            ).fetchone()[0], "invalidated")

        stale_plan = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(stale_plan.status_code, 201, stale_plan.text)
        stale_quote = self.post_decision(run_id, stale_plan.json()).json()
        self.assertNotEqual(stale_quote["status"], "ABSTAIN")

        withdrawn = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "reservation.withdrawn",
            "expected_version": 3,
            "idempotency_key": "s08-withdraw-future-event",
            "reservation_id": "s08-withdraw-me",
        })
        self.assertEqual(withdrawn.status_code, 200, withdrawn.text)
        after_withdrawal = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(after_withdrawal["reservations"], before["reservations"])
        self.assertEqual(after_withdrawal["ledger"], before["ledger"])
        self.assertEqual(
            after_withdrawal["tariff_overrides"],
            corrected_snapshot["tariff_overrides"],
        )
        trace_after_withdrawal = self.client.get(f"/v1/runs/{run_id}/trace").json()["items"]
        self.assertEqual(
            trace_after_withdrawal[:len(trace_after_correction)],
            trace_after_correction,
        )
        stale_decision = self.post_decision(run_id, stale_plan.json()).json()
        self.assertEqual(stale_decision["status"], "ABSTAIN")
        self.assertEqual(stale_decision["fallback_code"], "STALE_PLAN")
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute(
                "SELECT status FROM candidate_sets WHERE candidate_set_id = ?",
                (stale_plan.json()["candidate_set_id"],),
            ).fetchone()[0], "invalidated")
            self.assertEqual(connection.execute(
                "SELECT status FROM decision_quotes WHERE decision_id = ?",
                (stale_quote["decision_id"],),
            ).fetchone()[0], "invalidated")

        plan = self.client.post(f"/v1/runs/{run_id}/plan", json={}).json()
        repeat = self.client.post(f"/v1/runs/{run_id}/plan", json={}).json()
        self.assertEqual(plan["input_hash"], repeat["input_hash"])
        self.assertEqual(
            [
                (item["criterion_id"], item["plan"]["action"],
                 item["plan"]["action_economics"], item["plan"]["horizon_economics"])
                for item in plan["candidates"]
            ],
            [
                (item["criterion_id"], item["plan"]["action"],
                 item["plan"]["action_economics"], item["plan"]["horizon_economics"])
                for item in repeat["candidates"]
            ],
        )
        for candidate in plan["candidates"]:
            action = candidate["plan"]["action"]
            self.assertFalse(action["import_kw"] > 0 and action["export_kw"] > 0)
            self.assertFalse(any(
                pack["charge_kw"] > 0 and pack["discharge_kw"] > 0
                for pack in action["packs"]
            ))

        quote = self.post_decision(run_id, plan).json()
        self.assertNotEqual(quote["status"], "ABSTAIN")
        committed = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 4,
            "idempotency_key": "s08-commit-corrected-interval",
            "decision_id": quote["decision_id"],
            "candidate_id": quote["candidate_id"],
        })
        self.assertEqual(committed.status_code, 200, committed.text)
        final = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(len(final["ledger"]), 2)
        self.assertEqual(final["ledger"][0], committed_before)
        self.assertEqual(final["ledger"][1]["buy_price_brl_per_kwh"], -0.5)
        self.assertEqual(final["ledger"][1]["sell_price_brl_per_kwh"], -0.25)
        self.assertFalse(
            final["ledger"][1]["import_kwh"] > 0
            and final["ledger"][1]["export_kwh"] > 0
        )
        self.assertEqual(final["cursor"], 2)
        self.assertEqual(
            final["tariff_overrides"],
            {"2": {"buy_price_brl_per_kwh": 0.0, "sell_price_brl_per_kwh": 0.0}},
        )
        self.assertEqual(
            final["ledger"][0]["buy_price_brl_per_kwh"], 0.35,
        )

    def test_s08_forecast_correction_rejects_nonfinite_or_misaligned_prices(self) -> None:
        run_id = self.create_run()
        original_trace = self.client.get(f"/v1/runs/{run_id}/trace").json()["items"]
        invalid_windows = (
            (0, [float("inf")], [0.0]),
            (0, [-0.5, 0.0], [0.0]),
            (31, [0.0, 0.0], [0.0, 0.0]),
        )
        for index, (offset, buy, sell) in enumerate(invalid_windows):
            with self.subTest(index=index):
                payload = {
                    "type": "forecast.corrected",
                    "expected_version": 0,
                    "idempotency_key": f"s08-invalid-correction-{index}",
                    "start_offset": offset,
                    "buy_prices_brl_per_kwh": buy,
                    "sell_prices_brl_per_kwh": sell,
                }
                if index == 0:
                    response = self.client.post(
                        f"/v1/runs/{run_id}/events",
                        content=json.dumps(payload, allow_nan=True),
                        headers={"Content-Type": "application/json"},
                    )
                else:
                    response = self.client.post(
                        f"/v1/runs/{run_id}/events", json=payload,
                    )
                self.assertEqual(response.status_code, 422, response.text)

        state = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(state["snapshot_version"], 0)
        self.assertEqual(state["tariff_overrides"], {})
        self.assertEqual(state["ledger"], [])
        self.assertEqual(
            self.client.get(f"/v1/runs/{run_id}/trace").json()["items"],
            original_trace,
        )

    def test_legacy_candidate_rows_migrate_to_singleton_sets(self) -> None:
        legacy_path = Path(self.temp_dir.name) / "legacy.sqlite3"
        run_id = "11111111-1111-4111-8111-111111111111"
        candidate_id = "22222222-2222-4222-8222-222222222222"
        candidate_json = '{"contract_version":"mpc-candidate.v1"}'
        legacy_receipt = '{"snapshot_version":1,"cursor":1}'
        with closing(sqlite3.connect(legacy_path)) as connection:
            connection.executescript("""
                CREATE TABLE runs (
                    run_id TEXT PRIMARY KEY, scenario_id TEXT NOT NULL,
                    scenario_version TEXT NOT NULL, snapshot_version INTEGER NOT NULL,
                    state_json TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE commands (
                    run_id TEXT NOT NULL, idempotency_key TEXT NOT NULL,
                    operation TEXT NOT NULL, request_hash TEXT NOT NULL,
                    status_code INTEGER NOT NULL, response_json TEXT NOT NULL,
                    PRIMARY KEY (run_id, idempotency_key)
                );
                CREATE TABLE trace (
                    run_id TEXT NOT NULL, seq INTEGER NOT NULL, event_json TEXT NOT NULL,
                    PRIMARY KEY (run_id, seq)
                );
                CREATE TABLE candidates (
                    candidate_id TEXT PRIMARY KEY, run_id TEXT NOT NULL,
                    snapshot_version INTEGER NOT NULL, input_hash TEXT NOT NULL,
                    profile_version TEXT NOT NULL, candidate_json TEXT NOT NULL,
                    status TEXT NOT NULL, created_at TEXT NOT NULL
                );
            """)
            connection.execute(
                "INSERT INTO runs VALUES (?, 'appendix-a', '2.0', 0, '{}', 'now')", (run_id,),
            )
            connection.execute(
                "INSERT INTO commands VALUES (?, 'legacy-step', 'step', ?, 200, ?)",
                (run_id, "b" * 64, legacy_receipt),
            )
            connection.execute(
                "INSERT INTO candidates VALUES (?, ?, 0, ?, 'profile-v1', ?, 'valid', 'now')",
                (candidate_id, run_id, "a" * 64, candidate_json),
            )
            connection.commit()

        Store(legacy_path).initialize()
        with closing(sqlite3.connect(legacy_path)) as connection:
            row = connection.execute(
                "SELECT candidate_set_id, status FROM candidates WHERE candidate_id = ?",
                (candidate_id,),
            ).fetchone()
            candidate_set = connection.execute(
                "SELECT candidate_ids_json, candidate_set_hash, status FROM candidate_sets WHERE candidate_set_id = ?",
                (row[0],),
            ).fetchone()
            command = connection.execute(
                "SELECT command_id, expected_version, status, attempt, receipt_json, request_json "
                "FROM commands WHERE run_id = ? AND idempotency_key = 'legacy-step'",
                (run_id,),
            ).fetchone()
        self.assertEqual(row[1], "valid")
        self.assertEqual(json.loads(candidate_set[0]), [candidate_id])
        self.assertEqual(candidate_set[1], _decision_candidate_set_hash(
            row[0], 0, "a" * 64, [candidate_id], {candidate_id: hashlib.sha256(candidate_json.encode()).hexdigest()},
        ))
        self.assertEqual(candidate_set[2], "valid")
        self.assertEqual(command[0], str(uuid.uuid5(
            uuid.NAMESPACE_URL, f"swapgrid-command:{run_id}:step:legacy-step",
        )))
        self.assertEqual(command[1:4], (0, "applied", 1))
        self.assertEqual(command[4:], (legacy_receipt, "{}"))

    def test_health_scenario_and_run_contract(self) -> None:
        self.assertEqual(self.client.get("/healthz").json(), {"status": "ok"})
        readiness = self.client.get("/readyz").json()
        self.assertEqual(readiness["status"], "ready")
        self.assertEqual(readiness["profile"], "sqlite")
        self.assertGreaterEqual(readiness["schema_version"], 3)
        self.assertTrue(readiness["database_version"])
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

    def test_policy_benchmark_pairs_s01_s02_and_repeats_exactly(self) -> None:
        first = self.client.post("/v1/benchmarks/policy-comparison", json={})
        second = self.client.post("/v1/benchmarks/policy-comparison", json={})
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(first.json(), second.json())

        result = first.json()
        self.assertTrue(result["synthetic"])
        self.assertEqual([item["episode_id"] for item in result["episodes"]], ["S01", "S02"])
        self.assertIn("No policy is declared superior", result["comparison_note"])
        for episode in result["episodes"]:
            self.assertEqual(episode["intervals"], 32)
            self.assertEqual(episode["interval_minutes"], 15)
            self.assertEqual(episode["forecast_intervals"], 32)
            self.assertEqual(len(episode["events"]), 1)
            self.assertEqual([policy["id"] for policy in episode["policies"]], ["A", "B", "C"])
            self.assertEqual({policy["input_sha256"] for policy in episode["policies"]},
                             {episode["input_sha256"]})
            self.assertEqual({tuple(sorted(policy["initial_stock_kwh_by_family"].items()))
                              for policy in episode["policies"]},
                             {(('X', 9.0), ('Y', 3.0))})
            for policy in episode["policies"]:
                metrics = policy["metrics"]
                action = policy["first_action"]
                self.assertEqual(metrics["validated_intervals"], 32)
                self.assertEqual(metrics["violations"], 0)
                self.assertAlmostEqual(metrics["energy_balance_error_kwh"], 0.0, places=8)
                self.assertEqual((metrics["swaps_on_time"], metrics["swaps_total"]), (1, 1))
                self.assertAlmostEqual(action["import_kwh"], action["import_kw"] * 0.25, places=8)
                self.assertAlmostEqual(action["export_kwh"], action["export_kw"] * 0.25, places=8)
                self.assertLessEqual(metrics["imported_kwh"], 4.0 * 0.25 * 32 + 1e-9)
                self.assertLessEqual(metrics["exported_kwh"], 3.0 * 0.25 * 32 + 1e-9)
                components = metrics["margin_components_brl"]
                self.assertAlmostEqual(
                    metrics["net_energy_margin_brl"],
                    components["sale_revenue_brl"] - components["purchase_cost_brl"]
                    - components["export_fees_brl"] - components["synthetic_wear_brl"],
                    places=7,
                )
                self.assertNotIn("swap_revenue_brl", components)

            policies = {policy["id"]: policy for policy in episode["policies"]}
            self.assertEqual(policies["A"]["metrics"]["exported_kwh"], 0.0)
            self.assertEqual(policies["A"]["metrics"]["terminal_target_kwh_by_family"],
                             {"X": 9.0, "Y": 3.0})
            shortfall = policies["A"]["metrics"]["terminal_target_shortfall_kwh_by_family"]
            self.assertAlmostEqual(shortfall["X"], 3.4)
            self.assertEqual(shortfall["Y"], 0.0)
            self.assertEqual(policies["A"]["metrics"]["terminal_dispatchable_kwh_by_family"]["X"],
                             4.6)
            b_metrics = policies["B"]["metrics"]
            self.assertEqual(b_metrics["fixed_stock_floor_kwh_by_family"], {"X": 4.25, "Y": 2.5})
            self.assertEqual(b_metrics["stock_floor_violations"], 0)
            for family, floor in b_metrics["fixed_stock_floor_kwh_by_family"].items():
                self.assertGreaterEqual(b_metrics["terminal_dispatchable_kwh_by_family"][family], floor)

        cases = {item["episode_id"]: item for item in result["episodes"]}
        s01 = {item["id"]: item for item in cases["S01"]["policies"]}
        s02 = {item["id"]: item for item in cases["S02"]["policies"]}
        self.assertGreater(s01["B"]["metrics"]["exported_kwh"], 0.0)
        self.assertEqual(s02["B"]["metrics"]["exported_kwh"], 0.0)
        self.assertGreater(s02["B"]["metrics"]["imported_kwh"], 0.0)
        self.assertGreater(s01["C"]["first_action"]["import_kw"], 0.0)
        self.assertEqual(s02["C"]["first_action"]["mode"], "hold")
        self.assertEqual(s02["C"]["first_action"]["import_kw"], 0.0)
        self.assertEqual(s02["C"]["first_action"]["export_kw"], 0.0)

    def test_policy_a_charges_below_its_fixed_family_target(self) -> None:
        simulation = Simulation(
            packs=(Pack("X1", "X", 2.0, 1.0, 0.0,
                        max_charge_kw=4.0, max_energy_kwh=5.0),),
            reservations=(),
            site_import_kw=4.0,
        )
        action = _benchmark_action(simulation, "A", {"X": 3.0}, {"X": 1.0})

        self.assertGreater(action.import_kw, 0.0)
        self.assertEqual(action.export_kw, 0.0)

    def test_policy_b_sell_threshold_preserves_one_ready_pack_per_family(self) -> None:
        floors = {"X": 4.25, "Y": 2.5}
        simulation = Simulation(
            packs=(
                Pack("x-anchor", "X", 4.25, 4.0, 2.0),
                Pack("x-surplus", "X", 4.60, 4.0, 2.0),
                Pack("y-anchor", "Y", 3.0, 2.5, 1.0),
            ),
            reservations=(),
            site_export_kw=3.0,
            site_import_kw=4.0,
            buy_price_brl_per_kwh=0.35,
            sell_price_brl_per_kwh=0.60,
        )
        action = _benchmark_action(simulation, "B", {}, floors)
        entry = simulation.commit(_preview_mpc_action(simulation, action), planned=True)

        self.assertGreater(entry.export_kw, 0.0)
        self.assertEqual(entry.import_kw, 0.0)
        for family, floor in floors.items():
            self.assertGreaterEqual(
                max(pack.energy_kwh for pack in simulation.packs.values()
                    if pack.family == family and pack.available and not pack.quarantined),
                floor,
            )

    def test_policy_benchmark_falls_back_to_validated_hold_when_mpc_fails(self) -> None:
        with patch("api.plan_mpc", side_effect=PlanningError("SOLVER_ERROR", 0)):
            response = self.client.post("/v1/benchmarks/policy-comparison", json={})

        self.assertEqual(response.status_code, 200, response.text)
        for episode in response.json()["episodes"]:
            mpc = next(item for item in episode["policies"] if item["id"] == "C")
            metrics = mpc["metrics"]
            self.assertEqual(metrics["planner_failures"], 32)
            self.assertEqual(metrics["fallback_steps"], 32)
            self.assertEqual(metrics["exported_kwh"], 0.0)
            self.assertEqual(metrics["violations"], 0)

    def test_policy_benchmark_vetoes_infeasible_mpc_plan(self) -> None:
        infeasible_plan = SimpleNamespace(hold_reserves_feasible=False, reservations=())
        with patch("api.plan_mpc", return_value=infeasible_plan), patch("api.validate_plan"):
            response = self.client.post("/v1/benchmarks/policy-comparison", json={})

        self.assertEqual(response.status_code, 200, response.text)
        for episode in response.json()["episodes"]:
            mpc = next(item for item in episode["policies"] if item["id"] == "C")
            metrics = mpc["metrics"]
            self.assertEqual(metrics["vetoes"], 32)
            self.assertEqual(metrics["fallback_steps"], 32)
            self.assertEqual(metrics["exported_kwh"], 0.0)
            self.assertEqual(metrics["violations"], 0)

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

    def test_command_post_returns_persisted_identity_and_get_protects_receipt_by_session(self) -> None:
        run_id = self.create_run()
        request = {"expected_version": 0, "idempotency_key": "command-contract-step"}
        accepted = self.client.post_raw(f"/v1/runs/{run_id}/step", json=request)
        self.assertEqual(accepted.status_code, 202, accepted.text)
        accepted_command = accepted.json()
        command_id = accepted_command["command_id"]
        self.assertEqual(accepted_command["status"], "pending")
        self.assertEqual(accepted_command["expected_version"], 0)
        self.assertRegex(accepted_command["request_hash"], r"^[0-9a-f]{64}$")

        command_url = f"/v1/runs/{run_id}/commands/{command_id}"
        saved = self.client.get(command_url).json()
        self.assertEqual(saved["status"], "applied")
        self.assertEqual(saved["attempt"], 1)
        self.assertEqual(saved["fencing_token"], 1)
        self.assertEqual(saved["receipt"]["cursor"], 1)

        repeated = self.client.post_raw(f"/v1/runs/{run_id}/step", json=request)
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertEqual(repeated.json()["command_id"], command_id)
        self.assertEqual(repeated.json()["receipt"], saved["receipt"])
        conflict = self.client.post_raw(f"/v1/runs/{run_id}/step", json={
            **request, "expected_version": 1,
        })
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["code"], "idempotency_conflict")

        with ReceiptTestClient(create_app(self.db_path), client=("127.0.0.1", 51000)) as another_session:
            self.assertEqual(another_session.get(command_url).status_code, 404)

    def test_r04_interrupted_running_command_recovers_after_app_restart(self) -> None:
        run_id = self.create_run()
        request = {"expected_version": 0, "idempotency_key": "r04-before-commit"}
        self.client.app.state.command_worker = lambda _command_id: None
        accepted = self.client.post_raw(f"/v1/runs/{run_id}/step", json=request)
        self.assertEqual(accepted.status_code, 202, accepted.text)
        command_id = accepted.json()["command_id"]
        interrupted_claim = self.client.app.state.command_store.claim_command(command_id)
        self.assertIsNotNone(interrupted_claim)
        self.assertEqual(interrupted_claim["status"], "running")
        self.assertEqual(interrupted_claim["attempt"], 1)

        self.client.__exit__(None, None, None)
        self.client = self.new_client(create_app(self.db_path))
        self.client.__enter__()
        command_url = f"/v1/runs/{run_id}/commands/{command_id}"
        self.assertEqual(self.client.get(command_url).json()["status"], "retry")
        recovered = self.client.get(command_url).json()
        self.assertEqual(recovered["status"], "applied")
        self.assertEqual(recovered["attempt"], 2)
        self.assertEqual(recovered["fencing_token"], 2)
        snapshot = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(snapshot["cursor"], 1)
        self.assertEqual(len(snapshot["ledger"]), 1)
        trace = self.client.get(f"/v1/runs/{run_id}/trace").json()["items"]
        self.assertEqual(sum(item["type"] == "step.committed" for item in trace), 1)

    def test_r05_commit_without_receipt_delivery_recovers_same_receipt_after_restart(self) -> None:
        run_id = self.create_run()
        request = {"expected_version": 0, "idempotency_key": "r05-after-commit"}
        worker = self.client.app.state.command_worker
        self.client.app.state.command_worker = lambda _command_id: None
        accepted = self.client.post_raw(f"/v1/runs/{run_id}/step", json=request)
        command_id = accepted.json()["command_id"]
        self.client.app.state.command_worker = worker
        worker(command_id)  # Persist the ledger and receipt, then discard the delivery result.

        self.client.__exit__(None, None, None)
        self.client = self.new_client(create_app(self.db_path))
        self.client.__enter__()
        retried = self.client.post_raw(f"/v1/runs/{run_id}/step", json=request)
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(retried.json()["status"], "applied")
        self.assertEqual(retried.json()["command_id"], command_id)
        receipt = retried.json()["receipt"]
        self.assertEqual(receipt["cursor"], 1)
        snapshot = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(snapshot["cursor"], 1)
        self.assertEqual(len(snapshot["ledger"]), 1)
        self.assertEqual(snapshot["ledger"][0]["margin_brl"], receipt["ledger_entry"]["margin_brl"])

    def test_expired_fence_and_obsolete_snapshot_cannot_apply_command(self) -> None:
        run_id = self.create_run()
        worker = self.client.app.state.command_worker
        self.client.app.state.command_worker = lambda _command_id: None
        stale = self.client.post_raw(f"/v1/runs/{run_id}/step", json={
            "expected_version": 0, "idempotency_key": "stale-fenced-step",
        })
        command_id = stale.json()["command_id"]
        first_claim = self.client.app.state.command_store.claim_command(command_id)
        self.assertIsNotNone(first_claim)
        old_token = first_claim["fencing_token"]
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(
                "UPDATE commands SET lease_until = '2000-01-01T00:00:00+00:00' WHERE command_id = ?",
                (command_id,),
            )
            connection.commit()
        second_claim = self.client.app.state.command_store.claim_command(command_id)
        self.assertIsNotNone(second_claim)
        self.assertGreater(second_claim["fencing_token"], old_token)
        with self.client.app.state.command_store.connection() as connection:
            with self.assertRaises(CommandLeaseLost):
                _assert_command_lease(connection, command_id, old_token)

        current = self.client.post_raw(f"/v1/runs/{run_id}/step", json={
            "expected_version": 0, "idempotency_key": "current-step-wins",
        })
        self.assertEqual(current.status_code, 202, current.text)
        self.client.app.state.command_worker = worker
        worker(current.json()["command_id"])
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(
                "UPDATE commands SET status = 'retry', lease_until = NULL, worker_id = NULL "
                "WHERE command_id = ?", (command_id,),
            )
            connection.commit()
        worker(command_id)
        rejected = self.client.get(f"/v1/runs/{run_id}/commands/{command_id}").json()
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["receipt"]["code"], "version_conflict")
        snapshot = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(snapshot["cursor"], 1)
        self.assertEqual(len(snapshot["ledger"]), 1)

    def test_r06_duplicate_clicks_and_separate_sessions_do_not_share_command_keys(self) -> None:
        run_id = self.create_run()
        request = {"expected_version": 0, "idempotency_key": "r06-same-key"}
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(
                lambda _: self.client.post_raw(f"/v1/runs/{run_id}/step", json=request), range(2)
            ))
        ids = {response.json()["command_id"] for response in responses}
        self.assertEqual(len(ids), 1)
        first_command_id = ids.pop()
        first_state = self.client.get(f"/v1/runs/{run_id}/commands/{first_command_id}").json()
        self.assertEqual(first_state["status"], "applied")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["cursor"], 1)

        with ReceiptTestClient(create_app(self.db_path), client=("127.0.0.1", 51000)) as another_session:
            created = another_session.post(
                "/v1/runs", json={"scenario_id": "appendix-a", "version": "2.0"},
            )
            self.assertEqual(created.status_code, 201, created.text)
            other_run_id = created.json()["run_id"]
            other = another_session.post_raw(f"/v1/runs/{other_run_id}/step", json=request)
            self.assertEqual(other.status_code, 202, other.text)
            other_command_id = other.json()["command_id"]
            self.assertNotEqual(other_command_id, first_command_id)
            other_state = another_session.get(
                f"/v1/runs/{other_run_id}/commands/{other_command_id}"
            ).json()
            self.assertEqual(other_state["status"], "applied")
            self.assertEqual(another_session.get(f"/v1/runs/{other_run_id}").json()["cursor"], 1)
            self.assertEqual(
                another_session.get(f"/v1/runs/{run_id}/commands/{first_command_id}").status_code,
                404,
            )

    def test_validated_hold_is_applied_once_and_not_treated_as_recovery_failure(self) -> None:
        run_id = self.create_run()
        for version, pack_id in enumerate(("A", "B", "C")):
            event = self.client.post(f"/v1/runs/{run_id}/events", json={
                "type": "pack.availability_changed",
                "expected_version": version,
                "idempotency_key": f"hold-unavailable-{pack_id}",
                "pack_id": pack_id,
                "available": False,
            })
            self.assertEqual(event.status_code, 200, event.text)
        accepted = self.client.post_raw(f"/v1/runs/{run_id}/step", json={
            "expected_version": 3, "idempotency_key": "validated-hold-step",
        })
        self.assertEqual(accepted.status_code, 202, accepted.text)
        command = self.client.get(
            f"/v1/runs/{run_id}/commands/{accepted.json()['command_id']}"
        ).json()
        self.assertEqual(command["status"], "applied")
        self.assertEqual(command["attempt"], 1)
        receipt = command["receipt"]
        self.assertEqual(receipt["ledger_entry"]["mode"].lower(), "hold")
        self.assertEqual(receipt["ledger_entry"]["import_kwh"], 0.0)
        self.assertEqual(receipt["ledger_entry"]["export_kwh"], 0.0)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["cursor"], 1)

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

    def test_csv_report_has_versioned_run_metrics_ledger_and_trace(self) -> None:
        run_id = self.create_run()
        step = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 0,
            "idempotency_key": "csv-report-step-0",
        })
        self.assertEqual(step.status_code, 200, step.text)

        special_event = {
            "seq": 999,
            "type": "csv.quote.test",
            "at": "2026-01-01T17:15:00Z",
            "details": {"text": 'comma, quote " and line\nbreak'},
        }
        with closing(sqlite3.connect(self.db_path)) as connection:
            next_seq = connection.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM trace WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
            special_event["seq"] = next_seq
            connection.execute(
                "INSERT INTO trace(run_id, seq, event_json) VALUES (?, ?, ?)",
                (run_id, next_seq, json.dumps(special_event)),
            )
            connection.commit()

        response = self.client.get(f"/v1/runs/{run_id}/report?format=csv")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["content-type"], "text/csv; charset=utf-8")
        self.assertEqual(
            response.headers["content-disposition"],
            f'attachment; filename="swapgrid-report-{run_id[:8]}.csv"',
        )
        csv_reader = csv.DictReader(io.StringIO(response.text))
        self.assertEqual(csv_reader.fieldnames, [
            "record_type", "schema_version", "run_id", "scenario_id", "scenario_version",
            "snapshot_version", "status", "strategy", "trace_id", "record_seq", "cursor",
            "virtual_time", "metric", "value", "unit", "import_kw", "export_kw",
            "import_kwh", "export_kwh", "margin_brl", "details_json",
        ])
        rows = list(csv_reader)
        self.assertTrue(rows)

        run_row = next(row for row in rows if row["record_type"] == "run")
        self.assertEqual(run_row["schema_version"], "swapgrid-report.csv.v1")
        self.assertEqual(run_row["run_id"], run_id)
        self.assertEqual(run_row["scenario_id"], "appendix-a")
        self.assertEqual(run_row["scenario_version"], "2.0")
        self.assertEqual(run_row["strategy"], "deterministic-baseline")
        self.assertEqual(run_row["trace_id"], run_id)
        self.assertEqual(json.loads(run_row["details_json"])["units"], {
            "energy": "kWh", "power": "kW", "margin": "BRL",
        })

        metric_rows = {row["metric"]: row for row in rows if row["record_type"] == "metric"}
        self.assertEqual(set(metric_rows), {"import_kwh", "export_kwh", "margin_brl"})
        self.assertEqual(metric_rows["import_kwh"]["unit"], "kWh")
        self.assertEqual(metric_rows["export_kwh"]["unit"], "kWh")
        self.assertEqual(metric_rows["margin_brl"]["unit"], "BRL")

        step_row = next(row for row in rows if row["record_type"] == "step")
        self.assertEqual(step_row["cursor"], "0")
        self.assertEqual(step_row["import_kwh"], str(step.json()["ledger_entry"]["import_kwh"]))
        self.assertEqual(json.loads(step_row["details_json"])["cursor"], 0)
        event_rows = [row for row in rows if row["record_type"] == "event"]
        self.assertTrue(any(
            json.loads(row["details_json"])["type"] == "step.committed"
            for row in event_rows
        ))
        quoted_event_row = next(
            row for row in event_rows
            if json.loads(row["details_json"])["type"] == "csv.quote.test"
        )
        self.assertEqual(json.loads(quoted_event_row["details_json"]), special_event)
        self.assertIn(',"{""at"":', response.text)

        json_response = self.client.get(f"/v1/runs/{run_id}/report?format=json")
        self.assertEqual(json_response.status_code, 200)
        self.assertEqual(json_response.headers["content-type"], "application/json")
        self.assertEqual(json_response.json()["trace_id"], run_id)
        invalid = self.client.get(f"/v1/runs/{run_id}/report?format=xml")
        self.assertEqual(invalid.status_code, 422)

    def test_anonymous_session_cookie_is_hashed_and_runs_are_isolated(self) -> None:
        created = self.client.post(
            "/v1/runs", json={"scenario_id": "appendix-a", "version": "2.0"}
        )
        self.assertEqual(created.status_code, 201, created.text)
        run_id = created.json()["run_id"]
        owner_token = self.client.cookies.get("swapgrid_session")
        self.assertTrue(owner_token)
        cookie_header = created.headers.get("set-cookie", "")
        self.assertIn("httponly", cookie_header.lower())
        self.assertIn("max-age=86400", cookie_header.lower())
        self.assertIn("samesite=lax", cookie_header.lower())
        preflight = self.client.options(f"/v1/runs/{run_id}/step", headers={
            "Origin": "http://127.0.0.1:5173",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        })
        self.assertEqual(preflight.status_code, 200)
        self.assertEqual(preflight.headers.get("access-control-allow-origin"), "http://127.0.0.1:5173")
        self.assertEqual(preflight.headers.get("access-control-allow-credentials"), "true")

        with closing(sqlite3.connect(self.db_path)) as connection:
            run_session_id = connection.execute(
                "SELECT session_id FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
            credential_hash = connection.execute(
                "SELECT credential_hash FROM session_credentials WHERE session_id = ?",
                (run_session_id,),
            ).fetchone()[0]
        self.assertEqual(credential_hash, hashlib.sha256(owner_token.encode("utf-8")).hexdigest())
        self.assertNotEqual(credential_hash, owner_token)

        other_client = TestClient(create_app(self.db_path), client=("127.0.0.1", 50001))
        with other_client:
            other_run_response = other_client.post(
                "/v1/runs", json={"scenario_id": "appendix-a", "version": "2.0"}
            )
            self.assertEqual(other_run_response.status_code, 201, other_run_response.text)
            self.assertNotEqual(other_client.cookies.get("swapgrid_session"), owner_token)
            foreign_run = other_client.get(f"/v1/runs/{run_id}", headers={
                "Origin": "http://127.0.0.1:5173",
            })
            self.assertEqual(foreign_run.status_code, 404)
            self.assertEqual(
                foreign_run.headers.get("access-control-allow-origin"),
                "http://127.0.0.1:5173",
            )
            self.assertEqual(foreign_run.headers.get("access-control-allow-credentials"), "true")
            self.assertEqual(other_client.get(f"/v1/runs/{run_id}/trace").status_code, 404)
            self.assertEqual(other_client.get(f"/v1/runs/{run_id}/report?format=csv").status_code, 404)
            denied_step = other_client.post(f"/v1/runs/{run_id}/step", json={
                "expected_version": 0,
                "idempotency_key": "cross-session-step",
            })
            self.assertEqual(denied_step.status_code, 404)
            own_run_id = other_run_response.json()["run_id"]
            self.assertEqual(other_client.get(f"/v1/runs/{own_run_id}").status_code, 200)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").status_code, 200)

    def test_expired_session_starts_new_identity_without_old_run_access(self) -> None:
        run_id = self.create_run()
        previous_token = self.client.cookies.get("swapgrid_session")
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(
                "UPDATE session_credentials SET expires_at = '2000-01-01T00:00:00+00:00'"
            )
            connection.commit()

        response = self.client.get(f"/v1/runs/{run_id}")
        self.assertEqual(response.status_code, 404)
        next_token = self.client.cookies.get("swapgrid_session")
        self.assertTrue(next_token)
        self.assertNotEqual(next_token, previous_token)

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
        self.assertEqual(first_candidate["candidate_count"], 2)
        first_decision = self.issue_decision(run_id, first_candidate)
        self.assertNotEqual(first_decision["status"], "ABSTAIN")

        first_step = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 0,
            "idempotency_key": "mpc-step-1",
            "candidate_id": first_decision["candidate_id"],
            "decision_id": first_decision["decision_id"],
        })
        self.assertEqual(first_step.status_code, 200, first_step.text)
        expected_mode = {"BUY": "charge", "HOLD": "hold", "SELL": "export"}[
            first_decision["recommended_action"]
        ]
        self.assertEqual(first_step.json()["ledger_entry"]["mode"], expected_mode)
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
        second_decision = self.issue_decision(run_id, second_plan.json())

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
            "candidate_id": second_decision["candidate_id"],
            "decision_id": second_decision["decision_id"],
        })
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["code"], "stale_decision")
        unchanged = self.client.get(f"/v1/runs/{run_id}").json()
        for key in ("packs", "ledger", "cursor", "virtual_time", "snapshot_version"):
            self.assertEqual(unchanged[key], after_event[key])

        current_plan = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(current_plan.status_code, 201, current_plan.text)
        self.assertEqual(current_plan.json()["snapshot_version"], 2)
        self.assertNotEqual(current_plan.json()["input_hash"], second_plan.json()["input_hash"])
        current_decision = self.issue_decision(run_id, current_plan.json())
        committed = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 2,
            "idempotency_key": "mpc-step-2",
            "candidate_id": current_decision["candidate_id"],
            "decision_id": current_decision["decision_id"],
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

    def test_mpc_candidate_hash_is_rechecked_before_commit(self) -> None:
        run_id = self.create_run()
        planned = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(planned.status_code, 201, planned.text)
        candidate = planned.json()
        decision = self.issue_decision(run_id, candidate)
        candidate_id = decision["candidate_id"]
        payload = next(item for item in candidate["candidates"]
                       if item["candidate_id"] == candidate_id)
        payload = dict(payload)
        payload["plan"] = dict(payload["plan"])
        payload["plan"]["action"] = dict(payload["plan"]["action"])
        payload["plan"]["action"]["packs"][0]["discharge_kw"] = 0.1
        payload["plan"]["action"]["export_kw"] = 0.1
        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute(
                "UPDATE candidates SET candidate_json = ? WHERE candidate_id = ?",
                (json.dumps({key: value for key, value in payload.items()
                             if key not in {"candidate_id", "candidate_hash"}}), candidate_id),
            )
            connection.commit()
        finally:
            connection.close()

        rejected = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 0,
            "idempotency_key": "tampered-candidate",
            "candidate_id": decision["candidate_id"],
            "decision_id": decision["decision_id"],
        })
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(rejected.json()["code"], "stale_candidate")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["ledger"], [])

    def test_mpc_commit_requires_a_quote_and_consumes_its_decision_id_once(self) -> None:
        run_id = self.create_run()
        planned = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(planned.status_code, 201, planned.text)
        candidate = planned.json()

        bypass = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 0,
            "idempotency_key": "mpc-direct-candidate-bypass",
            "candidate_id": candidate["candidate_ids"][0],
        })
        self.assertEqual(bypass.status_code, 409)
        self.assertEqual(bypass.json()["code"], "decision_required")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["ledger"], [])

        decision = self.issue_decision(run_id, candidate)
        missing_selection = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 0,
            "idempotency_key": "mpc-quote-without-selected-candidate",
            "decision_id": decision["decision_id"],
        })
        self.assertEqual(missing_selection.status_code, 409)
        self.assertEqual(missing_selection.json()["code"], "decision_candidate_mismatch")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["ledger"], [])
        wrong_candidate = candidate["candidate_ids"][
            1 if decision["candidate_id"] == candidate["candidate_ids"][0] else 0
        ]
        mismatched = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 0,
            "idempotency_key": "mpc-quote-with-other-candidate",
            "candidate_id": wrong_candidate,
            "decision_id": decision["decision_id"],
        })
        self.assertEqual(mismatched.status_code, 409)
        self.assertEqual(mismatched.json()["code"], "decision_candidate_mismatch")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["ledger"], [])
        request = {
            "expected_version": 0,
            "idempotency_key": "mpc-single-use-decision",
            "candidate_id": decision["candidate_id"],
            "decision_id": decision["decision_id"],
        }
        committed = self.client.post(f"/v1/runs/{run_id}/step", json=request)
        repeated = self.client.post(f"/v1/runs/{run_id}/step", json=request)
        self.assertEqual(committed.status_code, 200, committed.text)
        self.assertEqual(committed.json(), repeated.json())
        self.assertEqual(committed.json()["decision_id"], decision["decision_id"])
        self.assertEqual(len(self.client.get(f"/v1/runs/{run_id}").json()["ledger"]), 1)

        reused = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 1,
            "idempotency_key": "mpc-reuse-consumed-decision",
            "candidate_id": decision["candidate_id"],
            "decision_id": decision["decision_id"],
        })
        self.assertEqual(reused.status_code, 409)
        self.assertEqual(reused.json()["code"], "decision_already_used")
        self.assertEqual(len(self.client.get(f"/v1/runs/{run_id}").json()["ledger"]), 1)

        connection = sqlite3.connect(self.db_path)
        try:
            status = connection.execute(
                "SELECT status FROM decision_quotes WHERE decision_id = ?",
                (decision["decision_id"],),
            ).fetchone()[0]
            set_status = connection.execute(
                "SELECT status FROM candidate_sets WHERE candidate_set_id = ?",
                (candidate["candidate_set_id"],),
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(status, "committed")
        self.assertEqual(set_status, "consumed")

    def test_concurrent_mpc_commits_consume_one_quote_once(self) -> None:
        run_id = self.create_run()
        planned = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(planned.status_code, 201, planned.text)
        decision = self.issue_decision(run_id, planned.json())

        def commit(index: int):
            return self.client.post(f"/v1/runs/{run_id}/step", json={
                "expected_version": 0,
                "idempotency_key": f"concurrent-mpc-commit-{index}",
                "candidate_id": decision["candidate_id"],
                "decision_id": decision["decision_id"],
            })

        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(commit, range(4)))
        self.assertEqual(sum(response.status_code == 200 for response in responses), 1)
        self.assertTrue(all(response.status_code in {200, 409} for response in responses))
        snapshot = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual((snapshot["snapshot_version"], snapshot["cursor"], len(snapshot["ledger"])), (1, 1, 1))
        expected_mode = {"BUY": "charge", "HOLD": "hold", "SELL": "export"}[
            decision["recommended_action"]
        ]
        self.assertEqual(snapshot["ledger"][0]["mode"], expected_mode)
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute(
                "SELECT status FROM decision_quotes WHERE decision_id = ?",
                (decision["decision_id"],),
            ).fetchone()[0], "committed")

    def test_s03_appendix_a_golden_reservation_commit_and_failed_c_replan(self) -> None:
        run_id = self.create_run()

        tariff = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "forecast.corrected",
            "expected_version": 0,
            "idempotency_key": "s03-appendix-a-current-tariff",
            "start_offset": 0,
            "buy_prices_brl_per_kwh": [1.60],
            "sell_prices_brl_per_kwh": [1.20],
        })
        self.assertEqual(tariff.status_code, 200, tariff.text)

        initial = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual((initial["cursor"], initial["virtual_time"]),
                         (0, "2026-01-01T17:00:00Z"))
        self.assertEqual(initial["step_hours"], 0.25)
        self.assertEqual(initial["tariff_overrides"]["0"], {
            "buy_price_brl_per_kwh": 1.60,
            "sell_price_brl_per_kwh": 1.20,
        })
        initial_packs = {item["id"]: item for item in initial["packs"]}
        self.assertEqual(
            {pack_id: initial_packs[pack_id]["energy_kwh"] for pack_id in ("A", "B", "C")},
            {"A": 4.40, "B": 4.60, "C": 3.00},
        )
        self.assertEqual(
            {pack_id: initial_packs[pack_id]["min_residual_kwh"] for pack_id in ("A", "B", "C")},
            {"A": 4.25, "B": 4.00, "C": 2.50},
        )
        self.assertTrue(all(initial_packs[pack_id]["eta_discharge"] == 0.90
                            for pack_id in ("A", "B", "C")))

        one_step = Simulation(
            packs=tuple(Pack(**item) for item in initial["packs"]),
            reservations=tuple(Reservation(**item) for item in initial["reservations"]),
            step_hours=initial["step_hours"],
            site_export_kw=3.0,
            sell_price_brl_per_kwh=1.20,
            export_fee_brl_per_kwh=0.0,
            wear_brl_per_dc_kwh=0.06,
            site_import_kw=4.0,
            buy_price_brl_per_kwh=1.60,
        )
        baseline_preview = one_step.preview()
        self.assertEqual([(item.pack_id, item.power_kw) for item in baseline_preview.allocations],
                         [("B", 2.0), ("C", 1.0)])
        self.assertAlmostEqual(baseline_preview.export_kwh, 0.75)
        self.assertAlmostEqual(baseline_preview.margin_brl, 0.85, places=8)
        self.assertAlmostEqual(baseline_preview.allocations[0].energy_after_kwh,
                               4.0444444444, places=8)
        self.assertAlmostEqual(baseline_preview.allocations[1].energy_after_kwh,
                               2.7222222222, places=8)
        self.assertEqual(initial["ledger"], [])

        # Appendix A is a one-step reference; this persisted endpoint optimizes
        # 32 forecast intervals, so its initial action remains a separate fact.
        first_plan_response = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(first_plan_response.status_code, 201, first_plan_response.text)
        first_plan = first_plan_response.json()
        self.assertEqual((first_plan["snapshot_version"], first_plan["cursor"]), (1, 0))
        old_decision = self.issue_decision(run_id, first_plan)
        self.assertEqual(old_decision["decision"], "QUOTE")
        self.assertIn(old_decision["candidate_id"], first_plan["candidate_ids"])

        reservation = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "reservation.created",
            "expected_version": 1,
            "idempotency_key": "s03-appendix-a-reserve-x",
            "reservation_id": "swap-b",
            "family": "X",
            "due_at": "17:15",
            "min_energy_kwh": 4.25,
        })
        self.assertEqual(reservation.status_code, 200, reservation.text)
        after_reservation = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual((after_reservation["snapshot_version"], after_reservation["cursor"]), (2, 0))
        self.assertEqual(after_reservation["ledger"], [])
        assigned = {item["id"]: item["pack_id"] for item in after_reservation["reservations"]}
        self.assertEqual(assigned, {"swap-a": "A", "swap-b": "B"})

        stale_commit = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 2,
            "idempotency_key": "s03-appendix-a-reject-old-plan",
            "candidate_id": old_decision["candidate_id"],
            "decision_id": old_decision["decision_id"],
        })
        self.assertEqual(stale_commit.status_code, 409)
        self.assertEqual(stale_commit.json()["code"], "stale_decision")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["ledger"], [])

        replanned_response = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(replanned_response.status_code, 201, replanned_response.text)
        replanned = replanned_response.json()
        self.assertEqual((replanned["snapshot_version"], replanned["cursor"]), (2, 0))
        self.assertNotEqual(replanned["candidate_set_id"], first_plan["candidate_set_id"])
        margin_candidate = next(
            item for item in replanned["candidates"]
            if item["criterion_id"] == "ADJUSTED_MARGIN"
        )
        action = margin_candidate["plan"]["action"]
        power = {item["pack_id"]: item["discharge_kw"] for item in action["packs"]}
        self.assertEqual(power, {"A": 0.0, "B": 0.0, "C": 1.0})
        self.assertEqual(action["export_kw"], 1.0)
        self.assertAlmostEqual(action["export_kw"] * 0.25, 0.25)
        economics = margin_candidate["plan"]["action_economics"]
        self.assertAlmostEqual(economics["net_margin_brl"], 0.2833333333, places=8)

        current_decision = self.issue_decision(run_id, replanned)
        self.assertEqual(current_decision["decision"], "QUOTE")
        self.assertEqual(current_decision["candidate_id"], margin_candidate["candidate_id"])
        committed = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 2,
            "idempotency_key": "s03-appendix-a-commit-replanned",
            "candidate_id": current_decision["candidate_id"],
            "decision_id": current_decision["decision_id"],
        })
        self.assertEqual(committed.status_code, 200, committed.text)
        self.assertEqual(committed.json()["candidate_id"], current_decision["candidate_id"])
        first_tick = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual((first_tick["cursor"], first_tick["snapshot_version"]), (1, 3))
        self.assertEqual(len(first_tick["ledger"]), 1)
        self.assertAlmostEqual(first_tick["ledger"][0]["export_kwh"], 0.25)
        self.assertAlmostEqual(first_tick["ledger"][0]["margin_brl"], 0.2833333333, places=8)
        self.assertEqual([item["pack_id"] for item in first_tick["ledger"][0]["allocations"]], ["C"])
        self.assertEqual({item["id"]: item["pack_id"] for item in first_tick["reservations"]},
                         {"swap-a": "A", "swap-b": "B"})
        first_tick_events = self.client.get(f"/v1/runs/{run_id}/trace").json()["items"]
        self.assertEqual(sum(item["type"] == "step.committed" for item in first_tick_events), 1)

        failed_c = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "pack.availability_changed",
            "expected_version": 3,
            "idempotency_key": "s03-appendix-a-fail-c",
            "pack_id": "C",
            "available": False,
        })
        self.assertEqual(failed_c.status_code, 200, failed_c.text)
        after_failure = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual((after_failure["cursor"], after_failure["snapshot_version"]), (1, 4))
        self.assertFalse(next(item for item in after_failure["packs"] if item["id"] == "C")["available"])
        self.assertEqual({item["id"]: item["pack_id"] for item in after_failure["reservations"]},
                         {"swap-a": "A", "swap-b": "B"})

        failure_plan_response = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(failure_plan_response.status_code, 201, failure_plan_response.text)
        failure_plan = failure_plan_response.json()
        self.assertEqual((failure_plan["snapshot_version"], failure_plan["cursor"]), (4, 1))
        for item in failure_plan["candidates"]:
            self.assertEqual(item["plan"]["action"]["export_kw"], 0.0)
            self.assertTrue(all(pack["discharge_kw"] == 0.0
                                for pack in item["plan"]["action"]["packs"]))
        safe_decision = self.issue_decision(run_id, failure_plan)
        safe_step = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 4,
            "idempotency_key": "s03-appendix-a-commit-safe-hold",
            "candidate_id": safe_decision["candidate_id"],
            "decision_id": safe_decision["decision_id"],
        })
        self.assertEqual(safe_step.status_code, 200, safe_step.text)
        final = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual((final["cursor"], final["snapshot_version"], len(final["ledger"])), (2, 5, 2))
        self.assertEqual(final["ledger"][1]["mode"], "hold")
        self.assertEqual(final["ledger"][1]["import_kwh"], 0.0)
        self.assertEqual(final["ledger"][1]["export_kwh"], 0.0)
        self.assertEqual({item["id"]: item["pack_id"] for item in final["reservations"]},
                         {"swap-a": "A", "swap-b": "B"})
        for entry in final["ledger"]:
            self.assertFalse(entry["import_kwh"] > 0 and entry["export_kwh"] > 0)
            self.assertLessEqual(entry["export_kw"], 3.0)
        self.assertEqual(final["ledger"][1]["allocations"], [])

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

    def test_swap_is_on_time_separate_from_energy_margin_and_recovers_idempotently(self) -> None:
        run_id = self.create_run()
        for cursor in range(2):
            step = self.client.post(f"/v1/runs/{run_id}/step", json={
                "expected_version": cursor,
                "idempotency_key": f"before-swap-{cursor}",
            })
            self.assertEqual(step.status_code, 200, step.text)
        before = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(before["cursor"], 2)
        energy_before = sum(pack["energy_kwh"] for pack in before["packs"])
        candidate_response = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(candidate_response.status_code, 201, candidate_response.text)
        candidate = candidate_response.json()
        stale_decision = self.issue_decision(run_id, candidate)

        event = {
            "type": "swap.fulfilled",
            "expected_version": before["snapshot_version"],
            "idempotency_key": "fulfill-swap-a",
            "reservation_id": "swap-a",
            "delivered_pack_id": "A",
            "returned_pack_id": "return-swap-a",
            "returned_energy_kwh": 1.5,
        }
        accepted = self.client.post(f"/v1/runs/{run_id}/events", json=event)
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(accepted.json()["snapshot_version"], 3)
        snapshot = self.client.get(f"/v1/runs/{run_id}").json()
        packs = {pack["id"]: pack for pack in snapshot["packs"]}
        self.assertEqual(snapshot["cursor"], 2)
        self.assertNotIn("A", packs)
        self.assertEqual(set(packs), {"B", "C", "return-swap-a"})
        self.assertEqual(packs["return-swap-a"]["energy_kwh"], 1.5)
        self.assertEqual(packs["return-swap-a"]["family"], "X")
        self.assertFalse(packs["return-swap-a"]["available"])
        self.assertTrue(packs["return-swap-a"]["quarantined"])
        self.assertEqual(snapshot["reservations"], [])
        self.assertEqual(snapshot["ledger"], before["ledger"])
        self.assertEqual(snapshot["metrics"], before["metrics"])
        self.assertAlmostEqual(
            sum(pack["energy_kwh"] for pack in snapshot["packs"]),
            energy_before - next(pack["energy_kwh"] for pack in before["packs"] if pack["id"] == "A") + 1.5,
        )
        swap_record = snapshot["swap_ledger"][0]
        self.assertEqual(swap_record["version"], 3)
        self.assertEqual(swap_record["cursor"], 2)
        self.assertEqual(swap_record["virtual_time"], "2026-01-01T17:30:00Z")
        self.assertTrue(next(
            item for item in self.client.get(f"/v1/runs/{run_id}/trace").json()["items"]
            if item["type"] == "swap.fulfilled"
        )["details"]["payload"]["completed_on_time"])

        stale = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 3,
            "idempotency_key": "stale-before-swap",
            "candidate_id": stale_decision["candidate_id"],
            "decision_id": stale_decision["decision_id"],
        })
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["code"], "stale_decision")
        replanned = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(replanned.status_code, 201, replanned.text)
        new_plan = replanned.json()["candidates"][0]["plan"]
        self.assertEqual(new_plan["reservations"], [])
        self.assertNotIn("return-swap-a", {item["pack_id"] for item in new_plan["action"]["packs"]})

        self.client.__exit__(None, None, None)
        self.client = self.new_client(create_app(self.db_path))
        self.client.__enter__()
        recovered = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(recovered["swap_ledger"], snapshot["swap_ledger"])
        self.assertTrue(next(pack for pack in recovered["packs"] if pack["id"] == "return-swap-a")["quarantined"])
        trace_count = len(self.client.get(f"/v1/runs/{run_id}/trace").json()["items"])
        retried = self.client.post(f"/v1/runs/{run_id}/events", json=event)
        self.assertEqual(retried.json(), accepted.json())
        self.assertEqual(len(self.client.get(f"/v1/runs/{run_id}/trace").json()["items"]), trace_count)

        reused_reservation = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "reservation.created",
            "expected_version": 3,
            "idempotency_key": "reuse-fulfilled-reservation",
            "reservation_id": "swap-a",
            "family": "X",
            "due_at": "17:45",
            "min_energy_kwh": 4.0,
        })
        self.assertEqual(reused_reservation.status_code, 422)
        self.assertEqual(reused_reservation.json()["code"], "invalid_event")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), recovered)

        cannot_release = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "pack.availability_changed",
            "expected_version": 3,
            "idempotency_key": "no-quarantine-bypass",
            "pack_id": "return-swap-a",
            "available": True,
        })
        self.assertEqual(cannot_release.status_code, 422)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["swap_ledger"], snapshot["swap_ledger"])

        report = self.client.get(f"/v1/runs/{run_id}/report").json()
        self.assertEqual(report["swap_ledger"], snapshot["swap_ledger"])
        self.assertIn("swap.fulfilled", [item["type"] for item in report["trace"]])

    def test_swap_rejects_incompatible_family_energy_and_invalid_payload_atomically(self) -> None:
        run_id = self.create_run()
        event = {
            "type": "swap.fulfilled",
            "expected_version": 0,
            "idempotency_key": "wrong-family",
            "reservation_id": "swap-a",
            "delivered_pack_id": "C",
            "returned_pack_id": "return-swap-a",
            "returned_energy_kwh": 1.5,
        }
        before = self.client.get(f"/v1/runs/{run_id}").json()
        wrong_family = self.client.post(f"/v1/runs/{run_id}/events", json=event)
        self.assertEqual(wrong_family.status_code, 422)
        self.assertEqual(wrong_family.json()["code"], "invalid_event")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), before)

        with sqlite3.connect(self.db_path) as connection:
            state = json.loads(connection.execute(
                "SELECT state_json FROM runs WHERE run_id = ?", (run_id,),
            ).fetchone()[0])
            pack_a = next(pack for pack in state["packs"] if pack["id"] == "A")
            pack_a["energy_kwh"] = 4.0
            pack_a["min_residual_kwh"] = 3.9
            connection.execute(
                "UPDATE runs SET state_json = ? WHERE run_id = ?",
                (json.dumps(state), run_id),
            )
        connection.close()
        before = self.client.get(f"/v1/runs/{run_id}").json()
        event.update({"idempotency_key": "under-energy", "delivered_pack_id": "A"})
        under_energy = self.client.post(f"/v1/runs/{run_id}/events", json=event)
        self.assertEqual(under_energy.status_code, 422)
        self.assertEqual(under_energy.json()["code"], "invalid_event")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), before)

        event.update({"idempotency_key": "excess-return-energy", "returned_energy_kwh": 10.01})
        invalid_energy = self.client.post(f"/v1/runs/{run_id}/events", json=event)
        self.assertEqual(invalid_energy.status_code, 422)
        self.assertEqual(invalid_energy.json()["code"], "invalid_request")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), before)

        event.update({"idempotency_key": "string-return-energy", "returned_energy_kwh": "1.5"})
        string_energy = self.client.post(f"/v1/runs/{run_id}/events", json=event)
        self.assertEqual(string_energy.status_code, 422)
        self.assertEqual(string_energy.json()["code"], "invalid_request")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), before)

        event.update({"idempotency_key": "unknown-reservation", "reservation_id": "missing"})
        event["returned_energy_kwh"] = 1.5
        invalid_state = self.client.post(f"/v1/runs/{run_id}/events", json=event)
        self.assertEqual(invalid_state.status_code, 422)
        self.assertEqual(invalid_state.json()["code"], "invalid_event")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), before)

    def test_swap_after_deadline_is_rejected_without_partial_state(self) -> None:
        run_id = self.create_run()
        for cursor in range(3):
            step = self.client.post(f"/v1/runs/{run_id}/step", json={
                "expected_version": cursor,
                "idempotency_key": f"late-swap-step-{cursor}",
            })
            self.assertEqual(step.status_code, 200, step.text)
        before = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(before["cursor"], 3)
        late = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "swap.fulfilled",
            "expected_version": before["snapshot_version"],
            "idempotency_key": "late-swap",
            "reservation_id": "swap-a",
            "delivered_pack_id": "A",
            "returned_pack_id": "return-swap-a",
            "returned_energy_kwh": 1.5,
        })
        self.assertEqual(late.status_code, 422)
        self.assertEqual(late.json()["code"], "invalid_event")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), before)

    def test_existing_sqlite_run_defaults_new_swap_fields_safely(self) -> None:
        run_id = self.create_run()
        with sqlite3.connect(self.db_path) as connection:
            state = json.loads(connection.execute(
                "SELECT state_json FROM runs WHERE run_id = ?", (run_id,),
            ).fetchone()[0])
            state.pop("swap_ledger")
            for pack in state["packs"]:
                pack.pop("quarantined")
            connection.execute(
                "UPDATE runs SET state_json = ? WHERE run_id = ?",
                (json.dumps(state), run_id),
            )
        connection.close()

        snapshot = self.client.get(f"/v1/runs/{run_id}").json()
        self.assertEqual(snapshot["swap_ledger"], [])
        self.assertTrue(all(pack["quarantined"] is False for pack in snapshot["packs"]))
        self.assertEqual(snapshot["snapshot_version"], 0)
        planned = self.client.post(f"/v1/runs/{run_id}/plan", json={})
        self.assertEqual(planned.status_code, 201, planned.text)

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

        self.client = self.new_client(create_app(self.db_path))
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
        self.client = self.new_client(create_app(self.db_path))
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

    def test_api_trusts_only_an_explicit_exact_private_peer(self) -> None:
        trusted = TestClient(
            create_app(self.db_path, trusted_loopback_peers=["172.22.0.1"]),
            client=("172.22.0.1", 50000),
        )
        untrusted = TestClient(
            create_app(self.db_path, trusted_loopback_peers=["172.22.0.1"]),
            client=("172.22.0.2", 50001),
        )
        with trusted, untrusted:
            self.assertEqual(trusted.get("/healthz").status_code, 200)
            forwarded = untrusted.get("/healthz", headers={"X-Forwarded-For": "127.0.0.1"})
        self.assertEqual(forwarded.status_code, 403)
        self.assertEqual(forwarded.json()["code"], "loopback_only")

    def test_cors_allows_only_local_web_origins_with_credentials(self) -> None:
        origin = "http://127.0.0.1:5173"
        preflight = self.client.options("/v1/runs", headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        })
        self.assertEqual(preflight.status_code, 200, preflight.text)
        self.assertEqual(preflight.headers["access-control-allow-origin"], origin)
        self.assertEqual(preflight.headers.get("access-control-allow-credentials"), "true")

        public = self.client.get("/v1/scenarios", headers={"Origin": "https://example.com"})
        self.assertNotIn("access-control-allow-origin", public.headers)

    def test_market_assessment_accepts_only_validated_allowlisted_evidence(self) -> None:
        calls: list[tuple[dict[str, object], dict[str, object]]] = []

        def completion(payload: dict[str, object], schema: dict[str, object]) -> str:
            calls.append((payload, schema))
            return json.dumps({
                "contract_version": "market-assessment.v2",
                "snapshot_version": payload["snapshot_version"],
                "input_hash": payload["input_hash"],
                "status": "DEGRADED",
                "summary": "Current gross spread is negative; net profitability is unassessed.",
                "risk_codes": ["GROSS_SPREAD_NEGATIVE", "NO_FUTURE_PRICE_SIGNAL"],
                "evidence_ids": ["market.current_gross_spread", "market.price_scope"],
            })

        run_id = self.create_run()
        client = self.new_client(create_app(self.db_path, market_completion=completion))
        with client:
            response = client.post(f"/v1/runs/{run_id}/market-assessment", json={})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual((result["availability"], result["status"]), ("LIVE", "DEGRADED"), result)
        self.assertEqual(result["provider"], "groq")
        self.assertEqual(result["model"], "openai/gpt-oss-20b")
        self.assertEqual(result["snapshot_version"], 0)
        self.assertTrue(set(result["evidence_ids"]).issubset(calls[0][0]["allowed_evidence_ids"]))
        self.assertIn("market.price_scope", calls[0][0]["allowed_evidence_ids"])
        self.assertEqual(
            calls[0][1]["properties"]["evidence_ids"]["items"]["enum"],
            calls[0][0]["allowed_evidence_ids"],
        )
        self.assertEqual(
            calls[0][1]["properties"]["risk_codes"]["items"]["enum"],
            ["GROSS_SPREAD_NEGATIVE", "NO_FUTURE_PRICE_SIGNAL"],
        )
        self.assertFalse(calls[0][1]["additionalProperties"])
        self.assertNotIn("packs", calls[0][0])
        self.assertNotIn("run_id", calls[0][0])

    def test_market_router_falls_through_429_and_invalid_evidence_without_mutating_run(self) -> None:
        run_id = self.create_run()
        before = self.client.get(f"/v1/runs/{run_id}").json()
        trace_before = self.client.get(f"/v1/runs/{run_id}/trace").json()
        provider_payloads: list[str] = []

        class Response:
            def __init__(self, body: bytes):
                self.body = body
                self.status = 200
                self.headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self, limit: int) -> bytes:
                return self.body[:limit]

        def transport(request, timeout: float):
            self.assertLessEqual(timeout, 3.5)
            if request.full_url.startswith("https://api.groq.com/"):
                raise HTTPError(
                    request.full_url, 429, "stubbed quota", {"Retry-After": "90"}, BytesIO(b""),
                )
            request_body = json.loads(request.data.decode("utf-8"))
            if "messages" in request_body:
                provider_payload = request_body["messages"][1]["content"].split(
                    "\nAssessment input:\n", 1,
                )[1]
                provider = "cloudflare"
            else:
                provider_payload = request_body["input"]
                provider = "gemini"
            provider_payloads.append(provider_payload)
            facts = json.loads(provider_payload)
            evidence_ids = (
                ["not.in.snapshot"] if provider == "cloudflare"
                else ["market.current_gross_spread", "market.price_scope"]
            )
            result = json.dumps({
                "contract_version": "market-assessment.v2",
                "snapshot_version": facts["snapshot_version"],
                "input_hash": facts["input_hash"],
                "status": "DEGRADED",
                "summary": "Current gross spread is negative; net profitability is unassessed.",
                "risk_codes": ["GROSS_SPREAD_NEGATIVE", "NO_FUTURE_PRICE_SIGNAL"],
                "evidence_ids": evidence_ids,
            })
            if provider == "cloudflare":
                response_body = {"choices": [{"message": {"content": result}}]}
            else:
                response_body = {
                    "id": "test-interaction-03",
                    "model": "gemini-3.5-flash-lite",
                    "object": "interaction",
                    "status": "completed",
                    "steps": [{
                        "type": "model_output",
                        "content": [{"type": "text", "text": result}],
                    }],
                }
            return Response(json.dumps(response_body).encode("utf-8"))

        settings = {
            "MODEL_ROUTE": "groq,cloudflare,gemini",
            "GROQ_ADVISOR_ENABLED": "true",
            "GROQ_API_KEY": "groq-test-secret",
            "CLOUDFLARE_PROJECT_ELIGIBILITY_CONFIRMED": "true",
            "CLOUDFLARE_ACCOUNT_ID": "a" * 32,
            "CLOUDFLARE_API_TOKEN": "cloudflare-test-secret",
            "GEMINI_API_KEY": "gemini-test-secret",
            "GEMINI_PROJECT_ELIGIBILITY_CONFIRMED": "true",
        }
        client = self.new_client(create_app(self.db_path, provider_transport=transport))
        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            with client:
                response = client.post(f"/v1/runs/{run_id}/market-assessment", json={})

        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(
            (result["availability"], result["status"]), ("PROVIDER_FALLBACK", "DEGRADED"), result,
        )
        self.assertEqual((result["provider"], result["model"]), ("gemini", "gemini-3.5-flash-lite"))
        self.assertEqual(len(provider_payloads), 2)
        self.assertEqual(provider_payloads[0], provider_payloads[1])
        self.assertEqual(json.loads(provider_payloads[0])["snapshot_version"], 0)
        self.assertNotIn("test-secret", response.text)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), before)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}/trace").json(), trace_before)
        with Store(self.db_path).connection() as connection:
            attempts = connection.execute(
                "SELECT provider, model, attempt_kind, status, latency_ms, usage_json "
                "FROM model_provider_attempts WHERE role = 'market' ORDER BY attempt_index"
            ).fetchall()
            groq_state = connection.execute(
                "SELECT cooldown_until, disabled FROM model_provider_state WHERE provider = 'groq'"
            ).fetchone()
        self.assertEqual([(row["provider"], row["status"]) for row in attempts], [
            ("groq", "rate_limited"), ("cloudflare", "invalid_response"), ("gemini", "validated"),
        ])
        self.assertEqual([row["attempt_kind"] for row in attempts], ["initial", "fallback", "fallback"])
        self.assertTrue(all(row["model"] and row["latency_ms"] is not None for row in attempts))
        self.assertTrue(json.loads(attempts[-1]["usage_json"])["basis"].startswith("estimated"))
        self.assertIsNotNone(groq_state["cooldown_until"])
        self.assertFalse(groq_state["disabled"])

    def test_market_auth_rejection_disables_provider_persists_alert_and_fails_over(self) -> None:
        run_id = self.create_run()

        class Response:
            def __init__(self, body: bytes):
                self.body = body
                self.status = 200
                self.headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self, limit: int) -> bytes:
                return self.body[:limit]

        def transport(request, timeout: float):
            if request.full_url.startswith("https://api.groq.com/"):
                raise HTTPError(
                    request.full_url, 401, "stubbed auth failure", {}, BytesIO(b""),
                )
            request_body = json.loads(request.data.decode("utf-8"))
            provider_input = request_body["messages"][1]["content"].split(
                "\nAssessment input:\n", 1,
            )[1]
            facts = json.loads(provider_input)
            assessment = json.dumps({
                "contract_version": "market-assessment.v2",
                "snapshot_version": facts["snapshot_version"],
                "input_hash": facts["input_hash"],
                "status": "DEGRADED",
                "summary": "Current gross spread is negative; net profitability is unassessed.",
                "risk_codes": ["GROSS_SPREAD_NEGATIVE", "NO_FUTURE_PRICE_SIGNAL"],
                "evidence_ids": ["market.current_gross_spread", "market.price_scope"],
            })
            return Response(json.dumps({
                "choices": [{"message": {"content": assessment}}],
            }).encode("utf-8"))

        settings = {
            "MODEL_ROUTE": "groq,cloudflare,deterministic",
            "GROQ_ADVISOR_ENABLED": "true",
            "GROQ_API_KEY": "groq-test-secret",
            "CLOUDFLARE_PROJECT_ELIGIBILITY_CONFIRMED": "true",
            "CLOUDFLARE_ACCOUNT_ID": "a" * 32,
            "CLOUDFLARE_API_TOKEN": "cloudflare-test-secret",
        }
        client = self.new_client(create_app(self.db_path, provider_transport=transport))
        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            with client:
                response = client.post(f"/v1/runs/{run_id}/market-assessment", json={})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((response.json()["availability"], response.json()["provider"]),
                         ("PROVIDER_FALLBACK", "cloudflare"))
        self.assertNotIn("test-secret", response.text)
        with Store(self.db_path).connection() as connection:
            state = connection.execute(
                "SELECT disabled, alert_code FROM model_provider_state WHERE provider = 'groq'"
            ).fetchone()
            attempts = connection.execute(
                "SELECT provider, status FROM model_provider_attempts WHERE role = 'market' "
                "ORDER BY attempt_index"
            ).fetchall()
            alerts = connection.execute(
                "SELECT provider, code FROM model_route_alerts ORDER BY alert_id"
            ).fetchall()
        self.assertTrue(state["disabled"])
        self.assertEqual(state["alert_code"], "provider_auth_rejected")
        self.assertEqual([(row["provider"], row["status"]) for row in attempts], [
            ("groq", "auth_error"), ("cloudflare", "validated"),
        ])
        self.assertEqual([(row["provider"], row["code"]) for row in alerts], [
            ("groq", "provider_auth_rejected"),
        ])

    def test_market_and_service_deterministic_route_never_issues_http(self) -> None:
        run_id = self.create_run()
        before = self.client.get(f"/v1/runs/{run_id}").json()
        trace_before = self.client.get(f"/v1/runs/{run_id}/trace").json()
        calls: list[str] = []

        def transport(request, timeout: float):
            calls.append(request.full_url)
            raise AssertionError("deterministic-only route must not issue HTTP")

        settings = {
            "MODEL_ROUTE": "deterministic",
            "GROQ_ADVISOR_ENABLED": "false",
        }
        client = self.new_client(create_app(self.db_path, provider_transport=transport))
        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            with client:
                market = client.post(f"/v1/runs/{run_id}/market-assessment", json={})
                service = client.post(f"/v1/runs/{run_id}/service-assessment", json={})

        self.assertEqual((market.status_code, service.status_code), (200, 200))
        for response in (market, service):
            self.assertEqual(response.json()["availability"], "DETERMINISTIC")
            self.assertEqual(response.json()["fallback_reason"], "provider_disabled")
            self.assertIsNone(response.json()["unavailable_reason"])
            self.assertIsNone(response.json()["provider"])
            self.assertIsNone(response.json()["model"])
            self.assertNotEqual(response.json()["status"], "ABSTAIN")
            self.assertTrue(response.json()["evidence_ids"])
        self.assertEqual(calls, [])
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), before)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}/trace").json(), trace_before)

    def test_standalone_assessments_reserve_distinct_session_round_budgets(self) -> None:
        run_id = self.create_run()
        task_ids: list[str] = []

        class Response:
            def __init__(self, body: bytes):
                self.body = body
                self.status = 200
                self.headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self, limit: int) -> bytes:
                return self.body[:limit]

        def transport(request, timeout: float):
            body = json.loads(request.data.decode("utf-8"))
            content = body["messages"][1]["content"]
            if "\nAssessment input:\n" in content:
                content = content.split("\nAssessment input:\n", 1)[1]
            facts = json.loads(content)
            task_ids.append(facts["routing_contract"]["task_id"])
            result = json.dumps({
                "contract_version": "market-assessment.v2",
                "snapshot_version": facts["snapshot_version"],
                "input_hash": facts["input_hash"],
                "status": "DEGRADED",
                "summary": "Current gross spread is negative; net profitability is unassessed.",
                "risk_codes": ["GROSS_SPREAD_NEGATIVE", "NO_FUTURE_PRICE_SIGNAL"],
                "evidence_ids": ["market.current_gross_spread", "market.price_scope"],
            })
            return Response(json.dumps({
                "choices": [{"message": {"content": result}}],
            }).encode("utf-8"))

        settings = {
            "MODEL_ROUTE": "groq",
            "GROQ_ADVISOR_ENABLED": "true",
            "GROQ_API_KEY": "synthetic-test-key",
        }
        client = self.new_client(create_app(self.db_path, provider_transport=transport))
        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            with client:
                responses = [
                    client.post(f"/v1/runs/{run_id}/market-assessment", json={})
                    for _ in range(4)
                ]

        self.assertTrue(all(response.status_code == 200 for response in responses))
        results = [response.json() for response in responses]
        self.assertEqual([item["availability"] for item in results], [
            "LIVE", "LIVE", "LIVE", "DETERMINISTIC",
        ], results)
        self.assertEqual(results[-1]["fallback_reason"], "live_quota_exhausted")
        self.assertEqual(task_ids, list(dict.fromkeys(task_ids)))
        self.assertEqual(len(task_ids), 3)
        with Store(self.db_path).connection() as connection:
            session_id = connection.execute(
                "SELECT session_id FROM runs WHERE run_id = ?", (run_id,),
            ).fetchone()["session_id"]
            reservations = connection.execute(
                "SELECT COUNT(*) FROM live_round_reservations WHERE session_id = ?", (session_id,),
            ).fetchone()[0]
            attempts = connection.execute(
                "SELECT COUNT(*) FROM model_provider_attempts WHERE role = 'market'",
            ).fetchone()[0]
        self.assertEqual((reservations, attempts), (3, 3))

    def test_evaluation_round_persists_allowlisted_briefs_and_is_idempotent(self) -> None:
        run_id = self.create_run()
        run_before = self.client.get(f"/v1/runs/{run_id}").json()
        trace_before = self.client.get(f"/v1/runs/{run_id}/trace").json()
        settings = {"MODEL_ROUTE": "deterministic", "GROQ_ADVISOR_ENABLED": "false"}
        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            with patch("provider_routing._provider_transport") as provider_http:
                first = self.client.post(f"/v1/runs/{run_id}/evaluation-round", json={})
                second = self.client.post(f"/v1/runs/{run_id}/evaluation-round", json={})
                provider_http.assert_not_called()

        self.assertEqual((first.status_code, second.status_code), (200, 200), first.text)
        result = first.json()
        self.assertEqual(result["contract_version"], "evaluation-round.v1")
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["pending_roles"], [])
        self.assertEqual(len(result["roles"]), 4)
        self.assertEqual(result["roles"], second.json()["roles"])
        self.assertEqual({item["role"] for item in result["roles"]}, {
            "market", "service", "health_capacity", "decision",
        })
        decision = next(item["brief"]["assessment"] for item in result["roles"] if item["role"] == "decision")
        self.assertEqual(decision["contract_version"], "evaluation-decision.v1")
        self.assertEqual(decision["source"], "LOCAL_DETERMINISTIC_POLICY")
        self.assertTrue(decision["preview_only"])
        self.assertEqual(set(decision), {
            "contract_version", "source", "snapshot_version", "input_hash", "candidate_set_hash",
            "candidate_ids", "selected_candidate_id", "candidate_count", "status", "decision",
            "recommended_action", "preview_only", "reason_codes", "evidence_ids",
        })
        self.assertNotIn("decision_id", json.dumps(result).lower())
        self.assertNotIn("prompt", json.dumps(result).lower())
        self.assertNotIn("chain_of_thought", json.dumps(result).lower())
        for item in result["roles"]:
            routing = item["brief"]["routing"]
            self.assertEqual(routing["input_hash"], item["brief"]["assessment"]["input_hash"])
            self.assertEqual(routing["input_version"], result["snapshot_version"])
            self.assertEqual(routing["allowed_tools"], [])
            self.assertEqual(routing["availability"], "DETERMINISTIC")
            self.assertIsNone(routing["provider"])
            self.assertIsNone(routing["model"])
        with Store(self.db_path).connection() as connection:
            run_row = connection.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM evaluation_rounds WHERE run_id = ?", (run_id,),
            ).fetchone()[0], 1)
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM evaluation_briefs WHERE round_id = ? AND status = 'completed'",
                (result["round_id"],),
            ).fetchone()[0], 4)
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM candidate_sets WHERE run_id = ? AND status = 'valid'", (run_id,),
            ).fetchone()[0], 1)
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM decision_quotes WHERE run_id = ?", (run_id,),
            ).fetchone()[0], 1)
            for item in result["roles"]:
                brief = item["brief"]
                assessment = brief["assessment"]
                if item["role"] == "decision":
                    role_input_hash, allowed_evidence = _evaluation_role_context(run_row, "decision")
                    selected_id = assessment["selected_candidate_id"]
                    if selected_id:
                        allowed_evidence.update(
                            f"decision.candidate.{selected_id}.{suffix}"
                            for suffix in (
                                "action", "physical", "plan_hash", "service",
                                "first_action_service", "margin_brl", "cycling_dc_kwh", "mode_changes",
                            )
                        )
                else:
                    role_input_hash, allowed_evidence = _evaluation_role_context(run_row, item["role"])
                self.assertEqual(brief["round_input_hash"], result["input_hash"])
                self.assertEqual(assessment["snapshot_version"], run_before["snapshot_version"])
                self.assertEqual(assessment["input_hash"], role_input_hash)
                self.assertTrue(set(assessment["evidence_ids"]).issubset(allowed_evidence))

        self.assertEqual(self.client.get(f"/v1/runs/{run_id}/evaluation-round").json(), {"round": result})
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), run_before)
        trace_after = self.client.get(f"/v1/runs/{run_id}/trace").json()
        new_events = [item for item in trace_after["items"] if item["seq"] > len(trace_before["items"])]
        self.assertEqual([item["type"] for item in new_events], ["plan.set_created"])

    def test_health_capacity_specialist_requires_opt_in_and_stays_read_only(self) -> None:
        run_id = self.create_run()
        before = self.client.get(f"/v1/runs/{run_id}").json()
        calls, transport = health_specialist_provider_stub()
        client = self.new_client(create_app(self.db_path, provider_transport=transport))
        settings = {
            "MODEL_ROUTE": "groq",
            "GROQ_API_KEY": "local-test-placeholder",
        }
        with client:
            with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
                response = client.post(f"/v1/runs/{run_id}/evaluation-round", json={})
            after = client.get(f"/v1/runs/{run_id}").json()

        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        health = next(item["brief"]["assessment"] for item in result["roles"] if item["role"] == "health_capacity")
        self.assertEqual(result["status"], "complete")
        self.assertEqual(health["contract_version"], HEALTH_CAPACITY_SPECIALIST_VERSION)
        self.assertEqual(health["availability"], "DETERMINISTIC")
        self.assertEqual(health["fallback_reason"], "provider_disabled")
        self.assertIsNone(health["provider"])
        self.assertEqual(calls, [])
        self.assertEqual(after, before)

    def test_health_capacity_specialist_uses_stubbed_provider_without_mutating_run(self) -> None:
        run_id = self.create_run()
        before = self.client.get(f"/v1/runs/{run_id}").json()
        calls, transport = health_specialist_provider_stub()
        client = self.new_client(create_app(self.db_path, provider_transport=transport))
        settings = {
            "MODEL_ROUTE": "groq",
            "GROQ_ADVISOR_ENABLED": "true",
            "GROQ_API_KEY": "local-test-placeholder",
            "LIVE_ROUNDS_PER_SESSION": "6",
        }
        with client:
            with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
                response = client.post(f"/v1/runs/{run_id}/evaluation-round", json={})
            after = client.get(f"/v1/runs/{run_id}").json()

        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        roles = {item["role"]: item for item in result["roles"]}
        health = roles["health_capacity"]["brief"]["assessment"]
        self.assertEqual(result["status"], "complete")
        self.assertEqual(health["contract_version"], HEALTH_CAPACITY_SPECIALIST_VERSION)
        self.assertEqual(health["availability"], "LIVE")
        self.assertEqual(health["provider"], "groq")
        self.assertEqual(health["model"], "openai/gpt-oss-20b")
        self.assertIsNone(health["fallback_reason"])
        with Store(self.db_path).connection() as connection:
            run_row = connection.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            expected_hash, allowed_evidence = _evaluation_role_context(run_row, "health_capacity")
        self.assertEqual(health["snapshot_version"], before["snapshot_version"])
        self.assertEqual(health["input_hash"], expected_hash)
        self.assertTrue(set(health["evidence_ids"]).issubset(allowed_evidence))
        health_calls = [call for call in calls if call["role"] == "health_capacity"]
        self.assertEqual(len(health_calls), 1)
        self.assertEqual(health_calls[0]["snapshot_version"], before["snapshot_version"])
        self.assertEqual(health_calls[0]["input_hash"], expected_hash)
        self.assertEqual(roles["market"]["brief"]["assessment"]["availability"], "LIVE")
        self.assertEqual(roles["service"]["brief"]["assessment"]["availability"], "LIVE")
        self.assertEqual(after, before)

    def test_health_capacity_specialist_accepts_allowlisted_abstention(self) -> None:
        run_id = self.create_run()
        before = self.client.get(f"/v1/runs/{run_id}").json()
        calls, transport = health_specialist_provider_stub("abstain")
        client = self.new_client(create_app(self.db_path, provider_transport=transport))
        settings = {
            "MODEL_ROUTE": "groq",
            "GROQ_ADVISOR_ENABLED": "true",
            "GROQ_API_KEY": "local-test-placeholder",
            "LIVE_ROUNDS_PER_SESSION": "6",
        }
        with client:
            with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
                response = client.post(f"/v1/runs/{run_id}/evaluation-round", json={})
            after = client.get(f"/v1/runs/{run_id}").json()

        self.assertEqual(response.status_code, 200, response.text)
        health = next(item["brief"]["assessment"] for item in response.json()["roles"] if item["role"] == "health_capacity")
        self.assertEqual(health["status"], "ABSTAIN")
        self.assertEqual(health["risk_codes"], [])
        self.assertEqual(health["evidence_ids"], [])
        self.assertEqual(health["availability"], "LIVE")
        self.assertEqual(health["provider"], "groq")
        self.assertEqual(len([call for call in calls if call["role"] == "health_capacity"]), 1)
        self.assertEqual(after, before)

    def test_health_capacity_specialist_failures_hash_and_unknown_evidence_fall_back_read_only(self) -> None:
        for mode, expected_reason in (
            ("timeout", "provider_unavailable"),
            ("rate_limited", "provider_unavailable"),
            ("wrong_hash", "invalid_response"),
            ("wrong_version", "invalid_response"),
            ("unknown_evidence", "invalid_response"),
        ):
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as case_dir:
                    case_db_path = Path(case_dir) / "runs.sqlite3"
                    calls, transport = health_specialist_provider_stub(mode)
                    client = ReceiptTestClient(
                        create_app(case_db_path, provider_transport=transport),
                        client=("127.0.0.1", 50001),
                    )
                    settings = {
                        "MODEL_ROUTE": "groq",
                        "GROQ_ADVISOR_ENABLED": "true",
                        "GROQ_API_KEY": "local-test-placeholder",
                    }
                    with client:
                        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
                            created = client.post(
                                "/v1/runs", json={"scenario_id": "appendix-a", "version": "2.0"},
                            )
                            self.assertEqual(created.status_code, 201, created.text)
                            run_id = created.json()["run_id"]
                            before = client.get(f"/v1/runs/{run_id}").json()
                            response = client.post(f"/v1/runs/{run_id}/evaluation-round", json={})
                        after = client.get(f"/v1/runs/{run_id}").json()

                    self.assertEqual(response.status_code, 200, response.text)
                    result = response.json()
                    health = next(item["brief"]["assessment"] for item in result["roles"] if item["role"] == "health_capacity")
                    self.assertEqual(result["status"], "complete")
                    self.assertEqual(health["availability"], "DETERMINISTIC")
                    self.assertEqual(health["fallback_reason"], expected_reason, repr(calls))
                    self.assertIsNone(health["provider"])
                    self.assertEqual(health["contract_version"], HEALTH_CAPACITY_SPECIALIST_VERSION)
                    self.assertEqual(len([call for call in calls if call["role"] == "health_capacity"]), 1)
                    self.assertEqual(after, before)

    def test_sqlite_v5_rounds_migrate_completed_round_to_decision_retry(self) -> None:
        run_id = self.create_run()
        settings = {"MODEL_ROUTE": "deterministic", "GROQ_ADVISOR_ENABLED": "false"}
        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            response = self.client.post(f"/v1/runs/{run_id}/evaluation-round", json={})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["status"], "complete")

        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute("DROP INDEX evaluation_briefs_for_status")
            connection.execute("DROP INDEX evaluation_briefs_for_lease")
            connection.execute("ALTER TABLE evaluation_briefs RENAME TO evaluation_briefs_v6")
            connection.execute(
                """
                CREATE TABLE evaluation_briefs (
                    round_id TEXT NOT NULL REFERENCES evaluation_rounds(round_id),
                    role TEXT NOT NULL CHECK (role IN ('market', 'service', 'health_capacity')),
                    status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'retry', 'completed', 'stale')),
                    role_input_hash TEXT,
                    brief_json TEXT,
                    failure_code TEXT CHECK (failure_code IS NULL OR failure_code IN (
                        'provider_disabled', 'secret_missing', 'eligibility_unconfirmed',
                        'provider_unavailable', 'invalid_response', 'invalid_snapshot', 'snapshot_changed'
                    )),
                    attempt INTEGER NOT NULL DEFAULT 0,
                    lease_until TEXT,
                    fencing_token INTEGER NOT NULL DEFAULT 0,
                    worker_id TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (round_id, role),
                    CHECK ((status = 'completed' AND brief_json IS NOT NULL) OR
                           (status <> 'completed' AND brief_json IS NULL))
                )
                """
            )
            connection.execute(
                "INSERT INTO evaluation_briefs "
                "(round_id, role, status, role_input_hash, brief_json, failure_code, attempt, "
                "lease_until, fencing_token, worker_id, updated_at) "
                "SELECT round_id, role, status, role_input_hash, brief_json, failure_code, attempt, "
                "lease_until, fencing_token, worker_id, updated_at "
                "FROM evaluation_briefs_v6 WHERE role != 'decision'"
            )
            connection.execute(
                "UPDATE evaluation_briefs SET attempt = 2, fencing_token = 4 "
                "WHERE round_id = ? AND role = 'market'",
                (result["round_id"],),
            )
            connection.execute("DROP TABLE evaluation_briefs_v6")
            connection.execute(
                "CREATE INDEX evaluation_briefs_for_status ON evaluation_briefs(round_id, status, role)"
            )
            connection.execute(
                "CREATE INDEX evaluation_briefs_for_lease "
                "ON evaluation_briefs(round_id, status, lease_until)"
            )
            connection.execute("DELETE FROM schema_migrations WHERE version = 6")
            connection.commit()

        Store(self.db_path).initialize()
        with closing(sqlite3.connect(self.db_path)) as connection:
            round_status = connection.execute(
                "SELECT status FROM evaluation_rounds WHERE round_id = ?", (result["round_id"],),
            ).fetchone()[0]
            roles = {
                row[0]: row[1] for row in connection.execute(
                    "SELECT role, status FROM evaluation_briefs WHERE round_id = ?", (result["round_id"],),
                )
            }
            migration_versions = {
                row[0] for row in connection.execute("SELECT version FROM schema_migrations")
            }
            self.assertEqual(round_status, "retry")
            self.assertEqual(roles, {
                "market": "completed", "service": "completed", "health_capacity": "completed",
                "decision": "pending",
            })
            self.assertEqual(migration_versions, {1, 2, 3, 4, 5, 6, 7})
            claim = connection.execute(
                "SELECT attempt, lease_until, fencing_token, worker_id FROM evaluation_briefs "
                "WHERE round_id = ? AND role = 'market'",
                (result["round_id"],),
            ).fetchone()
            self.assertEqual(claim, (2, None, 4, None))
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO evaluation_briefs "
                    "(round_id, role, status, updated_at) VALUES (?, 'unknown', 'pending', 'now')",
                    (result["round_id"],),
                )

    def test_evaluation_round_rejects_missing_and_incomplete_outputs_for_all_roles(self) -> None:
        roles = ("market", "service", "health_capacity", "decision")
        required_field = {
            "market": "evidence_ids",
            "service": "risk_codes",
            "health_capacity": "evidence_ids",
            "decision": "reason_codes",
        }
        settings = {"MODEL_ROUTE": "deterministic", "GROQ_ADVISOR_ENABLED": "false"}

        for role in roles:
            for mode in ("missing", "incomplete"):
                with self.subTest(role=role, mode=mode):
                    run_id = self.create_run()
                    before_run = self.client.get(f"/v1/runs/{run_id}").json()
                    before_trace = self.client.get(f"/v1/runs/{run_id}/trace").json()
                    original = _evaluate_round_role

                    def inject_invalid_output(requested_role, requested_run_id, handlers):
                        if requested_role != role:
                            return original(requested_role, requested_run_id, handlers)
                        if mode == "missing":
                            return {}
                        if requested_role == "decision":
                            return {"contract_version": "evaluation-decision.v1"}
                        result = original(requested_role, requested_run_id, handlers)
                        result = dict(result)
                        result.pop(required_field[requested_role], None)
                        return result

                    with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
                        with patch("api._evaluate_round_role", side_effect=inject_invalid_output):
                            response = self.client.post(
                                f"/v1/runs/{run_id}/evaluation-round", json={},
                            )

                    self.assertEqual(response.status_code, 200, response.text)
                    result = response.json()
                    failed = next(item for item in result["roles"] if item["role"] == role)
                    self.assertEqual(failed["status"], "retry")
                    self.assertEqual(failed["failure_code"], "invalid_response")
                    self.assertIsNone(failed["brief"])
                    self.assertIn(role, result["pending_roles"])
                    decision_state = next(item for item in result["roles"] if item["role"] == "decision")
                    if role != "decision":
                        self.assertEqual(decision_state["status"], "pending")
                        self.assertIsNone(decision_state["failure_code"])
                        self.assertIsNone(decision_state["brief"])

                    after_run = self.client.get(f"/v1/runs/{run_id}").json()
                    after_trace = self.client.get(f"/v1/runs/{run_id}/trace").json()
                    self.assertEqual(after_run, before_run)
                    retry_events = [
                        item for item in after_trace["items"]
                        if item["seq"] > len(before_trace["items"])
                    ]
                    expected_retry_roles = [role]
                    self.assertEqual(
                        [item["details"]["role"] for item in retry_events],
                        expected_retry_roles,
                    )
                    self.assertTrue(all(
                        item["type"] == "evaluation.role.retry"
                        and item["details"]["failure_code"] == "invalid_response"
                        for item in retry_events
                    ))
                    self.assertFalse(any(
                        item["type"] in {"plan.set_created", "decision.quote_issued", "run.committed"}
                        for item in retry_events
                    ))
                    saved_round = self.client.get(
                        f"/v1/runs/{run_id}/evaluation-round",
                    ).json()["round"]
                    self.assertEqual(saved_round, result)
                    with Store(self.db_path).connection() as connection:
                        counts = {
                            table: connection.execute(
                                f"SELECT COUNT(*) FROM {table} WHERE run_id = ?", (run_id,),
                            ).fetchone()[0]
                            for table in ("candidate_sets", "candidates", "decision_quotes")
                        }
                    self.assertEqual(counts, {
                        "candidate_sets": 0, "candidates": 0, "decision_quotes": 0,
                    })

                    resumed = self.client.post(
                        f"/v1/runs/{run_id}/evaluation-round", json={},
                    )
                    self.assertEqual(resumed.status_code, 200, resumed.text)
                    resumed_result = resumed.json()
                    self.assertEqual(resumed_result["status"], "complete")
                    self.assertEqual(resumed_result["pending_roles"], [])
                    self.assertTrue(all(
                        item["status"] == "completed" and item["brief"] is not None
                        for item in resumed_result["roles"]
                    ))
                    self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), before_run)
                    recovered_trace = self.client.get(f"/v1/runs/{run_id}/trace").json()
                    recovery_events = [
                        item for item in recovered_trace["items"]
                        if item["seq"] > len(after_trace["items"])
                    ]
                    self.assertEqual(
                        [item["type"] for item in recovery_events],
                        ["plan.set_created"],
                    )
                    with Store(self.db_path).connection() as connection:
                        recovered_counts = {
                            table: connection.execute(
                                f"SELECT COUNT(*) FROM {table} WHERE run_id = ?", (run_id,),
                            ).fetchone()[0]
                            for table in ("candidate_sets", "candidates", "decision_quotes")
                        }
                    self.assertEqual(recovered_counts["decision_quotes"], 1)

    def test_evaluation_round_rejects_hash_snapshot_and_evidence_mismatches_for_all_roles(self) -> None:
        roles = ("market", "service", "health_capacity", "decision")
        modes = ("wrong_hash", "wrong_snapshot", "invalid_evidence")
        settings = {"MODEL_ROUTE": "deterministic", "GROQ_ADVISOR_ENABLED": "false"}

        for role in roles:
            for mode in modes:
                with self.subTest(role=role, mode=mode):
                    run_id = self.create_run()
                    before_run = self.client.get(f"/v1/runs/{run_id}").json()
                    before_trace = self.client.get(f"/v1/runs/{run_id}/trace").json()
                    original = _evaluate_round_role

                    def synthetic_decision() -> dict[str, object]:
                        with Store(self.db_path).connection() as connection:
                            row = connection.execute(
                                "SELECT * FROM runs WHERE run_id = ?", (run_id,),
                            ).fetchone()
                            self.assertIsNotNone(row)
                            digest = _evaluation_round_input_hash(run_id, row)
                            version = int(row["snapshot_version"])
                        return {
                            "contract_version": "evaluation-decision.v1",
                            "source": "LOCAL_DETERMINISTIC_POLICY",
                            "snapshot_version": version,
                            "input_hash": digest,
                            "candidate_set_hash": None,
                            "candidate_ids": [],
                            "selected_candidate_id": None,
                            "candidate_count": 0,
                            "status": "ABSTAIN",
                            "decision": "ABSTAIN",
                            "recommended_action": None,
                            "preview_only": True,
                            "reason_codes": ["PLAN_ABSENT"],
                            "evidence_ids": ["decision.snapshot.version"],
                        }

                    def inject_mismatch(requested_role, requested_run_id, handlers):
                        if requested_role != role:
                            return original(requested_role, requested_run_id, handlers)
                        result = (
                            synthetic_decision() if requested_role == "decision"
                            else dict(original(requested_role, requested_run_id, handlers))
                        )
                        if mode == "wrong_hash":
                            result["input_hash"] = "0" * 64
                        elif mode == "wrong_snapshot":
                            result["snapshot_version"] = int(result["snapshot_version"]) + 1
                        else:
                            result["evidence_ids"] = ["untrusted.synthetic.evidence"]
                        return result

                    with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
                        with patch("api._evaluate_round_role", side_effect=inject_mismatch):
                            response = self.client.post(
                                f"/v1/runs/{run_id}/evaluation-round", json={},
                            )

                    self.assertEqual(response.status_code, 200, response.text)
                    result = response.json()
                    failed = next(item for item in result["roles"] if item["role"] == role)
                    if role == "decision" and mode in {"wrong_hash", "wrong_snapshot"}:
                        self.assertEqual(result["status"], "stale")
                        self.assertEqual(failed["status"], "stale")
                        self.assertEqual(failed["failure_code"], "snapshot_changed")
                        expected_trace_type = "evaluation.role.stale"
                    else:
                        self.assertEqual(result["status"], "retry")
                        self.assertEqual(failed["status"], "retry")
                        self.assertEqual(failed["failure_code"], "invalid_response")
                        expected_trace_type = "evaluation.role.retry"
                    self.assertIsNone(failed["brief"])
                    self.assertIn(role, result["pending_roles"])
                    decision_state = next(item for item in result["roles"] if item["role"] == "decision")
                    if role != "decision":
                        self.assertEqual(decision_state["status"], "pending")
                        self.assertIsNone(decision_state["brief"])
                    self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), before_run)

                    after_trace = self.client.get(f"/v1/runs/{run_id}/trace").json()
                    new_events = [
                        item for item in after_trace["items"]
                        if item["seq"] > len(before_trace["items"])
                    ]
                    self.assertTrue(any(
                        item["type"] == expected_trace_type
                        and item["details"]["role"] == role
                        and item["details"]["failure_code"] == failed["failure_code"]
                        for item in new_events
                    ))
                    self.assertFalse(any(
                        item["type"] in {"plan.set_created", "decision.quote_issued", "run.committed"}
                        for item in new_events
                    ))
                    with Store(self.db_path).connection() as connection:
                        counts = {
                            table: connection.execute(
                                f"SELECT COUNT(*) FROM {table} WHERE run_id = ?", (run_id,),
                            ).fetchone()[0]
                            for table in ("candidate_sets", "candidates", "decision_quotes")
                        }
                    self.assertEqual(counts, {
                        "candidate_sets": 0, "candidates": 0, "decision_quotes": 0,
                    })

    def test_decision_role_revalidates_saved_candidate_set_and_retries_idempotently(self) -> None:
        run_id = self.create_run()
        trace_before = self.client.get(f"/v1/runs/{run_id}/trace").json()
        settings = {"MODEL_ROUTE": "deterministic", "GROQ_ADVISOR_ENABLED": "false"}

        def tamper_candidate_set(role, requested_run_id, handlers):
            result = _evaluate_round_role(role, requested_run_id, handlers)
            if role == "decision":
                result = dict(result)
                result["candidate_set_hash"] = "0" * 64
            return result

        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            with patch("api._evaluate_round_role", side_effect=tamper_candidate_set):
                first = self.client.post(f"/v1/runs/{run_id}/evaluation-round", json={})
            self.assertEqual(first.status_code, 200, first.text)
            first_result = first.json()
            self.assertEqual(first_result["status"], "retry")
            self.assertEqual(first_result["pending_roles"], ["decision"])
            decision = next(item for item in first_result["roles"] if item["role"] == "decision")
            self.assertEqual(decision["status"], "retry")
            self.assertEqual(decision["failure_code"], "invalid_response")
            self.assertIsNone(decision["brief"])

            resumed = self.client.post(f"/v1/runs/{run_id}/evaluation-round", json={})
        self.assertEqual(resumed.status_code, 200, resumed.text)
        resumed_result = resumed.json()
        self.assertEqual(resumed_result["round_id"], first_result["round_id"])
        self.assertEqual(resumed_result["status"], "complete")
        self.assertEqual(resumed_result["pending_roles"], [])
        with Store(self.db_path).connection() as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM candidate_sets WHERE run_id = ?", (run_id,),
            ).fetchone()[0], 1)
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM decision_quotes WHERE run_id = ?", (run_id,),
            ).fetchone()[0], 1)
        trace = self.client.get(f"/v1/runs/{run_id}/trace").json()
        new_events = [item for item in trace["items"] if item["seq"] > len(trace_before["items"])]
        self.assertEqual(
            [item["type"] for item in new_events],
            ["plan.set_created", "evaluation.role.retry"],
        )

    def test_evaluation_round_resumes_after_reopen_and_retries_only_pending_roles(self) -> None:
        run_id = self.create_run()
        settings: dict[str, str] = {"GROQ_ADVISOR_ENABLED": "false"}
        failed_roles: set[str] = set()

        def fail_two_roles_once(role, requested_run_id, handlers):
            if role in {"market", "service"} and role not in failed_roles:
                failed_roles.add(role)
                raise RuntimeError("stubbed role worker interruption")
            return _evaluate_round_role(role, requested_run_id, handlers)

        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            with patch("api._evaluate_round_role", side_effect=fail_two_roles_once) as evaluate_role:
                first = self.client.post(f"/v1/runs/{run_id}/evaluation-round", json={})
                self.assertEqual(first.status_code, 200, first.text)
                first_result = first.json()
                self.assertEqual(first_result["status"], "retry")
                self.assertEqual(first_result["pending_roles"], ["market", "service"])
                decision_state = next(item for item in first_result["roles"] if item["role"] == "decision")
                self.assertEqual(decision_state["status"], "pending")
                self.assertIsNone(decision_state["failure_code"])
                self.assertEqual(
                    [call.args[0] for call in evaluate_role.call_args_list],
                    ["market", "service", "health_capacity"],
                )

                settings["MODEL_ROUTE"] = "deterministic"
                reopened = self.new_client(create_app(self.db_path))
                with reopened:
                    resumed = reopened.post(f"/v1/runs/{run_id}/evaluation-round", json={})
                    self.assertEqual(resumed.status_code, 200, resumed.text)

                resumed_result = resumed.json()
                self.assertEqual(resumed_result["round_id"], first_result["round_id"])
                self.assertEqual(resumed_result["status"], "complete")
                self.assertEqual(resumed_result["pending_roles"], [])
                self.assertEqual(
                    [call.args[0] for call in evaluate_role.call_args_list],
                    ["market", "service", "health_capacity", "market", "service", "decision"],
                )
                with Store(self.db_path).connection() as connection:
                    self.assertEqual(connection.execute(
                        "SELECT COUNT(*) FROM candidate_sets WHERE run_id = ?", (run_id,),
                    ).fetchone()[0], 1)
                    self.assertEqual(connection.execute(
                        "SELECT COUNT(*) FROM decision_quotes WHERE run_id = ?", (run_id,),
                    ).fetchone()[0], 1)

    def test_evaluation_round_rejects_late_brief_after_snapshot_change_without_extra_effects(self) -> None:
        run_id = self.create_run()
        settings = {"MODEL_ROUTE": "deterministic", "GROQ_ADVISOR_ENABLED": "false"}
        state_after_event: dict[str, object] = {}

        def return_late_result(role, requested_run_id, handlers):
            result = _evaluate_round_role(role, requested_run_id, handlers)
            if role == "market":
                changed = self.client.post(f"/v1/runs/{run_id}/events", json={
                    "type": "reservation.created",
                    "expected_version": 0,
                    "idempotency_key": "round-stale-reservation",
                    "reservation_id": "round-stale-swap",
                    "family": "X",
                    "due_at": "17:15",
                    "min_energy_kwh": 4.25,
                })
                self.assertEqual(changed.status_code, 200, changed.text)
                state_after_event["run"] = self.client.get(f"/v1/runs/{run_id}").json()
                state_after_event["trace"] = self.client.get(f"/v1/runs/{run_id}/trace").json()
                state_after_event["ledger"] = state_after_event["run"]["ledger"]
            return result

        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            with patch("api._evaluate_round_role", side_effect=return_late_result):
                response = self.client.post(f"/v1/runs/{run_id}/evaluation-round", json={})

        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["status"], "stale")
        market = next(item for item in result["roles"] if item["role"] == "market")
        self.assertEqual(market["status"], "stale")
        self.assertIsNone(market["brief"])
        self.assertEqual(market["failure_code"], "snapshot_changed")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), state_after_event["run"])
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}/trace").json(), state_after_event["trace"])
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["ledger"], state_after_event["ledger"])
        self.assertIsNone(self.client.get(f"/v1/runs/{run_id}/evaluation-round").json()["round"])

    def test_evaluation_round_claims_are_atomic_across_sqlite_app_instances(self) -> None:
        run_id = self.create_run()
        run_before = self.client.get(f"/v1/runs/{run_id}").json()
        trace_before = self.client.get(f"/v1/runs/{run_id}/trace").json()
        second_client = self.new_client(create_app(self.db_path))
        market_entered = threading.Event()
        release_market = threading.Event()
        calls: dict[str, int] = {
            "market": 0, "service": 0, "health_capacity": 0, "decision": 0,
        }
        calls_lock = threading.Lock()
        original = _evaluate_round_role

        def controlled_role(role, requested_run_id, handlers):
            with calls_lock:
                calls[role] += 1
                role_call = calls[role]
            if role == "market" and role_call == 1:
                market_entered.set()
                if not release_market.wait(timeout=10):
                    raise TimeoutError("the first market claim was not released")
            return original(role, requested_run_id, handlers)

        settings = {"MODEL_ROUTE": "deterministic", "GROQ_ADVISOR_ENABLED": "false"}
        with second_client, patch(
            "api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default),
        ), patch("api._evaluate_round_role", side_effect=controlled_role):
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="round-claims") as pool:
                first_future = pool.submit(
                    self.client.post, f"/v1/runs/{run_id}/evaluation-round", json={},
                )
                try:
                    self.assertTrue(market_entered.wait(timeout=5), "the first instance did not claim market")
                    second = second_client.post(f"/v1/runs/{run_id}/evaluation-round", json={})
                    self.assertEqual(second.status_code, 200, second.text)
                    self.assertEqual(second.json()["status"], "running")
                finally:
                    release_market.set()
                first = first_future.result(timeout=10)

        self.assertEqual(first.status_code, 200, first.text)
        final_round = self.client.get(f"/v1/runs/{run_id}/evaluation-round").json()["round"]
        self.assertEqual(final_round["status"], "complete")
        self.assertEqual(calls, {
            "market": 1, "service": 1, "health_capacity": 1, "decision": 1,
        })
        with Store(self.db_path).connection() as connection:
            claims = connection.execute(
                "SELECT role, status, attempt, fencing_token FROM evaluation_briefs "
                "WHERE round_id = ? ORDER BY role",
                (final_round["round_id"],),
            ).fetchall()
        self.assertEqual(
            [(row["status"], row["attempt"], row["fencing_token"]) for row in claims],
            [("completed", 1, 1)] * 4,
        )
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), run_before)
        trace_after = self.client.get(f"/v1/runs/{run_id}/trace").json()
        new_events = [item for item in trace_after["items"] if item["seq"] > len(trace_before["items"])]
        self.assertEqual([item["type"] for item in new_events], ["plan.set_created"])

    def test_evaluation_round_takeover_fences_late_sqlite_worker(self) -> None:
        run_id = self.create_run()
        run_before = self.client.get(f"/v1/runs/{run_id}").json()
        trace_before = self.client.get(f"/v1/runs/{run_id}/trace").json()
        second_client = self.new_client(create_app(self.db_path))
        old_worker_entered = threading.Event()
        release_old_worker = threading.Event()
        market_calls = 0
        calls_lock = threading.Lock()
        original = _evaluate_round_role

        def controlled_role(role, requested_run_id, handlers):
            nonlocal market_calls
            result = original(role, requested_run_id, handlers)
            if role == "market":
                with calls_lock:
                    market_calls += 1
                    claim_number = market_calls
                if claim_number == 1:
                    result["summary"] = "expired worker result"
                    old_worker_entered.set()
                    if not release_old_worker.wait(timeout=10):
                        raise TimeoutError("the expired worker was not released")
                else:
                    result["summary"] = "takeover worker result"
            return result

        settings = {"MODEL_ROUTE": "deterministic", "GROQ_ADVISOR_ENABLED": "false"}
        with second_client, patch(
            "api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default),
        ), patch("api._evaluate_round_role", side_effect=controlled_role):
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="expired-round") as pool:
                old_future = pool.submit(
                    self.client.post, f"/v1/runs/{run_id}/evaluation-round", json={},
                )
                try:
                    self.assertTrue(old_worker_entered.wait(timeout=5), "the first role claim did not start")
                    with Store(self.db_path).transaction() as connection:
                        round_row = connection.execute(
                            "SELECT round_id FROM evaluation_rounds WHERE run_id = ?",
                            (run_id,),
                        ).fetchone()
                        connection.execute(
                            "UPDATE evaluation_briefs SET lease_until = '2000-01-01T00:00:00+00:00' "
                            "WHERE round_id = ? AND role = 'market'",
                            (round_row["round_id"],),
                        )
                    takeover = second_client.post(f"/v1/runs/{run_id}/evaluation-round", json={})
                    self.assertEqual(takeover.status_code, 200, takeover.text)
                    self.assertEqual(takeover.json()["status"], "complete")
                    market = next(item for item in takeover.json()["roles"] if item["role"] == "market")
                    self.assertEqual(
                        market["brief"]["assessment"]["summary"], "takeover worker result",
                    )
                finally:
                    release_old_worker.set()
                old_response = old_future.result(timeout=10)

        self.assertEqual(old_response.status_code, 200, old_response.text)
        with Store(self.db_path).connection() as connection:
            saved = connection.execute(
                "SELECT status, attempt, fencing_token, brief_json FROM evaluation_briefs "
                "WHERE round_id = ? AND role = 'market'",
                (takeover.json()["round_id"],),
            ).fetchone()
        self.assertEqual((saved["status"], saved["attempt"], saved["fencing_token"]),
                         ("completed", 2, 2))
        self.assertEqual(
            json.loads(saved["brief_json"])["assessment"]["summary"], "takeover worker result",
        )
        self.assertEqual(market_calls, 2)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), run_before)
        trace_after = self.client.get(f"/v1/runs/{run_id}/trace").json()
        new_events = [item for item in trace_after["items"] if item["seq"] > len(trace_before["items"])]
        self.assertEqual([item["type"] for item in new_events], ["plan.set_created"])

    def test_evaluation_round_discards_late_decision_after_snapshot_change(self) -> None:
        run_id = self.create_run()
        initial_run = self.client.get(f"/v1/runs/{run_id}").json()
        initial_trace = self.client.get(f"/v1/runs/{run_id}/trace").json()
        settings = {"MODEL_ROUTE": "deterministic", "GROQ_ADVISOR_ENABLED": "false"}
        state_after_event: dict[str, object] = {}

        def return_late_result(role, requested_run_id, handlers):
            result = _evaluate_round_role(role, requested_run_id, handlers)
            if role == "decision":
                changed = self.client.post(f"/v1/runs/{run_id}/events", json={
                    "type": "reservation.created",
                    "expected_version": 0,
                    "idempotency_key": "round-stale-decision-reservation",
                    "reservation_id": "round-stale-decision-swap",
                    "family": "X",
                    "due_at": "17:15",
                    "min_energy_kwh": 4.25,
                })
                self.assertEqual(changed.status_code, 200, changed.text)
                state_after_event["run"] = self.client.get(f"/v1/runs/{run_id}").json()
                state_after_event["trace"] = self.client.get(f"/v1/runs/{run_id}/trace").json()
            return result

        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            with patch("api._evaluate_round_role", side_effect=return_late_result):
                response = self.client.post(f"/v1/runs/{run_id}/evaluation-round", json={})

        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["status"], "stale")
        decision = next(item for item in result["roles"] if item["role"] == "decision")
        self.assertEqual(decision["status"], "stale")
        self.assertIsNone(decision["brief"])
        self.assertEqual(decision["failure_code"], "snapshot_changed")
        self.assertEqual(state_after_event["run"]["snapshot_version"], initial_run["snapshot_version"] + 1)
        self.assertEqual(state_after_event["run"]["ledger"], initial_run["ledger"])
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), state_after_event["run"])
        final_trace = self.client.get(f"/v1/runs/{run_id}/trace").json()
        self.assertEqual(final_trace, state_after_event["trace"])
        new_events = [item for item in final_trace["items"] if item["seq"] > len(initial_trace["items"])]
        self.assertCountEqual([item["type"] for item in new_events], ["plan.set_created", "reservation.created"])
        with Store(self.db_path).connection() as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM decision_quotes WHERE run_id = ?", (run_id,),
            ).fetchone()[0], 1)

    def test_three_provider_failures_return_identified_deterministic_fallback(self) -> None:
        run_id = self.create_run()
        before = self.client.get(f"/v1/runs/{run_id}").json()
        trace_before = self.client.get(f"/v1/runs/{run_id}/trace").json()
        calls: list[str] = []

        def transport(request, timeout: float):
            self.assertLessEqual(timeout, 3.5)
            calls.append(request.full_url)
            if request.full_url.startswith("https://api.groq.com/"):
                raise HTTPError(
                    request.full_url, 429, "stubbed quota", {"Retry-After": "90"}, BytesIO(b""),
                )
            raise HTTPError(request.full_url, 503, "stubbed outage", {}, BytesIO(b""))

        settings = {
            "MODEL_ROUTE": "groq,cloudflare,gemini,deterministic",
            "GROQ_ADVISOR_ENABLED": "true",
            "GROQ_API_KEY": "groq-test-secret",
            "CLOUDFLARE_PROJECT_ELIGIBILITY_CONFIRMED": "true",
            "CLOUDFLARE_ACCOUNT_ID": "a" * 32,
            "CLOUDFLARE_API_TOKEN": "cloudflare-test-secret",
            "GEMINI_API_KEY": "gemini-test-secret",
            "GEMINI_PROJECT_ELIGIBILITY_CONFIRMED": "true",
        }
        client = self.new_client(create_app(self.db_path, provider_transport=transport))
        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            with client:
                market = client.post(f"/v1/runs/{run_id}/market-assessment", json={})
                service = client.post(f"/v1/runs/{run_id}/service-assessment", json={})

        self.assertEqual(market.status_code, 200, market.text)
        self.assertEqual(service.status_code, 200, service.text)
        market_result = market.json()
        service_result = service.json()
        self.assertEqual((market_result["availability"], market_result["provider"], market_result["model"]),
                         ("DETERMINISTIC", None, None))
        self.assertEqual(market_result["fallback_reason"], "provider_unavailable")
        self.assertEqual(market_result["status"], "DEGRADED")
        self.assertEqual(market_result["evidence_ids"], [
            "market.tariff_profile", "market.price_scope", "market.current_gross_spread",
        ])
        self.assertEqual((service_result["availability"], service_result["provider"], service_result["model"]),
                         ("DETERMINISTIC", None, None))
        self.assertEqual(service_result["fallback_reason"], "provider_unavailable")
        self.assertEqual(service_result["status"], "OK")
        self.assertEqual(service_result["evidence_ids"], ["service.queue.summary"])
        # The 429 opens Groq's per-router circuit; service must skip it until Retry-After.
        self.assertEqual(len(calls), 5)
        self.assertTrue(calls[0].startswith("https://api.groq.com/"))
        self.assertTrue(calls[1].startswith("https://api.cloudflare.com/"))
        self.assertIn("generativelanguage.googleapis.com", calls[2])
        self.assertTrue(calls[3].startswith("https://api.cloudflare.com/"))
        self.assertIn("generativelanguage.googleapis.com", calls[4])
        self.assertNotIn("test-secret", market.text + service.text)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), before)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}/trace").json(), trace_before)

    def test_market_assessment_rejects_invalid_schema_risk_evidence_version_and_hash(self) -> None:
        run_id = self.create_run()

        def invalid_completion(kind: str):
            def completion(payload: dict[str, object], _: dict[str, object]) -> str:
                result = {
                    "contract_version": "market-assessment.v2",
                    "snapshot_version": payload["snapshot_version"],
                    "input_hash": payload["input_hash"],
                    "status": "DEGRADED",
                    "summary": "Current gross spread is negative; net profitability is unassessed.",
                    "risk_codes": ["GROSS_SPREAD_NEGATIVE", "NO_FUTURE_PRICE_SIGNAL"],
                    "evidence_ids": ["market.current_gross_spread", "market.price_scope"],
                }
                if kind == "schema":
                    return "{invalid json"
                if kind == "power":
                    result["summary"] = "Export four kilowatts now."
                if kind == "number_word":
                    result["summary"] = "The tariff is three per unit."
                if kind == "evidence":
                    result["evidence_ids"] = ["model.created.id"]
                if kind == "risk":
                    result["risk_codes"] = ["GROSS_SPREAD_POSITIVE", "NO_FUTURE_PRICE_SIGNAL"]
                if kind == "status":
                    result["status"] = "OK"
                if kind == "version":
                    result["snapshot_version"] += 1
                if kind == "contract_version":
                    result["contract_version"] = "market-assessment.v1"
                if kind == "hash":
                    result["input_hash"] = "0" * 64
                return json.dumps(result)
            return completion

        for kind in (
            "schema", "power", "number_word", "evidence", "risk", "status",
            "version", "contract_version", "hash",
        ):
            with self.subTest(kind=kind):
                client = self.new_client(
                    create_app(self.db_path, market_completion=invalid_completion(kind))
                )
                with client:
                    response = client.post(f"/v1/runs/{run_id}/market-assessment", json={})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["availability"], "UNAVAILABLE")
                self.assertEqual(response.json()["status"], "ABSTAIN")
                self.assertEqual(response.json()["provider"], None)
                self.assertEqual(response.json()["evidence_ids"], [])

    def test_market_assessment_failure_does_not_mutate_run_or_ledger(self) -> None:
        run_id = self.create_run()
        before = self.client.get(f"/v1/runs/{run_id}").json()
        trace_before = self.client.get(f"/v1/runs/{run_id}/trace").json()

        def failing_completion(_: dict[str, object], __: dict[str, object]) -> str:
            raise RuntimeError("private provider details")

        client = self.new_client(create_app(self.db_path, market_completion=failing_completion))
        with client:
            response = client.post(f"/v1/runs/{run_id}/market-assessment", json={})
        result = response.json()
        self.assertEqual((response.status_code, result["availability"], result["status"]),
                         (200, "UNAVAILABLE", "ABSTAIN"))
        self.assertNotIn("private provider details", response.text)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), before)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}/trace").json(), trace_before)

    def test_market_assessment_discards_late_result_after_snapshot_change_without_ledger_effects(self) -> None:
        run_id = self.create_run()
        before = self.client.get(f"/v1/runs/{run_id}").json()
        after_event: dict[str, object] = {}

        def delayed_completion(payload: dict[str, object], _: dict[str, object]) -> str:
            after_event["event_response"] = self.client.post(f"/v1/runs/{run_id}/events", json={
                "type": "pack.availability_changed",
                "expected_version": payload["snapshot_version"],
                "idempotency_key": "late-market-assessment-event",
                "pack_id": "A",
                "available": False,
            })
            after_event["run"] = self.client.get(f"/v1/runs/{run_id}").json()
            after_event["trace"] = self.client.get(f"/v1/runs/{run_id}/trace").json()
            return json.dumps({
                "contract_version": "market-assessment.v2",
                "snapshot_version": payload["snapshot_version"],
                "input_hash": payload["input_hash"],
                "status": "DEGRADED",
                "summary": "Current gross spread is negative; net profitability is unassessed.",
                "risk_codes": ["GROSS_SPREAD_NEGATIVE", "NO_FUTURE_PRICE_SIGNAL"],
                "evidence_ids": ["market.current_gross_spread", "market.price_scope"],
            })

        client = self.new_client(create_app(self.db_path, market_completion=delayed_completion))
        with client:
            response = client.post(f"/v1/runs/{run_id}/market-assessment", json={})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(after_event["event_response"].status_code, 200)
        result = response.json()
        self.assertEqual(result["availability"], "UNAVAILABLE")
        self.assertEqual(result["unavailable_reason"], "snapshot_changed")
        final_run = self.client.get(f"/v1/runs/{run_id}").json()
        final_trace = self.client.get(f"/v1/runs/{run_id}/trace").json()
        self.assertEqual(after_event["run"]["snapshot_version"], before["snapshot_version"] + 1)
        self.assertEqual(after_event["run"]["ledger"], before["ledger"])
        self.assertEqual(final_run, after_event["run"])
        self.assertEqual(final_trace, after_event["trace"])

    def test_market_assessment_without_secret_is_deterministic(self) -> None:
        run_id = self.create_run()
        settings = {"GROQ_API_KEY": "", "GROQ_ADVISOR_ENABLED": "true"}
        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            client = self.new_client(create_app(self.db_path))
            with client:
                response = client.post(f"/v1/runs/{run_id}/market-assessment", json={})
        result = response.json()
        self.assertEqual((response.status_code, result["availability"], result["status"]),
                         (200, "DETERMINISTIC", "DEGRADED"))
        self.assertEqual(result["fallback_reason"], "secret_missing")
        self.assertIsNone(result["unavailable_reason"])
        self.assertIsNone(result["provider"])
        self.assertIsNone(result["model"])
        self.assertNotIn("GROQ_API_KEY", response.text)

    def test_market_assessment_without_opt_in_is_deterministic_without_http(self) -> None:
        run_id = self.create_run()
        settings = {"GROQ_API_KEY": "dummy-test-key"}
        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            with patch("provider_routing._provider_transport") as provider_client:
                client = self.new_client(create_app(self.db_path))
                with client:
                    response = client.post(f"/v1/runs/{run_id}/market-assessment", json={})
                provider_client.assert_not_called()
        result = response.json()
        self.assertEqual((response.status_code, result["availability"], result["status"]),
                         (200, "DETERMINISTIC", "DEGRADED"))
        self.assertEqual(result["fallback_reason"], "provider_disabled")
        self.assertIsNone(result["unavailable_reason"])
        self.assertIsNone(result["provider"])
        self.assertIsNone(result["model"])

    def test_service_assessment_accepts_only_server_evidence_and_minimal_service_facts(self) -> None:
        run_id = self.create_run()
        step = self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 0,
            "idempotency_key": "service-risk-step",
        })
        self.assertEqual(step.status_code, 200, step.text)
        before = self.client.get(f"/v1/runs/{run_id}").json()
        trace_before = self.client.get(f"/v1/runs/{run_id}/trace").json()
        calls: list[tuple[dict[str, object], dict[str, object]]] = []

        def completion(payload: dict[str, object], schema: dict[str, object]) -> str:
            calls.append((payload, schema))
            return json.dumps({
                "contract_version": "service-assessment.v2",
                "snapshot_version": payload["snapshot_version"],
                "input_hash": payload["input_hash"],
                "status": "DEGRADED",
                "risk_codes": ["DEADLINE_AT_RISK"],
                "evidence_ids": ["service.queue.slot_1"],
            })

        client = self.new_client(create_app(self.db_path, service_completion=completion))
        with client:
            response = client.post(f"/v1/runs/{run_id}/service-assessment", json={})

        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        payload, schema = calls[0]
        self.assertEqual((result["availability"], result["status"]), ("LIVE", "DEGRADED"))
        self.assertEqual(result["risk_codes"], ["DEADLINE_AT_RISK"])
        self.assertEqual(result["provider"], "groq")
        self.assertEqual(result["model"], "openai/gpt-oss-20b")
        self.assertEqual(result["snapshot_version"], before["snapshot_version"])
        self.assertIn("service.queue.slot_1", payload["allowed_evidence_ids"])
        self.assertIn("DEADLINE_AT_RISK", payload["allowed_risk_codes"])
        self.assertEqual(
            schema["properties"]["evidence_ids"]["items"]["enum"],
            payload["allowed_evidence_ids"],
        )
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(
            payload["input_hash"],
            hashlib.sha256(json.dumps(
                {key: value for key, value in payload.items() if key != "input_hash"},
                sort_keys=True, separators=(",", ":"), allow_nan=False,
            ).encode("utf-8")).hexdigest(),
        )
        self.assertNotIn("run_id", payload)
        self.assertNotIn("packs", payload)
        self.assertNotIn("ledger", payload)
        self.assertNotIn("swap_ledger", payload)
        self.assertNotIn("reservation_id", json.dumps(payload))
        self.assertNotIn("pack_id", json.dumps(payload))
        self.assertNotIn("swap-a", json.dumps(payload))
        self.assertNotIn("due_at", json.dumps(payload))
        self.assertNotIn("price", json.dumps(payload).lower())
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), before)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}/trace").json(), trace_before)

    def test_service_assessment_rejects_invalid_payload_risk_evidence_hash_and_versions(self) -> None:
        run_id = self.create_run()
        self.client.post(f"/v1/runs/{run_id}/step", json={
            "expected_version": 0,
            "idempotency_key": "service-invalid-step",
        }).raise_for_status()

        def invalid_completion(kind: str):
            def completion(payload: dict[str, object], _: dict[str, object]) -> str:
                result: dict[str, object] = {
                    "contract_version": "service-assessment.v2",
                    "snapshot_version": payload["snapshot_version"],
                    "input_hash": payload["input_hash"],
                    "status": "DEGRADED",
                    "risk_codes": ["DEADLINE_AT_RISK"],
                    "evidence_ids": ["service.queue.slot_1"],
                }
                if kind == "schema":
                    return "{invalid json"
                if kind == "payload":
                    result["summary"] = "Reserve pack A now."
                if kind == "risk":
                    result["risk_codes"] = ["CHOOSE_DISPATCH_KW"]
                if kind == "unsupported_risk":
                    result["risk_codes"] = ["FAMILY_COMPATIBILITY_GAP"]
                if kind == "evidence":
                    result["evidence_ids"] = ["model.created.id"]
                if kind == "unsupported_citation":
                    result["evidence_ids"] = ["service.queue.summary"]
                if kind == "version":
                    result["snapshot_version"] = payload["snapshot_version"] + 1
                if kind == "contract_version":
                    result["contract_version"] = "service-assessment.v1"
                if kind == "hash":
                    result["input_hash"] = "0" * 64
                if kind == "inconsistent_status":
                    result["status"] = "OK"
                    result["risk_codes"] = []
                    result["evidence_ids"] = ["service.queue.summary"]
                return json.dumps(result)
            return completion

        for kind in (
            "schema", "payload", "risk", "unsupported_risk", "evidence",
            "unsupported_citation", "version", "contract_version", "hash",
            "inconsistent_status",
        ):
            with self.subTest(kind=kind):
                client = self.new_client(
                    create_app(self.db_path, service_completion=invalid_completion(kind))
                )
                with client:
                    response = client.post(f"/v1/runs/{run_id}/service-assessment", json={})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["availability"], "UNAVAILABLE")
                self.assertEqual(response.json()["status"], "ABSTAIN")
                self.assertIsNone(response.json()["provider"])
                self.assertEqual(response.json()["risk_codes"], [])
                self.assertEqual(response.json()["evidence_ids"], [])

    def test_service_assessment_flags_family_gap_and_dispatchable_stock_shortfall(self) -> None:
        family_run = self.create_run()
        for version, pack_id, key in ((0, "A", "service-no-x-a"), (1, "B", "service-no-x-b")):
            changed = self.client.post(f"/v1/runs/{family_run}/events", json={
                "type": "pack.availability_changed",
                "expected_version": version,
                "idempotency_key": key,
                "pack_id": pack_id,
                "available": False,
            })
            self.assertEqual(changed.status_code, 200, changed.text)

        def evidence_completion(expected_code: str):
            def completion(payload: dict[str, object], _: dict[str, object]) -> str:
                risk_codes = payload["allowed_risk_codes"]
                self.assertEqual(risk_codes, [expected_code])
                evidence_ids = payload["allowed_evidence_ids"]
                citations = ["service.inventory.family_X"]
                citations.extend(
                    item for item in evidence_ids
                    if item.startswith("service.queue.slot_")
                )
                return json.dumps({
                    "contract_version": "service-assessment.v2",
                    "snapshot_version": payload["snapshot_version"],
                    "input_hash": payload["input_hash"],
                    "status": "DEGRADED",
                    "risk_codes": risk_codes,
                    "evidence_ids": citations,
                })
            return completion

        family_client = self.new_client(
            create_app(self.db_path, service_completion=evidence_completion("FAMILY_COMPATIBILITY_GAP"))
        )
        with family_client:
            family_result = family_client.post(
                f"/v1/runs/{family_run}/service-assessment", json={},
            ).json()
        self.assertEqual(family_result["availability"], "LIVE")
        self.assertEqual(family_result["risk_codes"], ["FAMILY_COMPATIBILITY_GAP"])
        self.assertIn("service.inventory.family_X", family_result["evidence_ids"])

        stock_run = self.create_run()
        for version, reservation_id, due_at, minimum_energy in (
            (0, "service-stock-b", "17:45", 4.25),
            (1, "service-stock-c", "18:00", 4.00),
        ):
            added = self.client.post(f"/v1/runs/{stock_run}/events", json={
                "type": "reservation.created",
                "expected_version": version,
                "idempotency_key": f"add-{reservation_id}",
                "reservation_id": reservation_id,
                "family": "X",
                "due_at": due_at,
                "min_energy_kwh": minimum_energy,
            })
            self.assertEqual(added.status_code, 200, added.text)
        stock_client = self.new_client(
            create_app(self.db_path, service_completion=evidence_completion("DISPATCHABLE_STOCK_SHORTFALL"))
        )
        with stock_client:
            stock_response = stock_client.post(
                f"/v1/runs/{stock_run}/service-assessment", json={},
            )
        self.assertEqual(stock_response.status_code, 200, stock_response.text)
        stock_result = stock_response.json()
        self.assertEqual(stock_result["availability"], "LIVE")
        self.assertEqual(stock_result["risk_codes"], ["DISPATCHABLE_STOCK_SHORTFALL"])
        self.assertIn("service.inventory.family_X", stock_result["evidence_ids"])

    def test_service_assessment_unavailable_and_provider_error_do_not_mutate_state(self) -> None:
        run_id = self.create_run()
        before = self.client.get(f"/v1/runs/{run_id}").json()
        trace_before = self.client.get(f"/v1/runs/{run_id}/trace").json()

        def failing_completion(_: dict[str, object], __: dict[str, object]) -> str:
            raise RuntimeError("private provider details")

        client = self.new_client(create_app(self.db_path, service_completion=failing_completion))
        with client:
            response = client.post(f"/v1/runs/{run_id}/service-assessment", json={})
        result = response.json()
        self.assertEqual((response.status_code, result["availability"], result["status"]),
                         (200, "UNAVAILABLE", "ABSTAIN"))
        self.assertNotIn("private provider details", response.text)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), before)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}/trace").json(), trace_before)

    def test_service_assessment_rejects_a_snapshot_changed_during_provider_wait(self) -> None:
        run_id = self.create_run()

        def completion(payload: dict[str, object], _: dict[str, object]) -> str:
            changed = self.client.post(f"/v1/runs/{run_id}/events", json={
                "type": "pack.availability_changed",
                "expected_version": 0,
                "idempotency_key": "service-snapshot-change",
                "pack_id": "C",
                "available": False,
            })
            self.assertEqual(changed.status_code, 200, changed.text)
            return json.dumps({
                "contract_version": "service-assessment.v2",
                "snapshot_version": payload["snapshot_version"],
                "input_hash": payload["input_hash"],
                "status": "OK",
                "risk_codes": [],
                "evidence_ids": ["service.queue.summary"],
            })

        client = self.new_client(create_app(self.db_path, service_completion=completion))
        with client:
            response = client.post(f"/v1/runs/{run_id}/service-assessment", json={})
        self.assertEqual(response.json()["availability"], "UNAVAILABLE")
        self.assertEqual(response.json()["unavailable_reason"], "snapshot_changed")
        self.assertEqual(response.json()["status"], "ABSTAIN")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json()["snapshot_version"], 1)

    def test_service_assessment_without_secret_is_deterministic_without_http(self) -> None:
        run_id = self.create_run()
        settings = {"GROQ_API_KEY": "", "GROQ_ADVISOR_ENABLED": "true"}
        with patch("api.os.environ.get", side_effect=lambda key, default=None: settings.get(key, default)):
            with patch("provider_routing._provider_transport") as provider_client:
                client = self.new_client(create_app(self.db_path))
                with client:
                    response = client.post(f"/v1/runs/{run_id}/service-assessment", json={})
                provider_client.assert_not_called()
        result = response.json()
        self.assertEqual((response.status_code, result["availability"], result["status"]),
                         (200, "DETERMINISTIC", "OK"))
        self.assertEqual(result["fallback_reason"], "secret_missing")
        self.assertNotIn("GROQ_API_KEY", response.text)

    def test_service_assessment_without_opt_in_is_deterministic_without_http_or_secret_read(self) -> None:
        run_id = self.create_run()

        def env_get(key: str, default: str | None = None):
            if key == "GROQ_ADVISOR_ENABLED":
                return "false"
            if key == "GROQ_API_KEY":
                raise AssertionError("secret read before opt-in")
            return default

        with patch("api.os.environ.get", side_effect=env_get):
            with patch("provider_routing._provider_transport") as provider_client:
                client = self.new_client(create_app(self.db_path))
                with client:
                    response = client.post(f"/v1/runs/{run_id}/service-assessment", json={})
                provider_client.assert_not_called()
        result = response.json()
        self.assertEqual((response.status_code, result["availability"], result["status"]),
                         (200, "DETERMINISTIC", "OK"))
        self.assertEqual(result["fallback_reason"], "provider_disabled")

    def test_health_capacity_assessment_is_versioned_synthetic_allowlisted_and_read_only(self) -> None:
        run_id = self.create_run()
        before = self.client.get(f"/v1/runs/{run_id}").json()
        trace_before = self.client.get(f"/v1/runs/{run_id}/trace").json()

        with patch("provider_routing.ProviderRouter.complete") as provider_client:
            response = self.client.post(
                f"/v1/runs/{run_id}/health-capacity-assessment", json={},
            )
            repeated = self.client.post(
                f"/v1/runs/{run_id}/health-capacity-assessment", json={},
            )
            provider_client.assert_not_called()

        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result, repeated.json())
        self.assertEqual(result["contract_version"], "health-capacity-assessment.v1")
        self.assertEqual(result["source"], "LOCAL_SYNTHETIC_RULES")
        self.assertEqual(
            result["wear_proxy_method"],
            "CUMULATIVE_CHARGE_ADDED_PLUS_ENERGY_REMOVED_KWH",
        )
        self.assertEqual((result["snapshot_version"], result["status"]), (0, "OK"))
        self.assertRegex(result["input_hash"], r"^[0-9a-f]{64}$")
        self.assertEqual(result["risk_codes"], [])
        self.assertEqual(result["recommendations"], [])
        self.assertEqual(len(result["observations"]), 3)
        observation_evidence = {
            evidence_id
            for observation in result["observations"]
            for evidence_id in observation["evidence_ids"]
        }
        self.assertEqual(set(result["evidence_ids"]), observation_evidence)
        self.assertEqual(len(result["evidence_ids"]), len(set(result["evidence_ids"])))
        self.assertTrue(all(item["throughput_proxy_kwh"] == 0.0 for item in result["observations"]))
        self.assertNotIn("provider", result)
        self.assertNotIn("model", result)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), before)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}/trace").json(), trace_before)

    def test_health_capacity_assessment_recommends_conservative_unavailability(self) -> None:
        run_id = self.create_run()
        initial = self.client.post(
            f"/v1/runs/{run_id}/health-capacity-assessment", json={},
        ).json()
        event = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "pack.availability_changed",
            "expected_version": 0,
            "idempotency_key": "health-pack-unavailable",
            "pack_id": "A",
            "available": False,
        })
        self.assertEqual(event.status_code, 200, event.text)
        before = self.client.get(f"/v1/runs/{run_id}").json()
        trace_before = self.client.get(f"/v1/runs/{run_id}/trace").json()

        with patch("provider_routing.ProviderRouter.complete") as provider_client:
            response = self.client.post(
                f"/v1/runs/{run_id}/health-capacity-assessment", json={},
            )
            provider_client.assert_not_called()

        result = response.json()
        self.assertEqual((response.status_code, result["status"]), (200, "DEGRADED"))
        self.assertNotEqual(result["input_hash"], initial["input_hash"])
        self.assertEqual(result["risk_codes"], ["PACK_UNAVAILABLE"])
        self.assertEqual(result["recommendations"], [{
            "pack_id": "A",
            "code": "KEEP_UNAVAILABLE",
            "evidence_ids": ["health.pack.A.state"],
        }])
        self.assertIn("health.pack.A.state", result["evidence_ids"])
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), before)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}/trace").json(), trace_before)

    def test_health_capacity_assessment_keeps_quarantined_return_out_of_service(self) -> None:
        run_id = self.create_run()
        fulfilled = self.client.post(f"/v1/runs/{run_id}/events", json={
            "type": "swap.fulfilled",
            "expected_version": 0,
            "idempotency_key": "health-return-quarantine",
            "reservation_id": "swap-a",
            "delivered_pack_id": "A",
            "returned_pack_id": "return-swap-a",
            "returned_energy_kwh": 1.5,
        })
        self.assertEqual(fulfilled.status_code, 200, fulfilled.text)
        before = self.client.get(f"/v1/runs/{run_id}").json()
        trace_before = self.client.get(f"/v1/runs/{run_id}/trace").json()

        with patch("provider_routing.ProviderRouter.complete") as provider_client:
            response = self.client.post(
                f"/v1/runs/{run_id}/health-capacity-assessment", json={},
            )
            provider_client.assert_not_called()

        result = response.json()
        self.assertEqual((response.status_code, result["status"]), (200, "DEGRADED"))
        self.assertIn("PACK_QUARANTINED", result["risk_codes"])
        self.assertIn({
            "pack_id": "return-swap-a",
            "code": "KEEP_QUARANTINED",
            "evidence_ids": ["health.pack.return-swap-a.state"],
        }, result["recommendations"])
        returned_pack = next(item for item in result["observations"] if item["pack_id"] == "return-swap-a")
        self.assertEqual(returned_pack["availability_status"], "QUARANTINED")
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}").json(), before)
        self.assertEqual(self.client.get(f"/v1/runs/{run_id}/trace").json(), trace_before)

    def test_health_capacity_assessment_recommends_zero_export_at_reserve_floor(self) -> None:
        simulation = Simulation(
            packs=(Pack("A", "X", 1.0, 1.0, 1.0),),
            reservations=(),
        )
        row = {
            "state_json": json.dumps(_state_from_simulation(simulation)),
            "snapshot_version": 0,
        }
        payload, _, _ = _health_capacity_assessment_input(row)
        result = _build_health_capacity_assessment(payload)
        self.assertEqual(result["status"], "DEGRADED")
        self.assertEqual(result["risk_codes"], ["NO_EXPORT_HEADROOM"])
        self.assertEqual(result["recommendations"], [{
            "pack_id": "A",
            "code": "REDUCE_EXPORT_TO_ZERO",
            "evidence_ids": ["health.pack.A.capacity"],
        }])

    def test_health_capacity_assessment_abstains_on_hash_or_snapshot_drift(self) -> None:
        run_id = self.create_run()
        real_builder = _build_health_capacity_assessment

        def tampered_hash(payload: dict[str, object]) -> dict[str, object]:
            return {**real_builder(payload), "input_hash": "0" * 64}

        with patch("api._build_health_capacity_assessment", side_effect=tampered_hash):
            tampered = self.client.post(
                f"/v1/runs/{run_id}/health-capacity-assessment", json={},
            ).json()
        self.assertEqual((tampered["status"], tampered["abstain_reason"]),
                         ("ABSTAIN", "INVALID_RESPONSE"))
        self.assertEqual(tampered["evidence_ids"], [])
        self.assertEqual(tampered["recommendations"], [])

        def unknown_evidence(payload: dict[str, object]) -> dict[str, object]:
            result = real_builder(payload)
            return {**result, "evidence_ids": [*result["evidence_ids"], "health.pack.not-allowed.state"]}

        with patch("api._build_health_capacity_assessment", side_effect=unknown_evidence):
            unallowlisted = self.client.post(
                f"/v1/runs/{run_id}/health-capacity-assessment", json={},
            ).json()
        self.assertEqual((unallowlisted["status"], unallowlisted["abstain_reason"]),
                         ("ABSTAIN", "INVALID_RESPONSE"))
        self.assertEqual(unallowlisted["evidence_ids"], [])

        real_input = _health_capacity_assessment_input
        calls = 0

        def changed_snapshot(row):
            nonlocal calls
            payload, evidence_ids, risk_evidence = real_input(row)
            calls += 1
            if calls == 2:
                payload = {**payload, "snapshot_version": payload["snapshot_version"] + 1}
            return payload, evidence_ids, risk_evidence

        with patch("api._health_capacity_assessment_input", side_effect=changed_snapshot):
            drifted = self.client.post(
                f"/v1/runs/{run_id}/health-capacity-assessment", json={},
            ).json()
        self.assertEqual((drifted["status"], drifted["abstain_reason"]),
                         ("ABSTAIN", "SNAPSHOT_CHANGED"))
        self.assertEqual(drifted["evidence_ids"], [])
        self.assertEqual(drifted["observations"], [])
        self.assertEqual(drifted["recommendations"], [])


if __name__ == "__main__":
    unittest.main()
