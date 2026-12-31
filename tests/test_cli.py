"""CI exit codes, strict loading, safe output, and module entry point."""

import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from agent_reconcile.cli import main

ROOT = Path(__file__).resolve().parents[1]
POLICY = """\
version: 1
profile: refund.v1
authorization_at: dispatch
delegation: forbid
max_effects: 1
require_effect: true
"""


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name)
        self.source = directory / "run.json"
        self.policy = directory / "security.json"
        self.report = directory / "report.json"
        self.args = ["verify", "--input", str(self.source)]
        examples = (ROOT / "refund-cases.json").read_text(encoding="utf-8")
        self.cases: dict[str, dict[str, Any]] = {
            case["id"]: case for case in json.loads(examples)["cases"]
        }
        self.snapshot = self.cases["retry_one_effect"]["input"]

    def write_snapshot(self, snapshot: object) -> None:
        self.source.write_text(json.dumps(snapshot), encoding="utf-8")

    def invoke(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_exit_codes_and_diagnostics_for_every_example(self) -> None:
        for name, case in self.cases.items():
            with self.subTest(case=name):
                self.write_snapshot(case["input"])
                code, out, err = self.invoke(*self.args)
                expected = case["expected"]
                self.assertEqual(code, expected["exit_code"])
                self.assertEqual(err, "")
                result = json.loads(out)
                self.assertEqual(result["verdict"], expected["verdict"])
                self.assertEqual(result["exit_code"], code)
                self.assertLessEqual(set(expected["reason_codes"]), set(result["reason_codes"]))

    def test_external_policy_and_file_report(self) -> None:
        self.policy.write_text(json.dumps(self.snapshot.pop("policy")), encoding="utf-8")
        self.write_snapshot(self.snapshot)
        args = [*self.args, "--policy", str(self.policy)]
        code, stdout, err = self.invoke(*args)
        self.assertEqual((code, err), (0, ""))
        code, summary, err = self.invoke(*args, "--report", str(self.report))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("PASS", summary)
        self.assertNotIn("operations", summary)
        self.assertEqual(self.report.read_text(encoding="utf-8"), stdout)

    def test_external_yaml_policy(self) -> None:
        del self.snapshot["policy"]
        self.write_snapshot(self.snapshot)
        path = self.policy.with_suffix(".yaml")
        path.write_text(POLICY, encoding="utf-8")
        args = [*self.args, "--policy", str(path)]
        code, out, _ = self.invoke(*args)
        if find_spec("yaml") is None:
            self.assertEqual(code, 3)
            self.assertIn("YAML_UNAVAILABLE", json.loads(out)["reason_codes"])
            return
        self.assertEqual(code, 0)
        path.write_text(POLICY + "version: 1\n", encoding="utf-8")
        self.assertEqual(self.invoke(*args)[0], 3)

    def test_error_report_replaces_previous_success(self) -> None:
        self.write_snapshot(self.snapshot)
        args = [*self.args, "--report", str(self.report)]
        self.assertEqual(self.invoke(*args)[0], 0)
        self.source.write_text("{", encoding="utf-8")
        code, summary, _ = self.invoke(*args)
        self.assertEqual(code, 3)
        self.assertIn("ERROR", summary)
        self.assertEqual(json.loads(self.report.read_text(encoding="utf-8"))["verdict"], "ERROR")

    def test_exactly_one_policy_and_explicit_external_path(self) -> None:
        policy = json.dumps(self.snapshot["policy"])
        self.policy.write_text(policy, encoding="utf-8")
        external = ["--policy", str(self.policy)]
        self.write_snapshot(self.snapshot)
        self.assertEqual(self.invoke(*self.args, *external)[0], 3)
        self.snapshot["policy"] = str(self.policy)
        self.write_snapshot(self.snapshot)
        self.assertEqual(self.invoke(*self.args)[0], 3)
        del self.snapshot["policy"]
        self.write_snapshot(self.snapshot)
        self.assertEqual(self.invoke(*self.args)[0], 3)
        self.assertEqual(self.invoke(*self.args, *external, *external)[0], 3)
        self.policy.write_text('{"version": 1,' + policy[1:], encoding="utf-8")
        self.assertEqual(self.invoke(*self.args, *external)[0], 3)
        self.policy.unlink()
        self.assertEqual(self.invoke(*self.args, *external)[0], 3)

    def test_strict_json_and_snapshot_shape(self) -> None:
        valid = json.dumps(self.snapshot)
        invalid = (
            b"\xff",
            b"[]",
            b"{",
            valid.replace('"amount_minor":', '"amount_minor": 1, "amount_minor":', 1).encode(),
            valid.replace('"policy":', '"policy": {}, "policy":', 1).encode(),
            valid.replace('"scope":', '"extra": null, "scope":', 1).encode(),
            valid.replace('"attempts":', '"traces":', 1).encode(),
            valid.replace("500000", "NaN", 1).encode(),
        )
        for index, content in enumerate(invalid):
            with self.subTest(index=index):
                self.source.write_bytes(content)
                code, out, _ = self.invoke(*self.args)
                self.assertEqual(code, 3)
                self.assertEqual(json.loads(out)["verdict"], "ERROR")

    def test_never_overwrite_snapshot_or_policy(self) -> None:
        self.policy.write_text(json.dumps(self.snapshot.pop("policy")), encoding="utf-8")
        self.write_snapshot(self.snapshot)
        args = [*self.args, "--policy", str(self.policy), "--report"]
        for path in (self.source, self.policy):
            with self.subTest(path=path.name):
                before = path.read_bytes()
                self.assertEqual(self.invoke(*args, str(path))[0], 3)
                self.assertEqual(path.read_bytes(), before)

    def test_reject_hard_link_to_input(self) -> None:
        self.write_snapshot(self.snapshot)
        try:
            self.report.hardlink_to(self.source)
        except OSError:
            self.skipTest("Hard links are unavailable on this filesystem.")
        before = self.source.read_bytes()
        self.assertEqual(self.invoke(*self.args, "--report", str(self.report))[0], 3)
        self.assertEqual(self.source.read_bytes(), before)
        self.assertTrue(self.source.samefile(self.report))

    def test_check_file_identity_even_when_paths_differ(self) -> None:
        self.write_snapshot(self.snapshot)
        self.report.write_text("unchanged", encoding="utf-8")
        # Exercise the guard on systems that cannot create real hard links.
        with patch.object(Path, "samefile", return_value=True) as samefile:
            code, _, err = self.invoke(*self.args, "--report", str(self.report))
        samefile.assert_called_once_with(self.source)
        self.assertEqual(code, 3)
        self.assertIn("REPORT_IS_INPUT", err)
        self.assertEqual(self.report.read_text(encoding="utf-8"), "unchanged")

    def test_missing_input_or_unwritable_destination(self) -> None:
        self.assertEqual(self.invoke(*self.args)[0], 3)
        self.write_snapshot(self.snapshot)
        self.assertEqual(self.invoke(*self.args, "--report", str(self.source.parent))[0], 3)

    def test_private_values_stay_out_of_reports_and_errors(self) -> None:
        private = "private-token-7731"
        snapshot = json.dumps(self.cases["retry_two_effects"]["input"]).replace("op-17", private)
        self.source.write_text(snapshot, encoding="utf-8")
        code, out, err = self.invoke(*self.args)
        self.assertEqual(code, 1)
        self.assertIn("DUPLICATE_EFFECT", out)
        for value in (private, "pay-7", "support-1", "key-17", "ref-41"):
            self.assertNotIn(value, out + err)
        code, out, err = self.invoke(*self.args, "--report", str(self.report))
        self.assertEqual(code, 1)
        self.assertNotIn(private, out + err + self.report.read_text(encoding="utf-8"))
        self.source.write_text("{" + private, encoding="utf-8")
        for args in (self.args, [*self.args, "--unexpected", private], ["verify"]):
            code, out, err = self.invoke(*args)
            self.assertEqual(code, 3)
            self.assertNotIn(private, out + err)

    def test_python_module_exits_with_unknown(self) -> None:
        self.write_snapshot(self.cases["lagging_ledger"]["input"])
        result = subprocess.run(
            [sys.executable, "-B", "-m", "agent_reconcile", *self.args],
            env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
            cwd=self.source.parent,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(json.loads(result.stdout)["verdict"], "UNKNOWN")
