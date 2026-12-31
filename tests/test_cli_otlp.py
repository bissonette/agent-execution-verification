"""CLI integration for separate, read-only snapshot and OTLP JSON inputs."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from agent_reconcile.cli import main

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "otel"


class OtlpCliTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.source = self.directory / "snapshot.json"
        self.traces = self.directory / "traces.json"
        self.policy = self.directory / "security.json"
        self.report = self.directory / "report.json"
        self.source.write_bytes((EXAMPLE / self.source.name).read_bytes())
        self.traces.write_bytes((EXAMPLE / self.traces.name).read_bytes())
        self.snapshot = json.loads(self.source.read_bytes())
        self.export = json.loads(self.traces.read_bytes())
        self.base = ["verify", "--input", str(self.source)]
        self.args = [*self.base, "--otlp", str(self.traces)]

    def invoke(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def result(self, code: int, *args: str) -> dict[str, Any]:
        actual, out, err = self.invoke(*args)
        self.assertEqual((actual, err), (code, ""))
        result: dict[str, Any] = json.loads(out)
        self.assertEqual(result["exit_code"], code)
        self.assertEqual(result["verdict"], ("PASS", "FAIL", "UNKNOWN", "ERROR")[code])
        return result

    def save_snapshot(self) -> None:
        self.source.write_text(json.dumps(self.snapshot), encoding="utf-8")

    def external_policy(self) -> list[str]:
        self.policy.write_text(json.dumps(self.snapshot.pop("policy")), encoding="utf-8")
        self.save_snapshot()
        return [*self.args, "--policy", str(self.policy)]

    def test_published_example_and_external_policy_agree(self) -> None:
        inline = self.result(0, *self.args)
        self.assertEqual(
            inline["telemetry"], {"gaps": [], "missing_count": 0, "unexpected_count": 0}
        )
        external = self.external_policy()
        self.assertEqual(self.result(0, *external), inline)
        code, summary, err = self.invoke(*external, "--report", str(self.report))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("PASS", summary)
        self.assertEqual(json.loads(self.report.read_bytes()), inline)

    def test_no_manifest_cannot_certify_full_dispatch_coverage(self) -> None:
        del self.snapshot["expected_attempt_ids"]
        self.save_snapshot()
        result = self.result(2, *self.args)
        self.assertIn("NO_DISPATCH_MANIFEST", result["telemetry"]["gaps"])
        self.assertIsNone(result["coverage"]["attempts_until"])

    def test_lost_span_does_not_hide_two_confirmed_refunds(self) -> None:
        spans = [
            group["spans"]
            for resource in self.export["resourceSpans"]
            for group in resource["scopeSpans"]
        ]
        self.assertEqual(sum(map(len, spans)), 2)
        next(group for group in reversed(spans) if group).pop()
        self.traces.write_text(json.dumps(self.export), encoding="utf-8")
        partial = self.result(2, *self.args)
        self.assertEqual(partial["telemetry"]["missing_count"], 1)
        self.assertEqual(partial["telemetry"]["unexpected_count"], 0)
        self.assertIn("MISSING_DISPATCHES", partial["telemetry"]["gaps"])

        cases = json.loads((ROOT / "refund-cases.json").read_bytes())["cases"]
        duplicate = next(c["input"] for c in cases if c["id"] == "retry_two_effects")
        self.snapshot["effects"] = duplicate["effects"]
        self.save_snapshot()
        failed = self.result(1, *self.args)
        self.assertIn("DUPLICATE_EFFECT", failed["reason_codes"])
        self.assertEqual(failed["telemetry"], partial["telemetry"])

    def test_missing_and_unexpected_ids_are_counts_only(self) -> None:
        unseen = "private-manifest-187"
        self.snapshot["expected_attempt_ids"][1] = unseen
        self.save_snapshot()
        code, out, err = self.invoke(*self.args)
        self.assertEqual(code, 2)
        data = json.loads(out)
        self.assertTrue(data["redacted"])
        self.assertEqual(data["telemetry"]["missing_count"], 1)
        self.assertEqual(data["telemetry"]["unexpected_count"], 1)
        self.assertIsInstance(data["telemetry"]["gaps"], list)
        self.assertIn("UNEXPECTED_DISPATCHES", data["telemetry"]["gaps"])
        code, summary, errors = self.invoke(*self.args, "--report", str(self.report))
        self.assertEqual(code, 2)
        combined = out + err + summary + errors + self.report.read_text(encoding="utf-8")
        for value in (unseen, "try-1", "try-2", "op-17", "pay-7", "key-17", "ref-41"):
            self.assertNotIn(value, combined)
        for span in self.export["resourceSpans"][0]["scopeSpans"][0]["spans"]:
            self.assertNotIn(span["traceId"], combined)
            self.assertNotIn(span["spanId"], combined)

    def test_only_one_dispatch_source_and_no_snapshot_selected_files(self) -> None:
        self.result(3, *self.base)
        self.policy.write_text(json.dumps(self.snapshot["policy"]), encoding="utf-8")
        for key, value in (
            ("attempts", []),
            ("otlp", str(self.traces)),
            ("expected_attempt_ids", str(self.traces)),
            ("policy", str(self.policy)),
        ):
            with self.subTest(key=key):
                self.source.write_text(
                    json.dumps({**self.snapshot, key: value}), encoding="utf-8"
                )
                self.result(3, *self.args)
                self.result(3, *self.base)

    def test_repeat_flags_are_rejected_before_writing(self) -> None:
        args = [*self.external_policy(), "--report", str(self.report)]
        for flag, path in (
            ("--input", self.source),
            ("--policy", self.policy),
            ("--otlp", self.traces),
            ("--report", self.report),
        ):
            with self.subTest(flag=flag):
                self.assertEqual(self.invoke(*args, flag, str(path))[0], 3)
                self.assertFalse(self.report.exists())

    def test_duplicate_otlp_keys_cannot_override_trace_data(self) -> None:
        valid = json.dumps(self.export)
        for key in ("resourceSpans", "spans"):
            with self.subTest(key=key):
                needle = f'"{key}":'
                duplicate = valid.replace(needle, f'{needle} [], {needle}', 1)
                self.assertNotEqual(duplicate, valid)
                self.traces.write_text(duplicate, encoding="utf-8")
                self.result(3, *self.args)

    def test_protect_all_input_paths_even_on_parse_failure(self) -> None:
        args = [*self.external_policy(), "--report"]
        subdir = self.directory / "other"
        subdir.mkdir()
        alias = subdir / ".." / self.traces.name
        for trace_bytes in (self.traces.read_bytes(), b"{"):
            self.traces.write_bytes(trace_bytes)
            for path in (self.source, self.policy, self.traces, alias):
                with self.subTest(path=path, valid=len(trace_bytes) > 1):
                    before = path.read_bytes()
                    code, _, err = self.invoke(*args, str(path))
                    self.assertEqual(code, 3)
                    self.assertIn("REPORT_IS_INPUT", err)
                    self.assertEqual(path.read_bytes(), before)

    def test_guard_checks_otlp_identity_even_if_names_differ(self) -> None:
        self.report.write_bytes(b"untouched")
        # A hard link can resolve to a different absolute path on disk.
        with patch.object(Path, "samefile", side_effect=lambda path: path == self.traces):
            code, _, err = self.invoke(*self.args, "--report", str(self.report))
        self.assertEqual(code, 3)
        self.assertIn("REPORT_IS_INPUT", err)
        self.assertEqual(self.report.read_bytes(), b"untouched")

    def test_error_replaces_success_atomically_and_never_echoes_raw_traces(self) -> None:
        args = [*self.args, "--report", str(self.report)]
        self.assertEqual(self.invoke(*args)[0], 0)
        previous = self.report.read_bytes()
        files = set(self.directory.iterdir())
        self.traces.write_bytes(b'{"resourceSpans": "private-trace-token"')
        with patch.object(Path, "replace", side_effect=PermissionError):
            self.assertEqual(self.invoke(*args)[0], 3)
        self.assertEqual(self.report.read_bytes(), previous)
        self.assertEqual(set(self.directory.iterdir()), files)

        code, out, err = self.invoke(*args)
        self.assertEqual(code, 3)
        report = self.report.read_text(encoding="utf-8")
        self.assertEqual(json.loads(report)["verdict"], "ERROR")
        self.assertNotIn("private-trace-token", out + err + report)
        self.assertEqual(set(self.directory.iterdir()), files)
