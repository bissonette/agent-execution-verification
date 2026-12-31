"""Batch CLI checks for isolation, exit status, redaction and JUnit semantics."""

import io
import json
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from agent_reconcile.cli import main

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "actions"


def _snapshot(example: str = "email-send") -> dict[str, Any]:
    return json.loads((EXAMPLES / f"{example}.json").read_bytes())


class SuiteTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.directory = self.root / "private cases"
        self.directory.mkdir()
        self.junit = self.directory / "private-report.xml"

    def write(self, number: int, snapshot: object) -> Path:
        path = self.directory / f"{number}-private-case.json"
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        return path

    def assert_redacted(self, text: str) -> None:
        for token in ("private", "op-email.send-17", "contact-8", "receipt-1", "support-1"):
            self.assertNotIn(token, text)

    def invoke(
        self, expected: int, *, source: Path | None = None, junit: Path | None = None
    ) -> dict[str, Any]:
        args = ["suite", "--input", str(source or self.directory)]
        if junit is not None:
            args.extend(["--junit", str(junit)])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(args)
        self.assert_redacted(out.getvalue() + err.getvalue())
        self.assertEqual(code, expected, err.getvalue())
        summary = json.loads(out.getvalue())
        self.assertEqual(summary["exit_code"], code)
        if "cases" in summary:
            self.assertEqual(err.getvalue(), "")
        else:
            self.assertEqual(summary["verdict"], "ERROR")
            self.assertIs(summary["junit_written"], False)
            self.assertIn(summary["reason_codes"][0], err.getvalue())
        return summary

    def test_priority_and_lexical_order_are_independent_of_creation_order(self) -> None:
        self.write(9, _snapshot())
        self.assertEqual(self.invoke(0)["verdict"], "PASS")
        self.assertFalse(self.junit.exists())
        uncertain = _snapshot()
        uncertain["coverage"]["effects_final"] = False
        self.write(2, uncertain)
        self.assertEqual(self.invoke(2)["verdict"], "UNKNOWN")
        changed = _snapshot("file-delete")
        changed["attempts"][1]["params"]["version_id"] = "private-version"
        self.write(10, changed)
        self.assertEqual(self.invoke(1)["verdict"], "FAIL")
        # The invalid case sorts first. It must not suppress the remaining reports.
        (self.directory / "1-private-error.JSON").write_text("{private", encoding="utf-8")
        summary = self.invoke(3, junit=self.junit)
        self.assertEqual(summary["counts"], {"PASS": 1, "UNKNOWN": 1, "FAIL": 1, "ERROR": 1})
        expected = [
            ("ERROR", "invalid", "INVALID_JSON"),
            ("FAIL", "file.delete.v1", "PARAMETER_MISMATCH"),
            ("UNKNOWN", "email.send.v1", "EFFECTS_UNSETTLED"),
            ("PASS", "email.send.v1", None),
        ]
        xml = self.junit.read_text(encoding="utf-8")
        self.assert_redacted(xml)
        root = ET.fromstring(xml)
        self.assertEqual(root.tag, "testsuite")
        for key, value in (("tests", "4"), ("failures", "2"), ("errors", "1"), ("skipped", "0")):
            self.assertEqual(root.get(key), value)
        rows = zip(summary["cases"], root.findall("testcase"), expected, strict=True)
        for i, (case, node, (verdict, profile, reason)) in enumerate(rows, 1):
            self.assertEqual(case["name"], f"case-{i:04d}")
            self.assertEqual(node.get("name"), case["name"])
            self.assertEqual((case["verdict"], case["profile"]), (verdict, profile))
            self.assertEqual(node.get("classname"), profile)
            if reason is None:
                self.assertEqual(len(node), 0)
            else:
                self.assertIn(reason, case["reason_codes"])
                self.assertEqual(len(node), 1)
                self.assertEqual(node[0].tag, "error" if verdict == "ERROR" else "failure")
                self.assertEqual(node[0].get("type"), verdict)
                self.assertIn(reason, node[0].text or "")

    def test_complementary_files_with_the_same_ids_must_not_fill_each_others_gaps(self) -> None:
        gateway, ledger = _snapshot(), _snapshot()
        gateway["effects"] = []
        gateway["coverage"].update(effects_until=None, effects_final=False)
        ledger.update(approvals=[], attempts=[])
        ledger["coverage"].update(approvals_until=None, attempts_until=None)
        self.write(1, gateway)
        self.write(2, ledger)
        first, second = self.invoke(2)["cases"]
        self.assertEqual((first["verdict"], second["verdict"]), ("UNKNOWN", "UNKNOWN"))
        self.assertIn("EFFECTS_INCOMPLETE", first["reason_codes"])
        self.assertNotIn("EFFECTS_INCOMPLETE", second["reason_codes"])
        self.assertIn("MISSING_ATTEMPT", second["reason_codes"])

    def test_snapshots_cannot_select_external_policies_or_echo_invalid_profiles(self) -> None:
        snapshot = _snapshot()
        policy = snapshot.pop("policy")
        path = self.root / "private-policy.json"
        path.write_text(json.dumps(policy), encoding="utf-8")
        self.write(1, snapshot)
        self.write(2, {**snapshot, "policy": str(path)})
        self.write(3, {**snapshot, "policy": {**policy, "profile": "private-profile"}})
        rows = self.invoke(3, junit=self.junit)["cases"]
        self.assertEqual([row["verdict"] for row in rows], ["ERROR"] * 3)
        self.assertEqual(rows[0]["reason_codes"], ["POLICY_SOURCE"])
        self.assertEqual(rows[1]["reason_codes"], ["INVALID_POLICY"])
        self.assert_redacted(self.junit.read_text(encoding="utf-8"))

    def test_unreadable_case_does_not_prevent_later_checks(self) -> None:
        blocked = self.write(1, _snapshot())
        self.write(2, _snapshot())
        read = Path.read_text

        def guarded(path: Path, **options: Any) -> str:
            if path == blocked:
                raise PermissionError("private-storage")
            return read(path, **options)

        with patch.object(Path, "read_text", guarded):
            error, success = self.invoke(3, junit=self.junit)["cases"]
        self.assertEqual(error["reason_codes"], ["INPUT_IO_ERROR"])
        self.assertEqual(success["verdict"], "PASS")
        self.assert_redacted(self.junit.read_text(encoding="utf-8"))

    def test_empty_suite_replaces_stale_success_and_ignores_nested_snapshots(self) -> None:
        source = self.write(1, _snapshot())
        self.invoke(0, junit=self.junit)
        nested = self.directory / "private-subdirectory"
        nested.mkdir()
        source.rename(nested / source.name)
        (self.directory / "readme.txt").write_text("private", encoding="utf-8")
        summary = self.invoke(3, junit=self.junit)
        self.assertEqual(len(summary["cases"]), 1)
        self.assertEqual(summary["cases"][0]["reason_codes"], ["EMPTY_SUITE"])
        root = ET.parse(self.junit).getroot()
        self.assertEqual(root.get("errors"), "1")
        self.assertIn("EMPTY_SUITE", root.findtext("testcase/error") or "")

    def test_bad_directory_cannot_replace_the_report(self) -> None:
        regular = self.write(1, _snapshot())
        self.junit.write_bytes(b"unchanged")
        for directory in (self.root / "private-missing", regular):
            with self.subTest(directory=directory.name):
                self.invoke(3, source=directory, junit=self.junit)
                self.assertEqual(self.junit.read_bytes(), b"unchanged")
        with patch.object(Path, "is_symlink", return_value=True):
            result = self.invoke(3, junit=self.junit)
        self.assertEqual(result["reason_codes"], ["INVALID_SUITE_INPUT"])
        self.assertEqual(self.junit.read_bytes(), b"unchanged")

    def test_junit_must_not_overwrite_any_case_or_create_a_future_case(self) -> None:
        self.write(1, _snapshot())
        other = self.write(2, _snapshot("file-delete"))
        before = other.read_bytes()
        result = self.invoke(3, junit=other)
        self.assertEqual(result["reason_codes"], ["REPORT_IS_INPUT"])
        self.assertEqual(other.read_bytes(), before)
        future = self.directory / "private-output.JSON"
        self.assertEqual(self.invoke(3, junit=future)["reason_codes"], ["INVALID_REPORT_PATH"])
        self.assertFalse(future.exists())

    def test_xml_alias_of_second_input_is_rejected(self) -> None:
        self.write(1, _snapshot())
        other = self.write(2, _snapshot("file-delete"))
        before = other.read_bytes()
        try:
            self.junit.hardlink_to(other)
        except OSError:
            # Some workspaces disallow hard links. Simulate only the file identity check.
            self.junit.write_bytes(before)
            self.enterContext(
                patch.object(Path, "samefile", lambda a, b: (a, b) == (self.junit, other))
            )
        self.assertEqual(self.invoke(3, junit=self.junit)["reason_codes"], ["REPORT_IS_INPUT"])
        self.assertEqual(self.junit.read_bytes(), before)
        self.assertEqual(other.read_bytes(), before)

    def test_failed_atomic_replace_reports_failure_and_leaves_no_temporary_output(self) -> None:
        self.write(1, _snapshot())
        self.junit.write_bytes(b"unchanged")
        before = set(self.directory.iterdir())
        with patch.object(Path, "replace", side_effect=PermissionError("private-path")):
            result = self.invoke(3, junit=self.junit)
        self.assertEqual(result["reason_codes"], ["REPORT_IO_ERROR"])
        self.assertEqual(self.junit.read_bytes(), b"unchanged")
        self.assertEqual(set(self.directory.iterdir()), before)
