"""Check new dispatch types on the wire, including independent policy selection."""

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from agent_reconcile import InputError, verify_execution
from agent_reconcile.cli import main
from agent_reconcile.opentelemetry import (
    INSTRUMENTATION_SCOPE,
    PAYLOAD_KEY,
    read_otlp_dispatches,
    record_dispatch,
)
from examples.action_replay import SCENARIOS, snapshot


class _WireEvents:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def add_event(self, name: str, attributes: dict[str, str]) -> None:
        self.events.append({
            "name": name,
            "attributes": [
                {"key": key, "value": {"stringValue": value}} for key, value in attributes.items()
            ],
        })

    def document(self) -> dict[str, Any]:
        group = {"scope": {"name": INSTRUMENTATION_SCOPE}, "spans": [{"events": self.events}]}
        return {"resourceSpans": [{"scopeSpans": [group]}]}


def _encode(data: dict[str, Any]) -> _WireEvents:
    wire = _WireEvents()
    for attempt in data["attempts"]:
        record_dispatch(wire, attempt, scope=data["scope"], policy=data["policy"])
    return wire


class ActionTelemetryTests(unittest.TestCase):
    def test_otlp_profiles_preserve_all_counterexamples(self) -> None:
        for action, mode in SCENARIOS.items():
            with self.subTest(action=action):
                data = snapshot(action, mode)
                wire = _encode(data)
                self.assertEqual(wire.events[0]["name"], f"agent_reconcile.{action}.dispatch.v1")
                batch = read_otlp_dispatches(
                    wire.document(), scope=data["scope"], coverage=data["coverage"],
                    expected_attempt_ids=["try-1", "try-2"], policy=data["policy"],
                )
                actual = verify_execution(**{**data, "attempts": batch.attempts,
                                             "coverage": batch.coverage})
                self.assertFalse(actual.passed)
                self.assertEqual(actual, verify_execution(**data))

    def test_cross_profile_event_and_payload_cannot_be_substituted(self) -> None:
        data = snapshot("email.send")
        wire = _encode(data)
        options = {
            "scope": data["scope"],
            "coverage": data["coverage"],
            "expected_attempt_ids": ["try-1", "try-2"],
        }
        with self.assertRaises(InputError):
            read_otlp_dispatches(wire.document(), **options)
        with self.assertRaises(InputError):
            read_otlp_dispatches(wire.document(), policy="unexpected-path", **options)
        event = wire.events[0]
        event["name"] = "agent_reconcile.file.delete.dispatch.v1"
        with self.assertRaises(InputError):
            read_otlp_dispatches(wire.document(), policy=data["policy"], **options)
        event["name"] = "agent_reconcile.email.send.dispatch.v1"
        attribute = event["attributes"][0]
        self.assertEqual(attribute["key"], PAYLOAD_KEY)
        body = json.loads(attribute["value"]["stringValue"])
        body["attempt"]["params"] = snapshot("file.delete")["attempts"][0]["params"]
        attribute["value"]["stringValue"] = json.dumps(body)
        with self.assertRaises(InputError):
            read_otlp_dispatches(wire.document(), policy=data["policy"], **options)

    def test_cli_uses_same_external_policy_for_import_and_verification(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory) / "snapshot.json"
            trace = Path(directory) / "traces.json"
            policy = Path(directory) / "policy.json"
            data = snapshot("access.change", "tampered")
            wire = _encode(data)
            data["expected_attempt_ids"] = [row["attempt_id"] for row in data.pop("attempts")]
            policy.write_text(json.dumps(data.pop("policy")), encoding="utf-8")
            source.write_text(json.dumps(data), encoding="utf-8")
            trace.write_text(json.dumps(wire.document()), encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                code = main([
                    "verify", "--input", str(source), "--otlp", str(trace), "--policy", str(policy),
                ])
            self.assertEqual(code, 1)
            report = json.loads(out.getvalue())
            self.assertEqual(report["telemetry"]["gaps"], [])
            self.assertIn("PARAMETER_MISMATCH", report["reason_codes"])
            self.assertNotIn("admin", out.getvalue())
