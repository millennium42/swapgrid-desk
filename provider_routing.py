"""Bounded, opt-in routing for read-only model assessments."""

from __future__ import annotations

import asyncio
from io import BytesIO
import json
import math
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Mapping
from urllib.error import HTTPError
from urllib.request import Request

import httpx


PROVIDER_MODELS = {
    "groq": "openai/gpt-oss-20b",
    "cloudflare": "@cf/openai/gpt-oss-20b",
    "gemini": "gemini-3.5-flash-lite",
}
PROVIDER_ORDER = tuple(PROVIDER_MODELS)
MAX_PROVIDER_ATTEMPTS = 3
MAX_RESPONSE_BYTES = 65_536
MAX_REQUEST_BYTES = 32_768
MAX_OUTPUT_TOKENS = 384
REQUEST_TIMEOUT_SECONDS = 3.5
DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS = 60.0
ROLE_ALLOWED_TOOLS = {
    "market": frozenset(),
    "service": frozenset(),
    "health_capacity": frozenset(),
    "decision": frozenset(),
}


class _BufferedProviderResponse:
    def __init__(self, status: int, headers: Mapping[str, str], body: bytes) -> None:
        self.status = status
        self.headers = headers
        self._body = BytesIO(body)

    def read(self, limit: int) -> bytes:
        return self._body.read(limit)

    def __enter__(self) -> "_BufferedProviderResponse":
        return self

    def __exit__(self, *_: object) -> None:
        self._body.close()


def _provider_transport(request: Request, *, timeout: float) -> _BufferedProviderResponse:
    """Bound connection, streaming reads, and the full request to one wall timeout."""
    if timeout <= 0:
        raise TimeoutError("provider request exceeded its hard deadline")

    async def send_bounded_request() -> tuple[int, Mapping[str, str], bytes]:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
        ) as client:
            async with client.stream(
                request.get_method(),
                request.full_url,
                headers=dict(request.header_items()),
                content=request.data,
            ) as response:
                body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=MAX_RESPONSE_BYTES + 1):
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE_BYTES:
                        break
                return response.status_code, response.headers, bytes(body)

    try:
        status, headers, body = asyncio.run(
            asyncio.wait_for(send_bounded_request(), timeout=timeout),
        )
    except (asyncio.TimeoutError, httpx.TimeoutException):
        raise TimeoutError("provider request exceeded its hard deadline") from None
    return _BufferedProviderResponse(status, headers, body)


class ProviderRoutingError(Exception):
    """A safe public failure reason; never retains provider response details."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class ProviderCompletion:
    content: str
    provider: str
    model: str
    fallback: bool
    usage: dict[str, object] = field(default_factory=dict)
    latency_ms: int = 0
    status: str = "validated"
    task_id: str | None = None
    input_version: int | None = None
    input_hash: str | None = None
    allowed_tools: tuple[str, ...] = ()


@dataclass(frozen=True)
class AttemptReservation:
    attempt_index: int
    attempt_kind: str
    attempt_id: str


@dataclass
class RoutingBudget:
    """A per-round budget whose callbacks reserve and record durable HTTP attempts."""

    max_http_attempts: int = 8
    request_timeout_seconds: float = REQUEST_TIMEOUT_SECONDS
    deadline_monotonic: float | None = None
    max_continuations_per_role: int = 1
    reserve_attempt: Callable[[str, str, str, str], AttemptReservation] | None = None
    finish_attempt: Callable[[AttemptReservation, str, str, dict[str, object], int, float | None], None] | None = None
    reserve_continuation: Callable[[str], bool] | None = None
    _continuation_roles: set[str] = field(default_factory=set, repr=False)
    _continuation_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def remaining_seconds(self, now: Callable[[], float]) -> float | None:
        if self.deadline_monotonic is None:
            return None
        return max(0.0, self.deadline_monotonic - now())

    def claim_continuation(self, role: str) -> bool:
        if self.reserve_continuation is not None:
            return self.reserve_continuation(role)
        with self._continuation_lock:
            if role in self._continuation_roles or self.max_continuations_per_role <= 0:
                return False
            self._continuation_roles.add(role)
            return True


@dataclass(frozen=True)
class PlanToolOrAnswerRequest:
    role: str
    input_version: int
    input_hash: str
    task_id: str
    allowed_tools: tuple[str, ...]
    budget: RoutingBudget

    def validate(self, payload: dict[str, object]) -> None:
        if self.role not in ROLE_ALLOWED_TOOLS:
            raise ProviderRoutingError("invalid_response")
        if type(self.input_version) is not int or self.input_version < 0:
            raise ProviderRoutingError("invalid_response")
        if not re.fullmatch(r"[0-9a-f]{64}", self.input_hash):
            raise ProviderRoutingError("invalid_response")
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,96}", self.task_id):
            raise ProviderRoutingError("invalid_response")
        if len(self.allowed_tools) > 16 or len(set(self.allowed_tools)) != len(self.allowed_tools):
            raise ProviderRoutingError("invalid_response")
        if any(not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", tool) for tool in self.allowed_tools):
            raise ProviderRoutingError("invalid_response")
        if not set(self.allowed_tools).issubset(ROLE_ALLOWED_TOOLS[self.role]):
            raise ProviderRoutingError("invalid_response")
        if payload.get("snapshot_version") != self.input_version or payload.get("input_hash") != self.input_hash:
            raise ProviderRoutingError("invalid_response")

    def public_contract(self) -> dict[str, object]:
        remaining = self.budget.remaining_seconds(time.monotonic)
        return {
            "role": self.role,
            "input_version": self.input_version,
            "input_hash": self.input_hash,
            "task_id": self.task_id,
            "allowed_tools": list(self.allowed_tools),
            "budget": {
                "max_http_attempts": self.budget.max_http_attempts,
                "request_timeout_seconds": self.budget.request_timeout_seconds,
                "max_continuations_per_role": self.budget.max_continuations_per_role,
                "deadline_seconds": remaining,
            },
        }


@dataclass
class _Circuit:
    disabled: bool = False
    cooldown_until: float = 0.0
    probe_in_flight: bool = False


ResponseValidator = Callable[[str], object]
Transport = Callable[..., object]


def parse_model_route(value: str | None) -> tuple[str, ...]:
    """Parse an ordered provider list with an optional deterministic tail."""
    if value is None or not value.strip():
        return ()
    tokens = tuple(token.strip().lower() for token in value.split(","))
    if tokens[-1] == "deterministic":
        tokens = tokens[:-1]
        if not tokens:
            return ()
    if not tokens or any(not token for token in tokens):
        raise ProviderRoutingError("provider_disabled")
    if len(tokens) > MAX_PROVIDER_ATTEMPTS or len(set(tokens)) != len(tokens):
        raise ProviderRoutingError("provider_disabled")
    positions = []
    for token in tokens:
        if token not in PROVIDER_MODELS:
            raise ProviderRoutingError("provider_disabled")
        positions.append(PROVIDER_ORDER.index(token))
    if positions != sorted(positions):
        raise ProviderRoutingError("provider_disabled")
    return tokens


def has_deterministic_fallback(value: str | None) -> bool:
    """Return whether a valid route explicitly ends with the local policy."""
    if value is None or not value.strip():
        return False
    parse_model_route(value)
    return value.split(",")[-1].strip().lower() == "deterministic"


def _gemini_compatible_schema(value: object) -> object:
    """Drop JSON Schema constraints outside Gemini's documented subset.

    The application still enforces the full response contract after parsing.
    """
    if isinstance(value, dict):
        return {
            key: _gemini_compatible_schema(nested)
            for key, nested in value.items()
            if key != "pattern"
        }
    if isinstance(value, list):
        return [_gemini_compatible_schema(item) for item in value]
    return value


class ProviderRouter:
    """Try each explicitly allowed provider at most once, then abstain."""

    def __init__(
        self,
        *,
        transport: Transport | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        timeout_seconds: float = REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        self._transport = transport or _provider_transport
        self._monotonic = monotonic
        self._wall_clock = wall_clock
        self._timeout_seconds = timeout_seconds
        self._circuits = {name: _Circuit() for name in PROVIDER_ORDER}
        self._lock = threading.Lock()

    def complete(
        self,
        *,
        role: str,
        payload: dict[str, object],
        schema: dict[str, object],
        system_prompt: str,
        model_route: str | None,
        environ: Mapping[str, str],
        validate_response: ResponseValidator | None = None,
        budget: RoutingBudget | None = None,
        task_id: str | None = None,
        input_version: int | None = None,
        input_hash: str | None = None,
        allowed_tools: tuple[str, ...] = (),
    ) -> ProviderCompletion:
        groq_enabled = environ.get("GROQ_ADVISOR_ENABLED", "").strip().lower() == "true"
        if model_route is None:
            # Compatibility for the original single-provider explicit opt-in.
            configured_route = ("groq",) if groq_enabled else ()
        else:
            configured_route = parse_model_route(model_route)
        route = configured_route
        if not groq_enabled:
            route = tuple(provider for provider in route if provider != "groq")
        if not route:
            raise ProviderRoutingError("provider_disabled")

        failures: list[str] = []
        network_attempts = 0
        local_attempts = 0
        eligibility_unconfirmed = False
        for provider in route[:MAX_PROVIDER_ATTEMPTS]:
            try:
                request = self._build_request(provider, role, payload, schema, system_prompt, environ)
                if request.data is not None and len(request.data) > MAX_REQUEST_BYTES:
                    raise ProviderRoutingError("invalid_response")
            except ProviderRoutingError as error:
                failures.append(error.reason)
                eligibility_unconfirmed |= error.reason == "eligibility_unconfirmed"
                if error.reason == "invalid_response":
                    break
                continue

            if not self._begin_attempt(provider):
                failures.append("provider_unavailable")
                continue

            reservation: AttemptReservation | None = None
            attempt_status = "transport_error"
            attempt_usage: dict[str, object] = {}
            retry_after_seconds: float | None = None
            attempt_started = self._monotonic()
            latency_ms = 0
            try:
                remaining = budget.remaining_seconds(self._monotonic) if budget is not None else None
                if remaining is not None and remaining <= 0:
                    failures.append("deadline_exceeded")
                    break
                if budget is not None and budget.reserve_attempt is not None:
                    try:
                        reservation = budget.reserve_attempt(
                            role, provider, PROVIDER_MODELS[provider], task_id or "",
                        )
                    except ProviderRoutingError as error:
                        failures.append(error.reason)
                        if error.reason in {
                            "provider_disabled", "provider_unavailable", "provider_daily_quota_exhausted",
                        }:
                            continue
                        break
                else:
                    if local_attempts >= (budget.max_http_attempts if budget is not None else 8):
                        failures.append("budget_exhausted")
                        break
                    local_attempts += 1
                    reservation = AttemptReservation(local_attempts, "initial" if local_attempts == 1 else "fallback", str(local_attempts))
                network_attempts += 1
                remaining = budget.remaining_seconds(self._monotonic) if budget is not None else None
                if remaining is not None and remaining <= 0:
                    attempt_status = "deadline_exceeded"
                    failures.append("deadline_exceeded")
                    break
                timeout = min(self._timeout_seconds, budget.request_timeout_seconds) if budget is not None else self._timeout_seconds
                if remaining is not None:
                    timeout = min(timeout, remaining)
                try:
                    status, headers, response_body = self._perform(request, timeout=timeout)
                except HTTPError as error:
                    attempt_status = self._http_outcome(error.code)
                    retry_after_seconds = self._retry_after(error.headers) if error.code == 429 else None
                    failures.append(self._handle_http_error(provider, error.code, error.headers))
                    if 400 <= error.code < 500 and error.code not in (401, 403, 404, 429):
                        break
                    continue
                except Exception as error:
                    attempt_status = "timeout" if isinstance(error, TimeoutError) else "transport_error"
                    failures.append("provider_unavailable")
                    continue

                if status == 429:
                    self._open_circuit(provider, self._retry_after(headers))
                    attempt_status = "rate_limited"
                    failures.append("provider_unavailable")
                    continue
                if status in (401, 403):
                    self._disable(provider)
                    attempt_status = "auth_error"
                    failures.append("provider_unavailable")
                    continue
                if status == 404:
                    self._disable(provider)
                    attempt_status = "model_unavailable"
                    failures.append("provider_unavailable")
                    continue
                if status < 200 or status >= 300:
                    attempt_status = "invalid_response" if 400 <= status < 500 else "server_error"
                    failures.append("invalid_response" if 400 <= status < 500 else "provider_unavailable")
                    if 400 <= status < 500:
                        break
                    continue
                if len(response_body) > MAX_RESPONSE_BYTES:
                    attempt_status = "invalid_response"
                    failures.append("invalid_response")
                    continue

                try:
                    content = self._extract_content(provider, response_body)
                    if validate_response is not None:
                        validate_response(content)
                except Exception:
                    attempt_status = "invalid_response"
                    failures.append("invalid_response")
                    continue
                attempt_usage = self._extract_usage(
                    provider, response_body, content,
                    request.data or b"", system_prompt,
                )
                attempt_status = "validated"
                self._record_success(provider)
                return ProviderCompletion(
                    content, provider, PROVIDER_MODELS[provider], provider != configured_route[0],
                    usage=attempt_usage,
                    latency_ms=max(0, round((self._monotonic() - attempt_started) * 1000)),
                    status=attempt_status,
                    task_id=task_id,
                    input_version=input_version,
                    input_hash=input_hash,
                    allowed_tools=allowed_tools,
                )
            finally:
                latency_ms = max(0, round((self._monotonic() - attempt_started) * 1000))
                if reservation is not None and budget is not None and budget.finish_attempt is not None:
                    budget.finish_attempt(
                        reservation, provider, attempt_status, attempt_usage, latency_ms,
                        retry_after_seconds,
                    )
                self._finish_attempt(provider)

        if not network_attempts and failures and all(reason == "secret_missing" for reason in failures):
            raise ProviderRoutingError("secret_missing")
        if not network_attempts and eligibility_unconfirmed and all(
            reason in {"secret_missing", "eligibility_unconfirmed"} for reason in failures
        ):
            raise ProviderRoutingError("eligibility_unconfirmed")
        for reason in ("deadline_exceeded", "budget_exhausted", "live_quota_exhausted",
                       "daily_quota_exhausted", "provider_daily_quota_exhausted",
                       "live_concurrency_limited", "provider_disabled"):
            if reason in failures:
                raise ProviderRoutingError(reason)
        if failures and all(reason == "invalid_response" for reason in failures):
            raise ProviderRoutingError("invalid_response")
        raise ProviderRoutingError("provider_unavailable")

    def plan_tool_or_answer(
        self,
        *,
        request: PlanToolOrAnswerRequest,
        payload: dict[str, object],
        schema: dict[str, object],
        system_prompt: str,
        model_route: str | None,
        environ: Mapping[str, str],
        validate_response: ResponseValidator | None = None,
    ) -> ProviderCompletion:
        """Plan one bounded, read-only answer or tool intent for the supplied role."""
        request.validate(payload)
        routed_payload = {
            **payload,
            "routing_contract": request.public_contract(),
        }
        return self.complete(
            role=request.role,
            payload=routed_payload,
            schema=schema,
            system_prompt=system_prompt,
            model_route=model_route,
            environ=environ,
            validate_response=validate_response,
            budget=request.budget,
            task_id=request.task_id,
            input_version=request.input_version,
            input_hash=request.input_hash,
            allowed_tools=request.allowed_tools,
        )

    def _begin_attempt(self, provider: str) -> bool:
        with self._lock:
            circuit = self._circuits[provider]
            now = self._monotonic()
            if circuit.disabled or circuit.cooldown_until > now:
                return False
            if circuit.cooldown_until > 0.0:
                if circuit.probe_in_flight:
                    return False
                circuit.probe_in_flight = True
            return True

    def _finish_attempt(self, provider: str) -> None:
        with self._lock:
            circuit = self._circuits[provider]
            if circuit.probe_in_flight:
                if circuit.cooldown_until <= self._monotonic():
                    circuit.cooldown_until = self._monotonic() + DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS
                circuit.probe_in_flight = False

    def _open_circuit(self, provider: str, cooldown_seconds: float) -> None:
        with self._lock:
            circuit = self._circuits[provider]
            circuit.cooldown_until = max(
                circuit.cooldown_until,
                self._monotonic() + max(0.0, cooldown_seconds),
            )
            circuit.probe_in_flight = False

    def _disable(self, provider: str) -> None:
        with self._lock:
            circuit = self._circuits[provider]
            circuit.disabled = True
            circuit.probe_in_flight = False

    def _record_success(self, provider: str) -> None:
        with self._lock:
            circuit = self._circuits[provider]
            circuit.cooldown_until = 0.0
            circuit.probe_in_flight = False

    def _retry_after(self, headers: object) -> float:
        raw = headers.get("Retry-After") if hasattr(headers, "get") else None
        if raw is not None:
            try:
                delay = float(raw)
                if math.isfinite(delay):
                    return max(0.0, delay)
            except (TypeError, ValueError):
                pass
            try:
                retry_at = parsedate_to_datetime(str(raw))
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                return max(0.0, retry_at.timestamp() - self._wall_clock())
            except (TypeError, ValueError, OverflowError):
                pass
        return DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS

    def _handle_http_error(self, provider: str, status: int, headers: object) -> str:
        if status == 429:
            self._open_circuit(provider, self._retry_after(headers))
            return "provider_unavailable"
        if status in (401, 403):
            self._disable(provider)
            return "provider_unavailable"
        if status == 404:
            self._disable(provider)
            return "provider_unavailable"
        if 400 <= status < 500:
            return "invalid_response"
        return "provider_unavailable"

    def _perform(self, request: Request, *, timeout: float | None = None) -> tuple[int, object, bytes]:
        with self._transport(request, timeout=timeout or self._timeout_seconds) as response:
            status = getattr(response, "status", getattr(response, "code", 200))
            headers = getattr(response, "headers", {})
            body = response.read(MAX_RESPONSE_BYTES + 1)
        if not isinstance(body, bytes):
            raise ValueError("provider returned non-byte response")
        return int(status), headers, body

    @staticmethod
    def _http_outcome(status: int) -> str:
        if status == 429:
            return "rate_limited"
        if status in (401, 403):
            return "auth_error"
        if status == 404:
            return "model_unavailable"
        if 400 <= status < 500:
            return "invalid_response"
        return "server_error"

    @staticmethod
    def _extract_usage(
        provider: str,
        response_body: bytes,
        content: str,
        request_body: bytes,
        system_prompt: str,
    ) -> dict[str, object]:
        response = json.loads(response_body.decode("utf-8"))
        raw_usage: object = response.get("usage") if isinstance(response, dict) else None
        if provider == "gemini" and isinstance(response, dict):
            raw_usage = response.get("usage_metadata") or response.get("usageMetadata")
        input_tokens = output_tokens = None
        if isinstance(raw_usage, dict):
            input_tokens = raw_usage.get("prompt_tokens", raw_usage.get("input_tokens", raw_usage.get("promptTokenCount")))
            output_tokens = raw_usage.get("completion_tokens", raw_usage.get("output_tokens", raw_usage.get("candidatesTokenCount")))
        def bounded(value: object) -> int | None:
            if type(value) is int and 0 <= value <= 10_000_000:
                return value
            return None
        input_tokens = bounded(input_tokens)
        output_tokens = bounded(output_tokens)
        if input_tokens is not None and output_tokens is not None:
            basis = "provider_observed"
        else:
            input_tokens = input_tokens if input_tokens is not None else max(1, (len(request_body) + len(system_prompt.encode("utf-8")) + 3) // 4)
            output_tokens = output_tokens if output_tokens is not None else max(1, (len(content.encode("utf-8")) + 3) // 4)
            basis = "mixed_estimate" if raw_usage else "estimated"
        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "basis": basis,
        }

    def _build_request(
        self,
        provider: str,
        role: str,
        payload: dict[str, object],
        schema: dict[str, object],
        system_prompt: str,
        environ: Mapping[str, str],
    ) -> Request:
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", role):
            raise ProviderRoutingError("provider_disabled")
        payload_text = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        common_headers = {"Content-Type": "application/json"}
        if provider in ("groq", "cloudflare"):
            if provider == "groq":
                token = environ.get("GROQ_API_KEY", "").strip()
                if not token:
                    raise ProviderRoutingError("secret_missing")
                url = "https://api.groq.com/openai/v1/chat/completions"
                headers = {**common_headers, "Authorization": f"Bearer {token}"}
            else:
                if environ.get("CLOUDFLARE_PROJECT_ELIGIBILITY_CONFIRMED", "").strip().lower() != "true":
                    raise ProviderRoutingError("eligibility_unconfirmed")
                account_id = environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
                token = environ.get("CLOUDFLARE_API_TOKEN", "").strip()
                if not re.fullmatch(r"[0-9a-fA-F]{32}", account_id) or not token:
                    raise ProviderRoutingError("secret_missing")
                url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1/chat/completions"
                headers = {**common_headers, "Authorization": f"Bearer {token}"}
            body = {
                "model": PROVIDER_MODELS[provider],
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": payload_text},
                ],
                ("max_completion_tokens" if provider == "groq" else "max_tokens"):
                    MAX_OUTPUT_TOKENS,
                "stream": False,
            }
            if provider == "groq":
                body["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": f"{role}_assessment", "strict": True, "schema": schema},
                }
            else:
                # Cloudflare documents model-specific JSON Mode availability but
                # does not list GPT-OSS 20B in the supported-model set. Keep its
                # documented Chat Completions contract and validate the reply here.
                body["messages"][1]["content"] = (
                    "Return one JSON object that matches this output schema:\n"
                    + json.dumps(schema, sort_keys=True, separators=(",", ":"), allow_nan=False)
                    + "\nAssessment input:\n"
                    + payload_text
                )
        elif provider == "gemini":
            if environ.get("GEMINI_PROJECT_ELIGIBILITY_CONFIRMED", "").strip().lower() != "true":
                raise ProviderRoutingError("eligibility_unconfirmed")
            token = environ.get("GEMINI_API_KEY", "").strip()
            if not token:
                raise ProviderRoutingError("secret_missing")
            url = "https://generativelanguage.googleapis.com/v1beta/interactions"
            headers = {
                **common_headers,
                "x-goog-api-key": token,
                "Api-Revision": "2026-05-20",
            }
            body = {
                "model": PROVIDER_MODELS[provider],
                "input": payload_text,
                "system_instruction": system_prompt,
                "response_format": {
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": _gemini_compatible_schema(schema),
                },
                "generation_config": {"max_output_tokens": MAX_OUTPUT_TOKENS},
                "stream": False,
                "store": False,
            }
        else:
            raise ProviderRoutingError("provider_disabled")
        encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        return Request(url, data=encoded, headers=headers, method="POST")

    @staticmethod
    def _extract_content(provider: str, response_body: bytes) -> str:
        response = json.loads(response_body.decode("utf-8"))
        if provider in ("groq", "cloudflare"):
            content = response["choices"][0]["message"]["content"]
        else:
            if response.get("status") != "completed":
                raise ValueError("Gemini interaction was not completed")
            steps = response.get("steps")
            if not isinstance(steps, list):
                raise ValueError("Gemini interaction steps were missing")
            text_parts = [
                part["text"]
                for step in steps
                if isinstance(step, dict) and step.get("type") == "model_output"
                for part in step.get("content", [])
                if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
            ]
            content = "".join(text_parts)
        if not isinstance(content, str) or not content:
            raise ValueError("provider response is empty")
        return content
