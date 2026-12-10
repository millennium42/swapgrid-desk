from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta
from hashlib import sha256
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = ROOT / "apps" / "web" / "public" / "replay" / "recorded-source.v1.json"
DEFAULT_ARTIFACT = ROOT / "apps" / "web" / "public" / "replay" / "recorded.v1.json"
CAPTURE_SCHEMA = "swapgrid.recorded-simulation-capture.v1"
ARTIFACT_ID = "swapgrid.recorded-replay.v1"
ARTIFACT_VERSION = "1.0.0"
ARTIFACT_ENVELOPE_VERSION = 1
SCENARIO_ID = "appendix-a"
SCENARIO_VERSION = "2.0"
REPLAY_INTERVALS = 96
INTERVAL_MINUTES = 15
EXPECTED_COMMIT = re.compile(r"^[0-9a-f]{40}$")
SENSITIVE_KEYS = {
    "authorization",
    "cookie",
    "database_url",
    "password",
    "prompt",
    "secret",
    "session_id",
    "session_token",
    "token",
}


class ReplayCaptureError(ValueError):
    pass


class JsonTransport(Protocol):
    def request(self, method: str, path: str,
                body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]: ...


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def json_digest(value: Any) -> str:
    return sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise ReplayCaptureError(message)


def _check_no_sensitive_keys(value: Any, path: str = "capture") -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            _expect(key.casefold() not in SENSITIVE_KEYS,
                    f"Sensitive field is not allowed in a public replay: {path}.{key}")
            _check_no_sensitive_keys(child, f"{path}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _check_no_sensitive_keys(child, f"{path}[{index}]")


def _snapshot_projection(snapshot: dict[str, Any]) -> dict[str, Any]:
    fields = (
        "run_id", "scenario_id", "scenario_version", "created_at", "strategy",
        "status", "snapshot_version", "cursor", "replay_intervals", "virtual_time",
        "tariff_profile_version", "step_hours", "packs", "reservations", "metrics",
    )
    missing = [field for field in fields if field not in snapshot]
    _expect(not missing, f"API snapshot is missing fields: {', '.join(missing)}")
    cursor = snapshot.get("cursor")
    ledger = snapshot.get("ledger")
    _expect(isinstance(ledger, list), "API snapshot is missing its persisted ledger")
    _expect(len(ledger) == (cursor or 0), "API snapshot ledger length does not match its cursor")
    return {
        **{field: snapshot[field] for field in fields},
        "last_ledger_entry": ledger[-1] if ledger else None,
    }


def _request_ok(transport: JsonTransport, method: str, path: str,
                body: dict[str, Any] | None = None,
                accepted: tuple[int, ...] = (200,)) -> dict[str, Any]:
    status, payload = transport.request(method, path, body)
    _expect(status in accepted, f"{method} {path} returned HTTP {status}")
    _expect(isinstance(payload, dict), f"{method} {path} did not return a JSON object")
    return payload


def _read_trace(transport: JsonTransport, run_id: str) -> list[dict[str, Any]]:
    trace: list[dict[str, Any]] = []
    after = 0
    while True:
        page = _request_ok(transport, "GET", f"/v1/runs/{run_id}/trace?after={after}")
        items = page.get("items")
        _expect(isinstance(items, list), "Trace endpoint returned an invalid items field")
        if not items:
            return trace
        next_after = page.get("next_after")
        _expect(isinstance(next_after, int) and next_after > after,
                "Trace pagination did not advance")
        trace.extend(items)
        after = next_after


def capture_run(transport: JsonTransport, *, source_commit: str) -> dict[str, Any]:
    _expect(bool(EXPECTED_COMMIT.fullmatch(source_commit)),
            "The source commit must be a full 40-character Git SHA")
    scenario_response = _request_ok(transport, "GET", "/v1/scenarios")
    scenarios = scenario_response.get("items")
    _expect(isinstance(scenarios, list) and len(scenarios) == 1,
            "The local API must expose exactly the configured synthetic scenario")
    scenario = scenarios[0]
    _expect(scenario.get("id") == SCENARIO_ID
            and scenario.get("version") == SCENARIO_VERSION
            and scenario.get("replay_intervals") == REPLAY_INTERVALS
            and scenario.get("interval_minutes") == INTERVAL_MINUTES,
            "The local API scenario does not match the versioned recorded replay")

    run_creation = _request_ok(
        transport,
        "POST",
        "/v1/runs",
        {"scenario_id": SCENARIO_ID, "version": SCENARIO_VERSION},
        accepted=(201,),
    )
    run_id = run_creation.get("run_id")
    _expect(isinstance(run_id, str) and run_id, "Run creation did not return a run ID")
    snapshots = [_snapshot_projection(_request_ok(transport, "GET", f"/v1/runs/{run_id}"))]
    receipts: list[dict[str, Any]] = []

    for cursor in range(REPLAY_INTERVALS):
        accepted = _request_ok(
            transport,
            "POST",
            f"/v1/runs/{run_id}/step",
            {
                "expected_version": cursor,
                "idempotency_key": f"advance26-recorded-step-{cursor:03d}",
            },
            accepted=(200, 202),
        )
        command = accepted
        command_id = command.get("command_id")
        if command.get("status") != "applied":
            _expect(isinstance(command_id, str) and command_id,
                    f"Step {cursor} did not return a command ID")
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                command = _request_ok(
                    transport,
                    "GET",
                    f"/v1/runs/{run_id}/commands/{command_id}",
                )
                if command.get("status") in {"applied", "rejected"}:
                    break
                time.sleep(0.05)
        _expect(command.get("status") == "applied",
                f"Step {cursor} did not produce a committed API receipt")
        receipt = command.get("receipt")
        _expect(isinstance(receipt, dict), f"Step {cursor} has no persisted receipt")
        receipts.append({
            "command_id": command.get("command_id"),
            "operation": command.get("operation"),
            "expected_version": command.get("expected_version"),
            "status": command.get("status"),
            "receipt_status_code": command.get("receipt_status_code"),
            "receipt": receipt,
        })
        snapshots.append(
            _snapshot_projection(_request_ok(transport, "GET", f"/v1/runs/{run_id}"))
        )

    trace = _read_trace(transport, run_id)
    report = _request_ok(transport, "GET", f"/v1/runs/{run_id}/report")
    capture = {
        "capture_schema": CAPTURE_SCHEMA,
        "provenance": {
            "source_run_id": run_id,
            "source_commit": source_commit,
            "captured_at": snapshots[0]["created_at"],
            "capture_method": "local FastAPI HTTP API with SQLite persistence",
            "source_api_origin_class": "loopback",
            "source_capture_file": "recorded-source.v1.json",
            "synthetic_inputs": True,
            "real_tariff_inputs": False,
            "device_control": False,
            "live_provider_calls": False,
            "model_calls": False,
            "backend_required_for_playback": False,
        },
        "scenario": scenario,
        "run_creation": run_creation,
        "snapshots": snapshots,
        "receipts": receipts,
        "trace": trace,
        "report": report,
    }
    validate_capture(capture)
    return capture


def validate_capture(capture: dict[str, Any]) -> None:
    _expect(capture.get("capture_schema") == CAPTURE_SCHEMA,
            "Unsupported recorded replay capture schema")
    _check_no_sensitive_keys(capture)
    provenance = capture.get("provenance")
    _expect(isinstance(provenance, dict), "Capture provenance is missing")
    for field in ("synthetic_inputs", "real_tariff_inputs", "device_control",
                  "live_provider_calls", "model_calls", "backend_required_for_playback"):
        expected = field == "synthetic_inputs"
        _expect(provenance.get(field) is expected,
                f"Capture provenance has an unsafe or invalid {field} value")
    _expect(bool(EXPECTED_COMMIT.fullmatch(str(provenance.get("source_commit", "")))),
            "Capture provenance is missing its source commit")
    _expect(provenance.get("source_api_origin_class") == "loopback",
            "The source API must be a local loopback service")

    scenario = capture.get("scenario")
    _expect(isinstance(scenario, dict)
            and scenario.get("id") == SCENARIO_ID
            and scenario.get("version") == SCENARIO_VERSION
            and scenario.get("replay_intervals") == REPLAY_INTERVALS
            and scenario.get("interval_minutes") == INTERVAL_MINUTES,
            "Capture scenario does not match the required synthetic scenario")
    run_creation = capture.get("run_creation")
    _expect(isinstance(run_creation, dict)
            and run_creation.get("scenario_id") == SCENARIO_ID
            and run_creation.get("scenario_version") == SCENARIO_VERSION
            and run_creation.get("cursor") == 0
            and run_creation.get("snapshot_version") == 0,
            "Capture is missing the actual API run-creation response")
    run_id = run_creation.get("run_id")
    _expect(isinstance(run_id, str) and provenance.get("source_run_id") == run_id,
            "Capture run ID does not match its provenance")

    snapshots = capture.get("snapshots")
    _expect(isinstance(snapshots, list) and len(snapshots) == REPLAY_INTERVALS + 1,
            "Capture must contain the initial snapshot and all 96 committed snapshots")
    base_time: datetime | None = None
    for cursor, snapshot in enumerate(snapshots):
        _expect(isinstance(snapshot, dict), f"Snapshot {cursor} is invalid")
        _expect(snapshot.get("run_id") == run_id
                and snapshot.get("scenario_id") == SCENARIO_ID
                and snapshot.get("scenario_version") == SCENARIO_VERSION
                and snapshot.get("cursor") == cursor
                and snapshot.get("snapshot_version") == cursor
                and snapshot.get("replay_intervals") == REPLAY_INTERVALS,
                f"Snapshot sequence is invalid at cursor {cursor}")
        expected_status = "open" if cursor == 0 else (
            "completed" if cursor == REPLAY_INTERVALS else "running"
        )
        _expect(snapshot.get("status") == expected_status,
                f"Snapshot status is invalid at cursor {cursor}")
        packs = snapshot.get("packs")
        _expect(isinstance(packs, list) and len(packs) > 0,
                f"Snapshot {cursor} has no pack state")
        _expect(isinstance(snapshot.get("metrics"), dict),
                f"Snapshot {cursor} has no metrics")
        raw_time = snapshot.get("virtual_time")
        _expect(isinstance(raw_time, str), f"Snapshot {cursor} has no virtual time")
        instant = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
        if base_time is None:
            base_time = instant
        _expect(instant == base_time + timedelta(minutes=cursor * INTERVAL_MINUTES),
                f"Virtual time is out of order at cursor {cursor}")

    receipts = capture.get("receipts")
    _expect(isinstance(receipts, list) and len(receipts) == REPLAY_INTERVALS,
            "Capture must contain one persisted command receipt per interval")
    for index, item in enumerate(receipts):
        expected_cursor = index + 1
        _expect(isinstance(item, dict)
                and item.get("status") == "applied"
                and item.get("operation") == "step"
                and item.get("expected_version") == index
                and item.get("receipt_status_code") == 200,
                f"Persisted command receipt {expected_cursor} is missing or out of order")
        receipt = item.get("receipt")
        _expect(isinstance(receipt, dict)
                and receipt.get("run_id") == run_id
                and receipt.get("status") in {"running", "completed"}
                and receipt.get("cursor") == expected_cursor
                and receipt.get("snapshot_version") == expected_cursor,
                f"Receipt sequence is invalid at cursor {expected_cursor}")
        _expect(receipt.get("ledger_entry") == snapshots[expected_cursor].get("last_ledger_entry"),
                f"Receipt ledger entry is inconsistent at cursor {expected_cursor}")

    trace = capture.get("trace")
    _expect(isinstance(trace, list) and len(trace) == REPLAY_INTERVALS + 1,
            "Capture must contain the run-created trace and 96 committed-step events")
    _expect([item.get("seq") for item in trace] == list(range(1, len(trace) + 1)),
            "Trace sequence must be contiguous and ordered")
    _expect(trace[0].get("type") == "run.created"
            and all(item.get("type") == "step.committed" for item in trace[1:]),
            "Trace must contain one run creation followed by committed steps")
    for index, event in enumerate(trace[1:]):
        _expect(event.get("snapshot_version") == index + 1,
                f"Trace is inconsistent at step {index + 1}")

    report = capture.get("report")
    final = snapshots[-1]
    _expect(isinstance(report, dict)
            and report.get("run_id") == run_id
            and report.get("scenario_id") == SCENARIO_ID
            and report.get("scenario_version") == SCENARIO_VERSION
            and report.get("status") == "completed"
            and report.get("cursor") == REPLAY_INTERVALS
            and report.get("snapshot_version") == REPLAY_INTERVALS
            and report.get("trace_id") == run_id
            and report.get("units") == {"energy": "kWh", "power": "kW", "margin": "BRL"},
            "Final API report does not match the captured run")
    ledger = report.get("ledger")
    _expect(isinstance(ledger, list) and len(ledger) == REPLAY_INTERVALS,
            "Final API report must contain all 96 ledger rows")
    _expect(report.get("trace") == trace,
            "Trace endpoint and report trace do not match")
    _expect(ledger == [item["receipt"]["ledger_entry"] for item in receipts],
            "Ledger rows do not match the persisted command receipts")
    _expect(report.get("packs") == final.get("packs")
            and report.get("metrics") == final.get("metrics"),
            "Final report does not match the last persisted snapshot")
    for key in ("import_kwh", "export_kwh", "margin_brl"):
        _expect(report["metrics"].get(key) == final["metrics"].get(key),
                f"Final {key} metric does not match the persisted snapshot")


def _report_summary(report: dict[str, Any]) -> dict[str, Any]:
    return {
        "run_id": report["run_id"],
        "status": report["status"],
        "cursor": report["cursor"],
        "snapshot_version": report["snapshot_version"],
        "strategy": report["strategy"],
        "metrics": report["metrics"],
        "units": report["units"],
        "trace_id": report["trace_id"],
        "trace_events": len(report["trace"]),
        "ledger_entries": len(report["ledger"]),
    }


def build_payload(capture: dict[str, Any]) -> dict[str, Any]:
    validate_capture(capture)
    report = capture["report"]
    components = {
        "snapshots": capture["snapshots"],
        "trace": capture["trace"],
        "ledger": report["ledger"],
        "receipts": capture["receipts"],
    }
    payload = {
        "artifact_id": ARTIFACT_ID,
        "artifact_version": ARTIFACT_VERSION,
        "kind": "recorded_simulation",
        "label": "RECORDED REPLAY",
        "description": "Recorded deterministic simulation with synthetic inputs.",
        "labels": {
            "primary": "RECORDED REPLAY",
            "simulation": "Recorded simulation with synthetic inputs",
            "provider_calls": False,
            "model_calls": False,
            "real_tariff_inputs": False,
            "device_control": False,
            "backend_required_for_playback": False,
        },
        "provenance": {
            **capture["provenance"],
            "source_capture_sha256": json_digest(capture),
            "source_endpoints": [
                "GET /v1/scenarios",
                "POST /v1/runs",
                "GET /v1/runs/{run_id}",
                "POST /v1/runs/{run_id}/step",
                "GET /v1/runs/{run_id}/commands/{command_id}",
                "GET /v1/runs/{run_id}/trace",
                "GET /v1/runs/{run_id}/report",
            ],
        },
        "scenario": capture["scenario"],
        "run": {
            "run_id": report["run_id"],
            "scenario_id": report["scenario_id"],
            "scenario_version": report["scenario_version"],
            "created_at": capture["provenance"]["captured_at"],
            "status": report["status"],
            "strategy": report["strategy"],
            "cursor": report["cursor"],
            "snapshot_version": report["snapshot_version"],
            "trace_id": report["trace_id"],
        },
        "interval_minutes": INTERVAL_MINUTES,
        "snapshots": capture["snapshots"],
        "receipts": capture["receipts"],
        "ledger": report["ledger"],
        "trace": capture["trace"],
        "report": _report_summary(report),
        "component_sha256": {
            name: json_digest(value) for name, value in components.items()
        },
    }
    validate_payload(payload)
    return payload


def validate_payload(payload: dict[str, Any]) -> None:
    _expect(payload.get("artifact_id") == ARTIFACT_ID
            and payload.get("artifact_version") == ARTIFACT_VERSION
            and payload.get("kind") == "recorded_simulation"
            and payload.get("label") == "RECORDED REPLAY",
            "Unsupported recorded replay artifact")
    _check_no_sensitive_keys(payload, "artifact")
    labels = payload.get("labels")
    _expect(isinstance(labels, dict)
            and labels.get("primary") == "RECORDED REPLAY"
            and labels.get("simulation") == "Recorded simulation with synthetic inputs"
            and labels.get("provider_calls") is False
            and labels.get("model_calls") is False
            and labels.get("real_tariff_inputs") is False
            and labels.get("device_control") is False
            and labels.get("backend_required_for_playback") is False,
            "Artifact labels do not state the recorded simulation scope")
    provenance = payload.get("provenance")
    _expect(isinstance(provenance, dict)
            and provenance.get("synthetic_inputs") is True
            and provenance.get("real_tariff_inputs") is False
            and provenance.get("device_control") is False
            and provenance.get("live_provider_calls") is False
            and provenance.get("model_calls") is False
            and provenance.get("backend_required_for_playback") is False
            and provenance.get("source_api_origin_class") == "loopback"
            and bool(EXPECTED_COMMIT.fullmatch(str(provenance.get("source_commit", "")))),
            "Artifact provenance is missing or indicates a live or physical input")
    run = payload.get("run")
    _expect(isinstance(run, dict)
            and run.get("status") == "completed"
            and run.get("scenario_id") == SCENARIO_ID
            and run.get("scenario_version") == SCENARIO_VERSION
            and run.get("cursor") == REPLAY_INTERVALS
            and run.get("snapshot_version") == REPLAY_INTERVALS,
            "Artifact run metadata does not describe a completed synthetic simulation")
    _expect(payload.get("interval_minutes") == INTERVAL_MINUTES,
            "Artifact interval length is invalid")
    snapshots = payload.get("snapshots")
    ledger = payload.get("ledger")
    receipts = payload.get("receipts")
    trace = payload.get("trace")
    _expect(isinstance(snapshots, list) and len(snapshots) == REPLAY_INTERVALS + 1,
            "Artifact snapshots are empty or incomplete")
    _expect(isinstance(ledger, list) and len(ledger) == REPLAY_INTERVALS,
            "Artifact ledger is empty or incomplete")
    _expect(isinstance(receipts, list) and len(receipts) == REPLAY_INTERVALS,
            "Artifact receipts are empty or incomplete")
    _expect(isinstance(trace, list) and len(trace) == REPLAY_INTERVALS + 1,
            "Artifact trace is empty or incomplete")
    _expect([item.get("cursor") for item in snapshots] == list(range(REPLAY_INTERVALS + 1)),
            "Artifact snapshots are out of order")
    _expect([item.get("seq") for item in trace] == list(range(1, REPLAY_INTERVALS + 2)),
            "Artifact trace sequence is out of order")
    _expect([item.get("receipt", {}).get("cursor") for item in receipts]
            == list(range(1, REPLAY_INTERVALS + 1)),
            "Artifact receipts are out of order")
    _expect(ledger == [item["receipt"]["ledger_entry"] for item in receipts],
            "Artifact ledger does not match its persisted receipts")
    _expect(payload.get("report", {}).get("trace_events") == len(trace)
            and payload.get("report", {}).get("ledger_entries") == len(ledger),
            "Artifact report summary does not match trace and ledger lengths")
    expected_components = {
        "snapshots": snapshots,
        "trace": trace,
        "ledger": ledger,
        "receipts": receipts,
    }
    hashes = payload.get("component_sha256")
    _expect(isinstance(hashes, dict), "Artifact component hashes are missing")
    for name, value in expected_components.items():
        _expect(hashes.get(name) == json_digest(value),
                f"Artifact {name} hash does not match its contents")


def source_envelope(capture: dict[str, Any]) -> dict[str, Any]:
    validate_capture(capture)
    return {
        "capture_id": CAPTURE_SCHEMA,
        "envelope_version": ARTIFACT_ENVELOPE_VERSION,
        "capture_sha256": json_digest(capture),
        "capture": capture,
    }


def capture_from_source(value: dict[str, Any]) -> dict[str, Any]:
    _expect(value.get("capture_id") == CAPTURE_SCHEMA
            and value.get("envelope_version") == ARTIFACT_ENVELOPE_VERSION,
            "Unsupported source capture envelope")
    capture = value.get("capture")
    _expect(isinstance(capture, dict), "Source capture body is missing")
    _expect(value.get("capture_sha256") == json_digest(capture),
            "Source capture hash does not match its contents")
    validate_capture(capture)
    return capture


def artifact_envelope(capture: dict[str, Any]) -> dict[str, Any]:
    payload_json = canonical_json(build_payload(capture))
    return {
        "artifact_id": ARTIFACT_ID,
        "envelope_version": ARTIFACT_ENVELOPE_VERSION,
        "payload_sha256": sha256(payload_json.encode("utf-8")).hexdigest(),
        "payload_json": payload_json,
    }


def artifact_payload(value: dict[str, Any], capture: dict[str, Any] | None = None) -> dict[str, Any]:
    _expect(value.get("artifact_id") == ARTIFACT_ID
            and value.get("envelope_version") == ARTIFACT_ENVELOPE_VERSION,
            "Unsupported recorded replay envelope")
    payload_json = value.get("payload_json")
    _expect(isinstance(payload_json, str), "Recorded replay payload is missing")
    _expect(value.get("payload_sha256") == sha256(payload_json.encode("utf-8")).hexdigest(),
            "Recorded replay payload hash does not match its contents")
    try:
        payload = json.loads(payload_json)
    except json.JSONDecodeError as error:
        raise ReplayCaptureError("Recorded replay payload is not valid JSON") from error
    _expect(isinstance(payload, dict) and canonical_json(payload) == payload_json,
            "Recorded replay payload is not in canonical form")
    validate_payload(payload)
    if capture is not None:
        validate_capture(capture)
        _expect(payload.get("provenance", {}).get("source_capture_sha256") == json_digest(capture),
                "Artifact source capture hash does not match its source file")
        _expect(value == artifact_envelope(capture),
                "Artifact cannot be reproduced from its source capture")
    return payload


def serialize_json(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2,
                      allow_nan=False) + "\n"


def write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(serialize_json(value), encoding="utf-8", newline="\n")
    temporary.replace(path)


class LoopbackJsonTransport:
    def __init__(self, base_url: str, *, timeout: float = 10) -> None:
        parsed = urlsplit(base_url)
        if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
                or parsed.username or parsed.password):
            raise ReplayCaptureError("Replay capture accepts only an HTTP loopback API")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.opener = build_opener(HTTPCookieProcessor(CookieJar()))

    def request(self, method: str, path: str,
                body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = Request(
            self.base_url + path,
            data=data,
            headers={"Accept": "application/json", **({"Content-Type": "application/json"} if data else {})},
            method=method,
        )
        try:
            with closing(self.opener.open(request, timeout=self.timeout)) as response:
                status = response.status
                raw = response.read()
        except HTTPError as error:
            status = error.code
            raw = error.read()
        except (URLError, TimeoutError) as error:
            raise ReplayCaptureError(f"Local API request failed: {method} {path}") from error
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ReplayCaptureError(f"Local API returned invalid JSON: {method} {path}") from error
        if not isinstance(payload, dict):
            raise ReplayCaptureError(f"Local API returned a non-object JSON response: {method} {path}")
        return status, payload


def _port() -> int:
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _source_commit() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, check=True,
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise ReplayCaptureError("Could not identify the source Git commit") from error


def _isolated_environment(temp_root: Path, port: int) -> dict[str, str]:
    allow = {
        "comspec", "home", "lang", "path", "pathext", "pythonhome", "pythonpath",
        "pythonutf8", "systemdrive", "systemroot", "temp", "tmp", "virtual_env", "windir",
    }
    environment = {
        key: value for key, value in os.environ.items() if key.casefold() in allow
    }
    environment.update({
        "APP_PROFILE": "sqlite",
        "APP_RUNTIME_MODE": "loopback",
        "API_HOST": "127.0.0.1",
        "PORT": str(port),
        "HOME": str(temp_root),
        "USERPROFILE": str(temp_root),
        "TEMP": str(temp_root),
        "TMP": str(temp_root),
        "MODEL_ROUTE": "deterministic",
        "GROQ_ADVISOR_ENABLED": "false",
        "CLOUDFLARE_ADVISOR_ENABLED": "false",
        "GEMINI_ADVISOR_ENABLED": "false",
    })
    return environment


def _wait_for_api(base_url: str, process: subprocess.Popen[Any], timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise ReplayCaptureError("Local API process exited before it became ready")
        try:
            with closing(urlopen(base_url + "/healthz", timeout=1)) as response:
                if response.status == 200:
                    return
        except (OSError, URLError):
            time.sleep(0.1)
    raise ReplayCaptureError("Local API did not become ready within 30 seconds")


def capture_local_api() -> dict[str, Any]:
    port = _port()
    base_url = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="swapgrid-recorded-replay-") as temporary:
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "api.py")],
            cwd=ROOT,
            env=_isolated_environment(Path(temporary), port),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            _wait_for_api(base_url, process)
            return capture_run(LoopbackJsonTransport(base_url), source_commit=_source_commit())
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ReplayCaptureError(f"Could not read valid JSON from {path}") from error
    if not isinstance(value, dict):
        raise ReplayCaptureError(f"Expected a JSON object in {path}")
    return value


def _capture(arguments: argparse.Namespace) -> None:
    capture = capture_local_api()
    write_json(arguments.source, source_envelope(capture))
    artifact = artifact_envelope(capture)
    artifact_payload(artifact, capture)
    write_json(arguments.output, artifact)
    print(f"Captured persisted local API run {capture['provenance']['source_run_id']}")
    print(f"Source: {arguments.source}")
    print(f"Artifact: {arguments.output}")
    print(f"Intervals: {REPLAY_INTERVALS}; provider/model calls: 0; device control: 0")
    print(f"Payload SHA-256: {artifact['payload_sha256']}")


def _generate(arguments: argparse.Namespace) -> None:
    capture = capture_from_source(_load_json(arguments.source))
    artifact = artifact_envelope(capture)
    artifact_payload(artifact, capture)
    write_json(arguments.output, artifact)
    print(f"Generated {arguments.output} from {arguments.source}")
    print(f"Payload SHA-256: {artifact['payload_sha256']}")


def _verify(arguments: argparse.Namespace) -> None:
    capture = capture_from_source(_load_json(arguments.source))
    artifact = _load_json(arguments.artifact)
    payload = artifact_payload(artifact, capture)
    print("PASS source capture hash and API sequence")
    print("PASS artifact payload and component hashes")
    print("PASS artifact reproduces from the checked-in source capture")
    print(f"Run: {payload['run']['run_id']} · {payload['run']['cursor']} intervals")
    print(f"Payload SHA-256: {artifact['payload_sha256']}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Record, generate, and verify a static synthetic SwapGrid replay."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser(
        "capture", help="Drive a temporary loopback API and record a persisted simulation run."
    )
    capture.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    capture.add_argument("--output", type=Path, default=DEFAULT_ARTIFACT)
    capture.set_defaults(action=_capture)
    generate = commands.add_parser(
        "generate", help="Deterministically generate the public artifact from a captured API run."
    )
    generate.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    generate.add_argument("--output", type=Path, default=DEFAULT_ARTIFACT)
    generate.set_defaults(action=_generate)
    verify = commands.add_parser(
        "verify", help="Verify source data, interval order, receipts, trace, and hashes."
    )
    verify.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    verify.add_argument("--artifact", type=Path, default=DEFAULT_ARTIFACT)
    verify.set_defaults(action=_verify)
    arguments = parser.parse_args()
    try:
        arguments.action(arguments)
    except ReplayCaptureError as error:
        raise SystemExit(f"Recorded replay error: {error}") from error


if __name__ == "__main__":
    main()
