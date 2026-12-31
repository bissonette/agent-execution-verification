"""End-to-end import checks, including independent telemetry and provider gaps."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_reconcile.cli import main

DATA = Path(__file__).resolve().parents[1] / "examples" / "providers"


class ProviderCliTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.source = self.directory / "run.json"
        self.events = self.directory / "events.json"
        self.args = ["verify", "--input", str(self.source), "--provider-events", str(self.events)]
        self.source.write_bytes((DATA / "ses" / "snapshot.json").read_bytes())
        self.events.write_bytes((DATA / "ses" / "events.json").read_bytes())

    def invoke(self, expected, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(args))
        self.assertEqual(code, expected, (out.getvalue(), err.getvalue()))
        for private in (
            "ses-message-", "customer@", "support@", "123456789012", "ticket-17",
            "Check refund status", "confirmed receipt", "mutation-300", "delivery-",
        ):
            self.assertNotIn(private, out.getvalue() + err.getvalue())
        return out.getvalue()

    def test_examples_are_redacted(self):
        for kind, file, status in (
            ("issue-create", "events", 0), ("issue-update", "events", 0),
            ("ses", "events", 1), ("ses", "missing", 2),
        ):
            with self.subTest(kind=kind, file=file):
                directory = DATA / kind
                result = json.loads(self.invoke(
                    status, "verify", "--input", str(directory / "snapshot.json"),
                    "--provider-events", str(directory / (file + ".json")),
                ))
                self.assertTrue(result["redacted"])
                self.assertEqual(result["provider"]["missing_count"], int(file == "missing"))
                self.assertEqual(result["exit_code"], status)

    def test_otlp_and_provider_gaps_accumulate(self):
        source = json.loads(self.source.read_bytes())
        first, second = source.pop("attempts")
        source["expected_attempt_ids"] = [first["attempt_id"], second["attempt_id"]]
        self.source.write_text(json.dumps(source), encoding="utf-8")
        scope = source["scope"]
        attrs = {
            "partition": {k: scope[k] for k in ("tenant_id", "provider", "account_id")},
            "attempt": first,
        }
        event = {
            "name": "agent_reconcile.email.send.dispatch.v1",
            "attributes": [{
                "key": "agent_reconcile.payload", "value": {"stringValue": json.dumps(attrs)}
            }],
        }
        group = {"scope": {"name": "agent_reconcile.gateway"}, "spans": [{"events": [event]}]}
        traces = self.directory / "traces.json"
        traces.write_text(
            json.dumps({"resourceSpans": [{"scopeSpans": [group]}]}), encoding="utf-8"
        )
        args = [*self.args, "--otlp", str(traces)]
        duplicate = json.loads(self.invoke(1, *args))
        self.assertIn("DUPLICATE_EFFECT", duplicate["reason_codes"])
        self.events.write_bytes((DATA / "ses" / "missing.json").read_bytes())
        partial = json.loads(self.invoke(2, *args))
        self.assertEqual(partial["provider"]["missing_count"], 1)
        self.assertEqual(partial["telemetry"]["missing_count"], 1)
        self.assertIsNone(partial["coverage"]["attempts_until"])
        self.assertIsNone(partial["coverage"]["effects_until"])

    def test_invalid_inputs_exit_three(self):
        self.invoke(3, *self.args, "--provider-events", str(self.events))
        self.invoke(3, *self.args[:3])
        for bad in (
            '[]', '{"events": [] , "events": []}', '{"events": 1}',
            '{"events": [null]}', '{"events": [], "other": 1}', '{"events":[NaN]}',
        ):
            with self.subTest(bad=bad):
                self.events.write_text(bad, encoding="utf-8")
                self.invoke(3, *self.args)

    def test_effects_cannot_be_substituted_and_event_file_cannot_be_overwritten(self):
        before = self.events.read_bytes()
        self.invoke(3, *self.args, "--report", str(self.events))
        self.assertEqual(self.events.read_bytes(), before)
        source = json.loads(self.source.read_bytes())
        source["effects"] = []
        self.source.write_text(json.dumps(source), encoding="utf-8")
        self.invoke(3, *self.args)
