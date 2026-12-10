"""Loopback-only API harness with a deterministic, in-process provider stub."""

from __future__ import annotations

from io import BytesIO
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit

import uvicorn


ROOT = Path(__file__).resolve().parents[1]
WEB_DIST = ROOT / "apps" / "web" / "dist"
PORT = int(os.environ.get("SWAPGRID_E2E_API_PORT", "4191"))
PROVIDER_LOG = Path(os.environ.get(
    "SWAPGRID_E2E_PROVIDER_LOG",
    ROOT / "docs" / "validation" / "advance-28-e2e" / "provider-calls.jsonl",
))


class BufferedResponse:
    def __init__(self, body: bytes) -> None:
        self.status = 200
        self.headers: dict[str, str] = {}
        self._body = BytesIO(body)

    def __enter__(self) -> "BufferedResponse":
        return self

    def __exit__(self, *_: object) -> None:
        self._body.close()

    def read(self, limit: int) -> bytes:
        return self._body.read(limit)


def _openai_response(content: str) -> bytes:
    return json.dumps({
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": 17, "completion_tokens": 9},
    }, separators=(",", ":")).encode("utf-8")


class ContinuityProviderStub:
    """Fixed response schedule for R01–R03; never opens a network connection."""

    schedule = (
        ("groq", "market", "success"),
        ("groq", "service", "success"),
        ("groq", "health_capacity", "rate_limited"),
        ("cloudflare", "health_capacity", "success"),
        ("groq", "service", "late_timeout"),
        ("cloudflare", "service", "success"),
        ("cloudflare", "market", "unavailable"),
        ("gemini", "market", "unavailable"),
    )

    def __init__(self, log_path: Path) -> None:
        self.log_path = log_path
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_path.write_text("", encoding="utf-8")
        self._lock = threading.Lock()
        self._sequence = 0

    @staticmethod
    def _provider(request) -> str:
        host = urlsplit(request.full_url).hostname
        if host == "api.groq.com":
            return "groq"
        if host == "api.cloudflare.com":
            return "cloudflare"
        if host == "generativelanguage.googleapis.com":
            return "gemini"
        raise AssertionError("Unexpected non-provider destination in local stub.")

    @staticmethod
    def _payload(provider: str, body: dict[str, object]) -> dict[str, object]:
        if provider == "gemini":
            value = json.loads(str(body["input"]))
        else:
            messages = body["messages"]
            text = str(messages[1]["content"])
            if provider == "cloudflare":
                text = text.rsplit("Assessment input:\n", 1)[-1]
            value = json.loads(text)
        if not isinstance(value, dict):
            raise AssertionError("Provider request input must be a JSON object.")
        return value

    @staticmethod
    def _assessment(role: str, payload: dict[str, object]) -> str:
        if role == "market":
            result = {
                "contract_version": "market-assessment.v2",
                "snapshot_version": payload["snapshot_version"],
                "input_hash": payload["input_hash"],
                "status": "ABSTAIN",
                "summary": "Synthetic provider assessment deferred.",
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
            risks = payload["allowed_risk_codes"]
            result = {
                "contract_version": "health-capacity-specialist.v1",
                "snapshot_version": payload["snapshot_version"],
                "input_hash": payload["input_hash"],
                "status": "DEGRADED" if risks else "OK",
                "risk_codes": risks,
                "evidence_ids": payload["allowed_evidence_ids"],
            }
        else:
            raise AssertionError("Unexpected provider-backed role.")
        return json.dumps(result, separators=(",", ":"))

    def _append(self, event: dict[str, object]) -> None:
        with self._lock:
            with self.log_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, sort_keys=True) + "\n")

    def __call__(self, request, *, timeout: float):
        provider = self._provider(request)
        body = json.loads(request.data.decode("utf-8"))
        with self._lock:
            self._sequence += 1
            sequence = self._sequence
        if sequence > len(self.schedule):
            raise AssertionError("The E2E exceeded its bounded provider-call schedule.")
        expected_provider, role, outcome = self.schedule[sequence - 1]
        payload = self._payload(provider, body)
        event = {
            "sequence": sequence,
            "provider": provider,
            "role": role,
            "snapshot_version": payload.get("snapshot_version"),
            "input_hash": payload.get("input_hash"),
            "timeout_seconds": round(float(timeout), 4),
        }
        if provider != expected_provider:
            self._append({**event, "status": "unexpected_provider"})
            raise AssertionError("Provider order differed from the local E2E schedule.")

        if outcome == "rate_limited":
            self._append({**event, "status": "http_429"})
            raise HTTPError(
                request.full_url, 429, "local stub rate limit",
                {"Retry-After": "0"}, BytesIO(b""),
            )
        if outcome == "unavailable":
            self._append({**event, "status": "http_503"})
            raise HTTPError(
                request.full_url, 503, "local stub unavailable", {}, BytesIO(b""),
            )

        response_body = _openai_response(self._assessment(role, payload))
        if outcome == "late_timeout":
            delay = max(0.05, float(timeout))

            def publish_late_response() -> None:
                time.sleep(delay + 0.1)
                self._append({
                    **event,
                    "phase": "after_timeout",
                    "status": "late_response_ready",
                    "late_seconds": round(delay + 0.1, 4),
                    "response_sha256": hashlib.sha256(response_body).hexdigest(),
                    "accepted_by_api": False,
                })

            threading.Thread(target=publish_late_response, daemon=True).start()
            time.sleep(delay)
            self._append({**event, "status": "timeout"})
            raise TimeoutError("Local provider response exceeded the request deadline.")

        self._append({**event, "status": "validated_response"})
        return BufferedResponse(response_body)


def main() -> None:
    if not WEB_DIST.is_dir() or not (WEB_DIST / "index.html").is_file():
        raise SystemExit("Build apps/web before starting the provider continuity E2E server.")

    os.environ.update({
        "APP_PROFILE": "sqlite",
        "APP_RUNTIME_MODE": "loopback",
        "MODEL_ROUTE": "groq,cloudflare,gemini,deterministic",
        "GROQ_ADVISOR_ENABLED": "true",
        "GROQ_API_KEY": "local-e2e-placeholder",
        "CLOUDFLARE_PROJECT_ELIGIBILITY_CONFIRMED": "true",
        "CLOUDFLARE_ACCOUNT_ID": "a" * 32,
        "CLOUDFLARE_API_TOKEN": "local-e2e-placeholder",
        "GEMINI_PROJECT_ELIGIBILITY_CONFIRMED": "true",
        "GEMINI_API_KEY": "local-e2e-placeholder",
        "LIVE_HTTP_TIMEOUT_SECONDS": "0.2",
        "LIVE_ATTEMPTS_PER_DAY": "9",
        "LIVE_ROUNDS_PER_SESSION": "2",
    })

    import sys

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from api import create_app

    stub = ContinuityProviderStub(PROVIDER_LOG)
    with tempfile.TemporaryDirectory(prefix="swapgrid-advance28-") as temporary:
        app = create_app(
            db_path=Path(temporary) / "runs.sqlite3",
            app_profile="sqlite",
            runtime_mode="loopback",
            static_dir=WEB_DIST,
            provider_transport=stub,
        )
        print(
            "Advance 28 E2E API: http://127.0.0.1:"
            + str(PORT)
            + " (loopback, in-process provider stub, no external calls)",
            flush=True,
        )
        uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
