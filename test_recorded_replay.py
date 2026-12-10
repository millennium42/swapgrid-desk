from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from typing import Any

from fastapi.testclient import TestClient

from api import create_app
from scripts.recorded_replay import (
    ReplayCaptureError,
    artifact_envelope,
    artifact_payload,
    capture_from_source,
    capture_run,
    json_digest,
    source_envelope,
    validate_capture,
)


class TestClientTransport:
    def __init__(self, client: TestClient) -> None:
        self.client = client

    def request(self, method: str, path: str,
                body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        response = self.client.request(method, path, json=body)
        try:
            result = response.json()
        except ValueError:
            result = {}
        return response.status_code, result


class EmptyScenarioTransport:
    def request(self, method: str, path: str,
                body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        if method == "GET" and path == "/v1/scenarios":
            return 200, {"items": []}
        raise AssertionError("The recorder must reject an empty scenario list before creating a run")


class RecordedReplayApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temporary = tempfile.TemporaryDirectory()
        cls.client = TestClient(
            create_app(Path(cls.temporary.name) / "runs.sqlite3"),
            client=("127.0.0.1", 50000),
        )
        cls.client.__enter__()
        cls.capture_data = capture_run(TestClientTransport(cls.client), source_commit="a" * 40)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.__exit__(None, None, None)
        cls.temporary.cleanup()

    def capture(self) -> dict[str, Any]:
        return deepcopy(self.capture_data)

    def test_capture_drives_persisted_api_run_and_records_ordered_evidence(self) -> None:
        capture = self.capture()
        validate_capture(capture)
        self.assertEqual(len(capture["snapshots"]), 97)
        self.assertEqual(len(capture["receipts"]), 96)
        self.assertEqual(len(capture["trace"]), 97)
        self.assertEqual(len(capture["report"]["ledger"]), 96)
        self.assertEqual(capture["report"]["status"], "completed")
        self.assertTrue(capture["provenance"]["synthetic_inputs"])
        self.assertFalse(capture["provenance"]["live_provider_calls"])
        self.assertFalse(capture["provenance"]["model_calls"])
        self.assertEqual(capture["receipts"][0]["receipt"]["cursor"], 1)
        self.assertEqual(capture["receipts"][-1]["receipt"]["cursor"], 96)

    def test_generated_artifact_is_deterministic_and_matches_source_capture(self) -> None:
        capture = self.capture()
        source = source_envelope(capture)
        self.assertEqual(capture_from_source(source), capture)
        self.assertEqual(source["capture_sha256"], json_digest(capture))
        first = artifact_envelope(capture)
        second = artifact_envelope(capture)
        self.assertEqual(first, second)
        payload = artifact_payload(first, capture)
        self.assertEqual(payload["label"], "RECORDED REPLAY")
        self.assertEqual(payload["provenance"]["source_capture_sha256"], json_digest(capture))
        self.assertEqual(payload["component_sha256"]["trace"], json_digest(payload["trace"]))

    def test_tampered_payload_and_disordered_snapshots_are_rejected(self) -> None:
        capture = self.capture()
        envelope = artifact_envelope(capture)
        altered = deepcopy(envelope)
        altered["payload_json"] = altered["payload_json"].replace(
            '"label":"RECORDED REPLAY"', '"label":"LIVE"', 1,
        )
        with self.assertRaisesRegex(ReplayCaptureError, "hash does not match"):
            artifact_payload(altered)

        reordered = deepcopy(capture)
        reordered["snapshots"][1], reordered["snapshots"][2] = (
            reordered["snapshots"][2], reordered["snapshots"][1],
        )
        with self.assertRaisesRegex(ReplayCaptureError, "[Ss]napshot sequence"):
            validate_capture(reordered)

    def test_empty_api_scenario_is_rejected_without_creating_a_run(self) -> None:
        with self.assertRaisesRegex(ReplayCaptureError, "exactly the configured"):
            capture_run(EmptyScenarioTransport(), source_commit="a" * 40)


if __name__ == "__main__":
    unittest.main()
