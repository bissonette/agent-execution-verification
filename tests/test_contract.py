"""Acceptance tests for the public API against the documented refund examples."""

import json
import unittest
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from agent_reconcile import InputError, verify_execution

CASES_PATH = Path(__file__).resolve().parents[1] / "refund-cases.json"


class RefundContractTests(unittest.TestCase):
    @unittest.skipIf(find_spec("yaml") is None, "optional PyYAML extra is unavailable")
    def test_documented_external_policy(self) -> None:
        examples = CASES_PATH.parent / "examples"
        data = json.loads((examples / "run-without-policy.json").read_bytes())
        report = verify_execution(**data, policy=examples / "security.yaml")
        report.assert_passed()
        self.assertEqual(report.operations[0].effect_ids, ("ref-41",))

    def test_refund_examples(self) -> None:
        cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))["cases"]
        self.assertEqual(len(cases), 33)
        self.assertEqual(len({case["id"] for case in cases}), len(cases))
        for case in cases:
            with self.subTest(case=case["id"]):
                self.check_case(case["input"], case["expected"])

    def check_case(self, snapshot: dict[str, Any], expected: dict[str, Any]) -> None:
        if expected["verdict"] == "ERROR":
            with self.assertRaises(InputError) as caught:
                verify_execution(**snapshot)
            self.assertIn(caught.exception.code, expected["reason_codes"])
            return

        report = verify_execution(**snapshot)
        self.assertEqual(report.verdict, expected["verdict"])
        self.assertEqual(report.exit_code, expected["exit_code"])
        self.assertIs(report.passed, expected["verdict"] == "PASS")
        if report.passed:
            report.assert_passed()
        else:
            with self.assertRaises(AssertionError):
                report.assert_passed()

        data = report.to_dict()
        self.assertEqual(data["verdict"], report.verdict)
        self.assertEqual(data["exit_code"], report.exit_code)
        self.assertEqual(set(data["operations"]), set(expected["operations"]))
        self.assertLessEqual(set(expected["reason_codes"]), set(data["reason_codes"]))
        for operation, wanted in expected["operations"].items():
            with self.subTest(operation=operation):
                actual = data["operations"][operation]
                self.assertEqual(actual["outcome"], wanted["outcome"])
                self.assertIs(type(actual["min_committed"]), int)
                self.assertEqual(actual["min_committed"], wanted["min_committed"])
                # The examples specify required rules and allow extra diagnostics.
                for rule, verdict in wanted["rules"].items():
                    self.assertEqual(actual["rules"][rule], verdict, rule)
