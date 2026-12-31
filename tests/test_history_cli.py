"""Verify ordered refund reads and an independent gateway export through the CLI."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import Mock

from agent_reconcile.cli import main
from agent_reconcile.opentelemetry import INSTRUMENTATION_SCOPE, PAYLOAD_KEY, record_dispatch

DATA = Path(__file__).resolve().parents[1] / "examples" / "refunds"


def _write(path: Path, value: object) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


class HistoryCliTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.source = self.directory / "run.json"
        self.history = self.directory / "history.json"
        self.totals = self.directory / "totals.json"
        self.args = ["verify", "--input", str(self.source), "--refund-history", str(self.history)]

    def example(self, provider: str, *ledgers: str) -> dict[str, Any]:
        root = DATA / provider
        data: dict[str, Any] = json.loads((root / "snapshot.json").read_bytes())
        context = data.pop("provider_context")
        coverage = {k: data["coverage"].pop(k) for k in ("effects_until", "effects_final")}
        reads = [
            {
                "observed_at": f"2026-01-15T12:{minute}:00Z",
                "coverage": coverage,
                "links": context["links"],
                "ledger": json.loads((root / f"{name}.json").read_bytes()),
            }
            for minute, name in enumerate(ledgers, start=11)
        ]
        _write(self.source, data)
        _write(self.history, {"mode": context["mode"], "reads": reads})
        return data

    def write_totals(self, *, count: int = 1, amount: int = 500000) -> None:
        scope = json.loads(self.source.read_bytes())["scope"]
        history = json.loads(self.history.read_bytes())
        fields = ("provider", "account_id", "tenant_id", "start", "end")
        _write(self.totals, {
            **{name: scope[name] for name in fields},
            "mode": history["mode"],
            "as_of": history["reads"][-1]["observed_at"],
            "totals": [{"currency": "RUB", "count": count, "amount_minor": amount}],
        })

    def invoke(self, expected: int, *extra: str) -> str:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([*self.args, *extra])
        self.assertEqual(code, expected, (out.getvalue(), err.getvalue()))
        self.check_redaction(out.getvalue() + err.getvalue())
        return out.getvalue()

    def check_redaction(self, text: str) -> None:
        for secret in (
            "re_First", "re_Retry", "ch_Invoice42", "acct_ExampleShop", "0000-4000-8000",
            "shop-A", "op-17", "try-1", "key-17", "support-agent", "private-value", "987654321",
        ):
            self.assertNotIn(secret, text)

    def test_latest_decision_and_read_history_for_both_providers(self) -> None:
        for provider in ("stripe", "yookassa"):
            with self.subTest(provider=provider):
                self.example(provider, "truncated")
                incomplete = json.loads(self.invoke(2))
                self.assertEqual(incomplete["verdict"], "UNKNOWN")
                self.example(provider, "truncated", "duplicate", "truncated")
                result = json.loads(self.invoke(1))
                self.assertEqual(result["verdict"], "FAIL")
                self.assertTrue(result["redacted"])
                self.assertIn("DUPLICATE_EFFECT", result["reason_codes"])
                first, complete, last = result["history"]
                self.assertEqual(first["verdict"], "UNKNOWN")
                self.assertIn("MISSING_REFUND_PAGE", first["gaps"])
                self.assertEqual(complete["verdict"], "FAIL")
                self.assertEqual(last["verdict"], "FAIL")
                self.assertIn("PREVIOUS_REFUNDS_ABSENT", last["gaps"])
                self.assertIn("DUPLICATE_EFFECT", last["reason_codes"])

    def test_external_policy_and_file_report_match_inline(self) -> None:
        data = self.example("stripe", "safe")
        inline = json.loads(self.invoke(0))
        self.assertEqual(inline["history"][0]["verdict"], "PASS")
        policy, report = self.directory / "policy.json", self.directory / "report.json"
        _write(policy, data.pop("policy"))
        _write(self.source, data)
        summary = self.invoke(0, "--policy", str(policy), "--report", str(report))
        self.assertIn("PASS", summary)
        self.assertEqual(json.loads(report.read_bytes()), inline)

    def test_control_totals_only_apply_to_the_last_read(self) -> None:
        self.example("yookassa", "safe", "safe")
        flags = ("--refund-totals", str(self.totals))
        self.assertIsNone(json.loads(self.invoke(0))["history"][-1]["control_totals"])
        self.write_totals()
        first, last = json.loads(self.invoke(0, *flags))["history"]
        self.assertIsNone(first["control_totals"])
        self.assertEqual(last["control_totals"], "MATCH")

        self.write_totals(count=2, amount=987654321)
        mismatch = json.loads(self.invoke(2, *flags))
        self.assertEqual(mismatch["verdict"], "UNKNOWN")
        self.assertIn("CONTROL_TOTALS_MISMATCH", mismatch["reason_codes"])
        self.assertEqual(mismatch["history"][-1]["control_totals"], "MISMATCH")
        report = self.directory / "report.json"
        self.invoke(2, *flags, "--report", str(report))
        self.assertEqual(json.loads(report.read_bytes()), mismatch)

        self.example("yookassa", "duplicate")
        self.write_totals()
        duplicate = json.loads(self.invoke(1, *flags))
        self.assertEqual(duplicate["history"][-1]["control_totals"], "MISMATCH")
        self.assertIn("DUPLICATE_EFFECT", duplicate["reason_codes"])

    def test_totals_require_history_and_a_separate_protected_json_object(self) -> None:
        data = self.example("yookassa", "safe")
        self.write_totals()
        flags = ("--refund-totals", str(self.totals))
        original = self.totals.read_bytes()
        self.invoke(3, *flags, "--report", str(self.totals))
        self.assertEqual(self.totals.read_bytes(), original)
        self.invoke(3, *flags, *flags)
        for field in ("control_totals", "refund_totals"):
            _write(self.source, {**data, field: json.loads(original)})
            self.invoke(3)
        _write(self.source, data)
        for malformed in (
            b'[]', b'null', b'{"totals":[NaN]}',
            original.replace(b'"count":', b'"count":99,"count":'),
            original.replace(b'"shop-A"', b'"private-value"'),
        ):
            self.totals.write_bytes(malformed)
            self.assertEqual(json.loads(self.invoke(3, *flags))["verdict"], "ERROR")
        self.totals.write_bytes(original)
        self.args = ["verify", "--input", str(DATA / "yookassa" / "snapshot.json")]
        self.invoke(3, "--refund-ledger", str(DATA / "yookassa" / "safe.json"), *flags)
        self.assertEqual(json.loads(self.invoke(3, *flags))["reason_codes"], ["INVALID_ARGUMENTS"])

    def test_otlp_manifest_controls_dispatch_coverage_for_history(self) -> None:
        data = self.example("yookassa", "safe")
        attempts = data.pop("attempts")
        data["expected_attempt_ids"] = [row["attempt_id"] for row in attempts]
        spans = []
        for row in attempts:
            span = Mock()
            record_dispatch(span, row, scope=data["scope"])
            name, attributes = span.add_event.call_args.args
            attr = {"key": PAYLOAD_KEY, "value": {"stringValue": attributes[PAYLOAD_KEY]}}
            spans.append({"events": [{"name": name, "attributes": [attr]}]})
        group = {"scope": {"name": INSTRUMENTATION_SCOPE}, "spans": spans}
        traces = self.directory / "traces.json"
        _write(traces, {"resourceSpans": [{"scopeSpans": [group]}]})
        _write(self.source, data)
        self.write_totals()
        flags = ("--otlp", str(traces), "--refund-totals", str(self.totals))
        report = json.loads(self.invoke(0, *flags))
        self.assertEqual(report["telemetry"]["gaps"], [])
        self.assertEqual(report["history"][0]["verdict"], "PASS")
        self.assertEqual(report["history"][0]["control_totals"], "MATCH")

        del data["expected_attempt_ids"]
        _write(self.source, data)
        partial = json.loads(self.invoke(2, *flags))
        self.assertIn("NO_DISPATCH_MANIFEST", partial["telemetry"]["gaps"])
        self.assertIsNone(partial["coverage"]["attempts_until"])
        self.assertEqual(partial["history"][0]["verdict"], "UNKNOWN")
        for key, value in (("effects_until", None), ("effects_final", False)):
            _write(self.source, {**data, "coverage": {**data["coverage"], key: value}})
            self.invoke(3, "--otlp", str(traces))

    def test_only_one_source_of_effects_and_coverage(self) -> None:
        data = self.example("stripe", "safe")
        for flag in ("--refund-ledger", "--provider-events", "--refund-history"):
            self.invoke(3, flag, str(self.history))
        for extra in (
            {"effects": []}, {"provider_context": {}},
            {"coverage": {**data["coverage"], "effects_final": True}},
            {"coverage": {**data["coverage"], "effects_until": data["scope"]["end"]}},
        ):
            _write(self.source, {**data, **extra})
            self.invoke(3)

    def test_history_is_strict_json_and_cannot_be_overwritten(self) -> None:
        self.example("stripe", "safe")
        original = self.history.read_bytes()
        self.invoke(3, "--report", str(self.history))
        self.assertEqual(self.history.read_bytes(), original)
        for malformed in (
            b'[]', b'{"mode":"test","reads":[]}', b'{"reads":[NaN]}',
            original.replace(b'"ledger":', b'"ledger":"private-value","ledger":'),
        ):
            self.history.write_bytes(malformed)
            self.assertEqual(json.loads(self.invoke(3))["verdict"], "ERROR")
