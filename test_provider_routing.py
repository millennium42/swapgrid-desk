from __future__ import annotations

import json
from datetime import datetime, timezone
from io import BytesIO
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request
import unittest

from provider_routing import (
    AttemptReservation,
    MAX_REQUEST_BYTES,
    PlanToolOrAnswerRequest,
    RoutingBudget,
    MAX_PROVIDER_ATTEMPTS,
    PROVIDER_MODELS,
    ProviderRouter,
    ProviderRoutingError,
    _provider_transport,
    has_deterministic_fallback,
    parse_model_route,
)


class FakeResponse:
    def __init__(self, body: bytes, status: int = 200, headers: dict[str, str] | None = None):
        self.body = body
        self.status = status
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, limit: int) -> bytes:
        return self.body[:limit]


class FakeTransport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[tuple[Request, float]] = []

    def __call__(self, request: Request, timeout: float):
        self.calls.append((request, timeout))
        if not self.responses:
            raise AssertionError("unexpected provider HTTP attempt")
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def openai_response(content: str) -> FakeResponse:
    return FakeResponse(json.dumps({"choices": [{"message": {"content": content}}]}).encode())


def gemini_response(content: str) -> FakeResponse:
    return FakeResponse(json.dumps({
        "id": "test-interaction-01",
        "model": "gemini-3.5-flash-lite",
        "object": "interaction",
        "status": "completed",
        "steps": [{"type": "model_output", "content": [{"type": "text", "text": content}]}],
    }).encode())


def http_error(url: str, status: int, headers: dict[str, str] | None = None) -> HTTPError:
    return HTTPError(url, status, "stubbed provider response", headers or {}, BytesIO(b""))


def test_env() -> dict[str, str]:
    return {
        "GROQ_ADVISOR_ENABLED": "true",
        "GROQ_API_KEY": "groq-test-secret",
        "CLOUDFLARE_PROJECT_ELIGIBILITY_CONFIRMED": "true",
        "CLOUDFLARE_ACCOUNT_ID": "a" * 32,
        "CLOUDFLARE_API_TOKEN": "cloudflare-test-secret",
        "GEMINI_API_KEY": "gemini-test-secret",
        "GEMINI_PROJECT_ELIGIBILITY_CONFIRMED": "true",
    }


class ProviderRoutingTests(unittest.TestCase):
    def complete(
        self,
        router: ProviderRouter,
        route: str,
        env: dict[str, str],
        validator=None,
        schema: dict[str, object] | None = None,
    ):
        return router.complete(
            role="market",
            payload={"snapshot_version": 4, "input_hash": "a" * 64},
            schema=schema or {"type": "object", "required": ["ok"]},
            system_prompt="Use only facts; return JSON.",
            model_route=route,
            environ=env,
            validate_response=validator or (lambda content: content),
        )

    def test_model_route_is_closed_ordered_and_limited(self) -> None:
        self.assertEqual(parse_model_route("deterministic"), ())
        self.assertEqual(
            parse_model_route("groq,cloudflare,gemini"),
            ("groq", "cloudflare", "gemini"),
        )
        self.assertEqual(
            parse_model_route("groq,cloudflare,gemini,deterministic"),
            ("groq", "cloudflare", "gemini"),
        )
        self.assertTrue(has_deterministic_fallback("groq,cloudflare,gemini,deterministic"))
        self.assertFalse(has_deterministic_fallback("groq,cloudflare,gemini"))
        for route in (
            "unknown", "gemini,groq", "groq,groq", "groq,cloudflare,gemini,unknown",
            "groq,deterministic,cloudflare", "groq,cloudflare,gemini,gemini,deterministic",
        ):
            with self.subTest(route=route), self.assertRaises(ProviderRoutingError):
                parse_model_route(route)
        self.assertEqual(MAX_PROVIDER_ATTEMPTS, len(PROVIDER_MODELS))

    def test_shared_routing_budget_caps_eight_http_attempts_across_roles(self) -> None:
        attempts: list[tuple[str, str]] = []
        transport = FakeTransport(*[
            http_error("https://provider.invalid/", 503) for _ in range(8)
        ])

        def reserve(role: str, provider: str, model: str, task_id: str) -> AttemptReservation:
            if len(attempts) >= 8:
                raise ProviderRoutingError("budget_exhausted")
            attempts.append((role, provider))
            return AttemptReservation(len(attempts), "initial" if len(attempts) == 1 else "fallback", str(len(attempts)))

        budget = RoutingBudget(max_http_attempts=8, reserve_attempt=reserve)
        router = ProviderRouter(transport=transport)
        roles = ("market", "service", "health_capacity", "decision")
        for role in roles:
            request = PlanToolOrAnswerRequest(
                role=role, input_version=4, input_hash="a" * 64,
                task_id=f"task-{role}", allowed_tools=(), budget=budget,
            )
            try:
                router.plan_tool_or_answer(
                    request=request,
                    payload={"snapshot_version": 4, "input_hash": "a" * 64},
                    schema={"type": "object"}, system_prompt="Return a bounded answer.",
                    model_route="groq,cloudflare,gemini", environ=test_env(),
                )
            except ProviderRoutingError as error:
                if error.reason == "budget_exhausted":
                    break
                self.assertEqual(error.reason, "provider_unavailable")

        self.assertEqual(len(transport.calls), 8)
        self.assertEqual(len(attempts), 8)
        self.assertEqual({role for role, _ in attempts}, {"market", "service", "health_capacity"})

    def test_routing_deadline_prevents_transport_and_clamps_timeout(self) -> None:
        now = [10.0]
        transport = FakeTransport(openai_response('{"ok":true}'))
        router = ProviderRouter(transport=transport, monotonic=lambda: now[0])
        expired = RoutingBudget(deadline_monotonic=10.0)
        request = PlanToolOrAnswerRequest(
            role="market", input_version=4, input_hash="a" * 64,
            task_id="expired-task", allowed_tools=(), budget=expired,
        )
        with self.assertRaises(ProviderRoutingError) as error:
            router.plan_tool_or_answer(
                request=request,
                payload={"snapshot_version": 4, "input_hash": "a" * 64},
                schema={"type": "object"}, system_prompt="Return JSON.",
                model_route="groq", environ=test_env(),
            )
        self.assertEqual(error.exception.reason, "deadline_exceeded")
        self.assertEqual(transport.calls, [])

        budget = RoutingBudget(deadline_monotonic=11.25)
        request = PlanToolOrAnswerRequest(
            role="market", input_version=4, input_hash="a" * 64,
            task_id="bounded-task", allowed_tools=(), budget=budget,
        )
        result = router.plan_tool_or_answer(
            request=request,
            payload={"snapshot_version": 4, "input_hash": "a" * 64},
            schema={"type": "object"}, system_prompt="Return JSON.",
            model_route="groq", environ=test_env(), validate_response=lambda _: None,
        )
        self.assertEqual(result.task_id, "bounded-task")
        self.assertLessEqual(transport.calls[0][1], 1.25)
        self.assertEqual(result.status, "validated")
        self.assertEqual(result.input_hash, "a" * 64)

    def test_routing_budget_allows_one_continuation_per_role(self) -> None:
        budget = RoutingBudget()
        self.assertTrue(budget.claim_continuation("market"))
        self.assertFalse(budget.claim_continuation("market"))
        self.assertTrue(budget.claim_continuation("service"))

    def test_plan_contract_rejects_role_input_hash_mismatch_before_http(self) -> None:
        transport = FakeTransport()
        router = ProviderRouter(transport=transport)
        request = PlanToolOrAnswerRequest(
            role="market", input_version=4, input_hash="a" * 64,
            task_id="mismatched-task", allowed_tools=(), budget=RoutingBudget(),
        )
        with self.assertRaises(ProviderRoutingError) as error:
            router.plan_tool_or_answer(
                request=request,
                payload={"snapshot_version": 3, "input_hash": "b" * 64},
                schema={}, system_prompt="", model_route="groq", environ=test_env(),
            )
        self.assertEqual(error.exception.reason, "invalid_response")
        self.assertEqual(transport.calls, [])

    def test_oversized_provider_request_is_rejected_before_http(self) -> None:
        transport = FakeTransport()
        router = ProviderRouter(transport=transport)
        request = PlanToolOrAnswerRequest(
            role="market", input_version=4, input_hash="a" * 64,
            task_id="oversized-task", allowed_tools=(), budget=RoutingBudget(),
        )
        with self.assertRaises(ProviderRoutingError) as error:
            router.plan_tool_or_answer(
                request=request,
                payload={
                    "snapshot_version": 4,
                    "input_hash": "a" * 64,
                    "summary": "x" * MAX_REQUEST_BYTES,
                },
                schema={"type": "object"}, system_prompt="Return JSON.",
                model_route="groq", environ=test_env(),
            )
        self.assertEqual(error.exception.reason, "invalid_response")
        self.assertEqual(transport.calls, [])

    def test_provider_transport_enforces_total_wall_deadline_for_slow_stream(self) -> None:
        class SlowResponseHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", "12")
                self.end_headers()
                for _ in range(40):
                    try:
                        self.wfile.write(b"x")
                        self.wfile.flush()
                    except OSError:
                        break
                    time.sleep(0.05)

            def log_message(self, *_: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), SlowResponseHandler)
        server.daemon_threads = True
        listener = threading.Thread(target=server.serve_forever, daemon=True)
        listener.start()
        request = Request(
            f"http://127.0.0.1:{server.server_port}/synthetic-stub",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        started = time.monotonic()
        try:
            with self.assertRaises(TimeoutError):
                _provider_transport(request, timeout=0.15)
            self.assertLess(time.monotonic() - started, 1.0)
        finally:
            server.shutdown()
            server.server_close()
            listener.join(timeout=1)

    def test_plan_contract_rejects_tools_without_role_permission_before_http(self) -> None:
        transport = FakeTransport()
        router = ProviderRouter(transport=transport)
        request = PlanToolOrAnswerRequest(
            role="market", input_version=4, input_hash="a" * 64,
            task_id="unauthorized-tool-task", allowed_tools=("dispatch.commit",),
            budget=RoutingBudget(),
        )
        with self.assertRaises(ProviderRoutingError) as error:
            router.plan_tool_or_answer(
                request=request,
                payload={"snapshot_version": 4, "input_hash": "a" * 64},
                schema={}, system_prompt="", model_route="groq", environ=test_env(),
            )
        self.assertEqual(error.exception.reason, "invalid_response")
        self.assertEqual(transport.calls, [])

    def test_route_disabled_or_without_secrets_never_calls_transport(self) -> None:
        transport = FakeTransport()
        router = ProviderRouter(transport=transport)
        with self.assertRaises(ProviderRoutingError) as disabled:
            router.complete(
                role="market", payload={}, schema={}, system_prompt="",
                model_route=None, environ={},
            )
        self.assertEqual(disabled.exception.reason, "provider_disabled")
        with self.assertRaises(ProviderRoutingError) as missing:
            self.complete(router, "groq,cloudflare,gemini", {
                "GROQ_ADVISOR_ENABLED": "true",
                "CLOUDFLARE_PROJECT_ELIGIBILITY_CONFIRMED": "true",
                "GEMINI_PROJECT_ELIGIBILITY_CONFIRMED": "true",
            })
        self.assertEqual(missing.exception.reason, "secret_missing")
        self.assertEqual(transport.calls, [])

    def test_groq_requires_legacy_opt_in_even_when_listed_in_model_route(self) -> None:
        class TrackingEnvironment(dict):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.read_keys: list[str] = []

            def get(self, key, default=None):
                self.read_keys.append(key)
                return super().get(key, default)

        transport = FakeTransport(openai_response("cloudflare-ok"))
        router = ProviderRouter(transport=transport)
        environment = TrackingEnvironment({
            "GROQ_ADVISOR_ENABLED": "false",
            "GROQ_API_KEY": "groq-test-secret",
            "CLOUDFLARE_PROJECT_ELIGIBILITY_CONFIRMED": "true",
            "CLOUDFLARE_ACCOUNT_ID": "a" * 32,
            "CLOUDFLARE_API_TOKEN": "cloudflare-test-secret",
        })
        result = self.complete(router, "groq,cloudflare", environment)
        self.assertEqual(result.provider, "cloudflare")
        self.assertNotIn("GROQ_API_KEY", environment.read_keys)
        self.assertEqual(len(transport.calls), 1)

        groq_only = TrackingEnvironment({
            "GROQ_ADVISOR_ENABLED": "false",
            "GROQ_API_KEY": "groq-test-secret",
        })
        with self.assertRaises(ProviderRoutingError) as disabled:
            self.complete(ProviderRouter(transport=FakeTransport()), "groq", groq_only)
        self.assertEqual(disabled.exception.reason, "provider_disabled")
        self.assertNotIn("GROQ_API_KEY", groq_only.read_keys)

    def test_429_honors_retry_after_and_falls_through_without_retrying_provider(self) -> None:
        monotonic = [10.0]
        transport = FakeTransport(
            http_error("https://api.groq.com/openai/v1/chat/completions", 429, {"Retry-After": "30"}),
            openai_response("cloudflare-ok"),
            openai_response("cloudflare-ok-again"),
            openai_response("groq-after-cooldown"),
        )
        router = ProviderRouter(transport=transport, monotonic=lambda: monotonic[0])

        first = self.complete(router, "groq,cloudflare,gemini", test_env())
        second = self.complete(router, "groq,cloudflare,gemini", test_env())
        self.assertEqual((first.provider, first.content), ("cloudflare", "cloudflare-ok"))
        self.assertTrue(first.fallback)
        self.assertEqual((second.provider, second.content), ("cloudflare", "cloudflare-ok-again"))
        self.assertTrue(second.fallback)
        self.assertIn("accounts/" + "a" * 32, transport.calls[1][0].full_url)
        self.assertNotIn(
            "retry-after",
            {name.lower() for name, _ in transport.calls[2][0].header_items()},
        )
        self.assertEqual(len(transport.calls), 3)

        monotonic[0] += 30.0
        third = self.complete(router, "groq,cloudflare,gemini", test_env())
        self.assertEqual((third.provider, third.content), ("groq", "groq-after-cooldown"))
        self.assertFalse(third.fallback)
        self.assertEqual(len(transport.calls), 4)
        self.assertTrue(all(timeout <= 3.5 for _, timeout in transport.calls))

    def test_rate_limit_circuit_allows_only_one_half_open_probe(self) -> None:
        monotonic = [10.0]
        probe_entered = threading.Event()
        release_probe = threading.Event()
        calls: list[tuple[Request, float]] = []

        class Transport:
            def __call__(self, request: Request, timeout: float):
                calls.append((request, timeout))
                if request.full_url.startswith("https://api.groq.com/"):
                    if len([item for item in calls if item[0].full_url.startswith("https://api.groq.com/")]) == 1:
                        raise http_error(request.full_url, 429, {"Retry-After": "2"})
                    probe_entered.set()
                    if not release_probe.wait(2):
                        raise TimeoutError("probe was not released")
                    return openai_response("groq-probe").__enter__()
                return openai_response("cloudflare-fallback").__enter__()

        router = ProviderRouter(transport=Transport(), monotonic=lambda: monotonic[0])
        first = self.complete(router, "groq,cloudflare", test_env())
        self.assertEqual(first.provider, "cloudflare")
        monotonic[0] += 2
        probe_results: list[object] = []

        def run_probe() -> None:
            probe_results.append(self.complete(router, "groq,cloudflare", test_env()))

        probe_thread = threading.Thread(target=run_probe)
        probe_thread.start()
        self.assertTrue(probe_entered.wait(2))
        concurrent = self.complete(router, "groq,cloudflare", test_env())
        self.assertEqual(concurrent.provider, "cloudflare")
        release_probe.set()
        probe_thread.join(2)
        self.assertFalse(probe_thread.is_alive())
        self.assertEqual(len(probe_results), 1)
        self.assertEqual(probe_results[0].provider, "groq")
        self.assertEqual(
            sum(request.full_url.startswith("https://api.groq.com/") for request, _ in calls),
            2,
        )

    def test_retry_after_http_date_opens_only_the_limited_provider(self) -> None:
        wall_now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc).timestamp()
        retry_at = datetime.fromtimestamp(wall_now + 45, timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
        monotonic = [5.0]
        transport = FakeTransport(
            http_error("https://api.groq.com/openai/v1/chat/completions", 429, {"Retry-After": retry_at}),
            openai_response("cloudflare-first"),
            openai_response("cloudflare-second"),
            openai_response("groq-after-date"),
        )
        router = ProviderRouter(
            transport=transport,
            monotonic=lambda: monotonic[0],
            wall_clock=lambda: wall_now,
        )
        self.assertEqual(
            self.complete(router, "groq,cloudflare", test_env()).provider,
            "cloudflare",
        )
        self.complete(router, "groq,cloudflare", test_env())
        self.assertEqual(len(transport.calls), 3)
        monotonic[0] += 45.0
        self.assertEqual(
            self.complete(router, "groq,cloudflare", test_env()).content,
            "groq-after-date",
        )

    def test_auth_failure_disables_only_that_provider_for_router_lifetime(self) -> None:
        for status in (401, 403):
            with self.subTest(status=status):
                transport = FakeTransport(
                    http_error("https://api.groq.com/openai/v1/chat/completions", status),
                    openai_response("cloudflare-first"),
                    openai_response("cloudflare-second"),
                )
                router = ProviderRouter(transport=transport)
                first = self.complete(router, "groq,cloudflare", test_env())
                second = self.complete(router, "groq,cloudflare", test_env())
                self.assertEqual(first.provider, "cloudflare")
                self.assertEqual(second.content, "cloudflare-second")
                self.assertEqual(len(transport.calls), 3)

    def test_timeout_and_5xx_fail_over_with_no_same_provider_retry(self) -> None:
        transport = FakeTransport(
            TimeoutError("private test transport detail"),
            http_error("https://api.cloudflare.com/", 503),
            gemini_response("gemini-ok"),
        )
        router = ProviderRouter(transport=transport)
        result = self.complete(router, "groq,cloudflare,gemini", test_env())
        self.assertEqual((result.provider, result.model, result.content), (
            "gemini", "gemini-3.5-flash-lite", "gemini-ok",
        ))
        self.assertTrue(result.fallback)
        self.assertEqual(len(transport.calls), 3)
        self.assertEqual(
            transport.calls[2][0].full_url,
            "https://generativelanguage.googleapis.com/v1beta/interactions",
        )

    def test_payload_4xx_stops_the_route_without_repeating_the_invalid_request(self) -> None:
        transport = FakeTransport(
            http_error("https://api.groq.com/openai/v1/chat/completions", 400),
            openai_response('{"ok":true}'),
        )
        router = ProviderRouter(transport=transport)
        with self.assertRaises(ProviderRoutingError) as error:
            self.complete(router, "groq,cloudflare", test_env())
        self.assertEqual(error.exception.reason, "invalid_response")
        self.assertEqual(len(transport.calls), 1)

    def test_missing_model_404_disables_that_provider_and_fails_over(self) -> None:
        transport = FakeTransport(
            http_error("https://api.groq.com/openai/v1/chat/completions", 404),
            openai_response('{"ok":true}'),
            openai_response('{"ok":true}'),
        )
        router = ProviderRouter(transport=transport)
        first = self.complete(router, "groq,cloudflare", test_env())
        second = self.complete(router, "groq,cloudflare", test_env())
        self.assertEqual((first.provider, first.fallback), ("cloudflare", True))
        self.assertEqual((second.provider, second.fallback), ("cloudflare", True))
        self.assertEqual(len(transport.calls), 3)

    def test_invalid_json_and_schema_fall_through_then_all_invalid_abstains_safely(self) -> None:
        def only_valid(content: str) -> None:
            if json.loads(content) != {"ok": True}:
                raise ValueError("private validation detail")

        fallback = FakeTransport(
            openai_response("{"),
            openai_response('{"unexpected":true}'),
            gemini_response('{"ok":true}'),
        )
        router = ProviderRouter(transport=fallback)
        accepted = self.complete(router, "groq,cloudflare,gemini", test_env(), only_valid)
        self.assertEqual((accepted.provider, accepted.content), ("gemini", '{"ok":true}'))
        self.assertEqual(len(fallback.calls), 3)

        invalid = FakeTransport(
            openai_response("{"), openai_response("[]"), gemini_response('{"ok":false}'),
        )
        failing_router = ProviderRouter(transport=invalid)
        with self.assertRaises(ProviderRoutingError) as error:
            self.complete(failing_router, "groq,cloudflare,gemini", test_env(), only_valid)
        self.assertEqual(error.exception.reason, "invalid_response")
        self.assertNotIn("private validation detail", str(error.exception))
        self.assertEqual(len(invalid.calls), MAX_PROVIDER_ATTEMPTS)

    def test_gemini_is_not_attempted_without_explicit_project_eligibility_confirmation(self) -> None:
        class TrackingEnvironment(dict):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.read_keys: list[str] = []

            def get(self, key, default=None):
                self.read_keys.append(key)
                return super().get(key, default)

        transport = FakeTransport()
        router = ProviderRouter(transport=transport)
        environment = TrackingEnvironment(test_env())
        environment.pop("GEMINI_PROJECT_ELIGIBILITY_CONFIRMED")
        with self.assertRaises(ProviderRoutingError) as error:
            self.complete(router, "gemini", environment)
        self.assertEqual(error.exception.reason, "eligibility_unconfirmed")
        self.assertNotIn("GEMINI_API_KEY", environment.read_keys)
        self.assertEqual(transport.calls, [])

    def test_cloudflare_is_not_attempted_without_explicit_project_eligibility_confirmation(self) -> None:
        class TrackingEnvironment(dict):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.read_keys: list[str] = []

            def get(self, key, default=None):
                self.read_keys.append(key)
                return super().get(key, default)

        environment = TrackingEnvironment(test_env())
        environment.pop("CLOUDFLARE_PROJECT_ELIGIBILITY_CONFIRMED")
        transport = FakeTransport(gemini_response("gemini-ok"))
        router = ProviderRouter(transport=transport)

        result = self.complete(router, "cloudflare,gemini", environment)

        self.assertEqual(result.provider, "gemini")
        self.assertEqual(len(transport.calls), 1)
        self.assertIn("generativelanguage.googleapis.com", transport.calls[0][0].full_url)
        self.assertNotIn("CLOUDFLARE_ACCOUNT_ID", environment.read_keys)
        self.assertNotIn("CLOUDFLARE_API_TOKEN", environment.read_keys)

    def test_gemini_request_uses_current_model_and_does_not_expose_key(self) -> None:
        transport = FakeTransport(gemini_response("json"))
        router = ProviderRouter(transport=transport)
        result = self.complete(router, "gemini", test_env())
        request, timeout = transport.calls[0]
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(result.model, "gemini-3.5-flash-lite")
        self.assertEqual(request.full_url, "https://generativelanguage.googleapis.com/v1beta/interactions")
        self.assertEqual(body["model"], "gemini-3.5-flash-lite")
        self.assertEqual(body["system_instruction"], "Use only facts; return JSON.")
        self.assertEqual(body["input"], '{"input_hash":"' + "a" * 64 + '","snapshot_version":4}')
        self.assertEqual(body["response_format"]["type"], "text")
        self.assertEqual(body["response_format"]["mime_type"], "application/json")
        self.assertEqual(body["response_format"]["schema"]["type"], "object")
        self.assertEqual(body["generation_config"]["max_output_tokens"], 384)
        self.assertFalse(body["stream"])
        self.assertFalse(body["store"])
        self.assertEqual(request.get_header("X-goog-api-key"), "gemini-test-secret")
        self.assertEqual(request.get_header("Api-revision"), "2026-05-20")
        self.assertEqual(timeout, 3.5)
        self.assertNotIn("gemini-test-secret", result.content)

    def test_gemini_removes_unsupported_pattern_but_keeps_application_validation(self) -> None:
        schema = {
            "type": "object",
            "properties": {"input_hash": {"type": "string", "pattern": "^[0-9a-f]{64}$"}},
            "required": ["input_hash"],
        }
        validated: list[str] = []
        transport = FakeTransport(gemini_response('{"input_hash":"' + "a" * 64 + '"}'))
        router = ProviderRouter(transport=transport)
        self.complete(
            router,
            "gemini",
            test_env(),
            validator=validated.append,
            schema=schema,
        )
        request, _ = transport.calls[0]
        request_schema = json.loads(request.data.decode("utf-8"))["response_format"]["schema"]
        self.assertNotIn("pattern", request_schema["properties"]["input_hash"])
        self.assertIn("pattern", schema["properties"]["input_hash"])
        self.assertEqual(validated, ['{"input_hash":"' + "a" * 64 + '"}'])

    def test_gemini_does_not_continue_or_accept_incomplete_interactions(self) -> None:
        for status in ("incomplete", "requires_continuation", "failed", "in_progress"):
            with self.subTest(status=status):
                transport = FakeTransport(FakeResponse(json.dumps({
                    "id": "test-interaction-02",
                    "status": status,
                    "continuation_token": "must-not-be-replayed",
                    "steps": [],
                }).encode()))
                router = ProviderRouter(transport=transport)
                with self.assertRaises(ProviderRoutingError) as error:
                    self.complete(router, "gemini", test_env())
                self.assertEqual(error.exception.reason, "invalid_response")
                self.assertEqual(len(transport.calls), 1)

    def test_cloudflare_uses_only_validated_account_id_and_standard_chat_route(self) -> None:
        transport = FakeTransport(openai_response("cloudflare-ok"))
        router = ProviderRouter(transport=transport)
        result = self.complete(router, "cloudflare", test_env())
        request, _ = transport.calls[0]
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(result.provider, "cloudflare")
        self.assertEqual(body["model"], "@cf/openai/gpt-oss-20b")
        self.assertEqual(body["max_tokens"], 384)
        self.assertNotIn("response_format", body)
        self.assertIn('"required":["ok"]', body["messages"][1]["content"])
        self.assertIn('{"input_hash":"' + "a" * 64, body["messages"][1]["content"])
        self.assertIn("/accounts/" + "a" * 32 + "/ai/v1/chat/completions", request.full_url)


if __name__ == "__main__":
    unittest.main()
