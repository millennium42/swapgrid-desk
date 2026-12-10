"""Bounded, opt-in routing for read-only model assessments."""

from __future__ import annotations

import json
import math
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Mapping
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


PROVIDER_MODELS = {
    "groq": "openai/gpt-oss-20b",
    "cloudflare": "@cf/openai/gpt-oss-20b",
    "gemini": "gemini-3.5-flash-lite",
}
PROVIDER_ORDER = tuple(PROVIDER_MODELS)
MAX_PROVIDER_ATTEMPTS = 3
MAX_RESPONSE_BYTES = 65_536
MAX_OUTPUT_TOKENS = 384
REQUEST_TIMEOUT_SECONDS = 3.5
DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS = 60.0


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


_PROVIDER_OPENER = build_opener(_RejectRedirects())


def _provider_transport(request: Request, *, timeout: float):
    return _PROVIDER_OPENER.open(request, timeout=timeout)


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
        eligibility_unconfirmed = False
        for provider in route[:MAX_PROVIDER_ATTEMPTS]:
            try:
                request = self._build_request(provider, role, payload, schema, system_prompt, environ)
            except ProviderRoutingError as error:
                failures.append(error.reason)
                eligibility_unconfirmed |= error.reason == "eligibility_unconfirmed"
                continue

            if not self._begin_attempt(provider):
                failures.append("provider_unavailable")
                continue

            network_attempts += 1
            try:
                try:
                    status, headers, response_body = self._perform(request)
                except HTTPError as error:
                    failures.append(self._handle_http_error(provider, error.code, error.headers))
                    continue
                except Exception:
                    failures.append("provider_unavailable")
                    continue

                if status == 429:
                    self._open_circuit(provider, self._retry_after(headers))
                    failures.append("provider_unavailable")
                    continue
                if status in (401, 403):
                    self._disable(provider)
                    failures.append("provider_unavailable")
                    continue
                if status < 200 or status >= 300:
                    failures.append("invalid_response" if 400 <= status < 500 else "provider_unavailable")
                    continue
                if len(response_body) > MAX_RESPONSE_BYTES:
                    failures.append("invalid_response")
                    continue

                try:
                    content = self._extract_content(provider, response_body)
                    if validate_response is not None:
                        validate_response(content)
                except Exception:
                    failures.append("invalid_response")
                    continue
                self._record_success(provider)
                return ProviderCompletion(
                    content, provider, PROVIDER_MODELS[provider], provider != configured_route[0],
                )
            finally:
                self._finish_attempt(provider)

        if not network_attempts and failures and all(reason == "secret_missing" for reason in failures):
            raise ProviderRoutingError("secret_missing")
        if not network_attempts and eligibility_unconfirmed and all(
            reason in {"secret_missing", "eligibility_unconfirmed"} for reason in failures
        ):
            raise ProviderRoutingError("eligibility_unconfirmed")
        if failures and all(reason == "invalid_response" for reason in failures):
            raise ProviderRoutingError("invalid_response")
        raise ProviderRoutingError("provider_unavailable")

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
        if 400 <= status < 500:
            return "invalid_response"
        return "provider_unavailable"

    def _perform(self, request: Request) -> tuple[int, object, bytes]:
        with self._transport(request, timeout=self._timeout_seconds) as response:
            status = getattr(response, "status", getattr(response, "code", 200))
            headers = getattr(response, "headers", {})
            body = response.read(MAX_RESPONSE_BYTES + 1)
        if not isinstance(body, bytes):
            raise ValueError("provider returned non-byte response")
        return int(status), headers, body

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
