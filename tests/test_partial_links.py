"""Independent links and missing evidence across the gateway and ledger."""

import json
import unittest
from copy import deepcopy
from pathlib import Path
from typing import Any

from agent_reconcile import InputError, verify_execution

_FIXTURES = Path(__file__).resolve().parents[1] / "refund-cases.json"
_CASES = {case["id"]: case["input"] for case in json.loads(_FIXTURES.read_bytes())["cases"]}


def _without_gateway(case: str) -> dict[str, Any]:
    data: dict[str, Any] = deepcopy(_CASES[case])
    data["attempts"] = []
    data["coverage"]["attempts_until"] = None
    return data


class PartialLinkTests(unittest.TestCase):
    def test_sibling_refunds_preserve_duplicate_without_fabricating_dispatch(self) -> None:
        data = _without_gateway("double_commit_one_dispatch")
        data["effects"][1]["operation_id"] = None
        report = verify_execution(**data)
        self.assertEqual(report.verdict, "FAIL")
        self.assertIn("DUPLICATE_EFFECT", report.reason_codes)
        self.assertEqual(report.unlinked, ())
        operation = report.operations[0]
        self.assertEqual(operation.min_committed, 2)
        self.assertEqual(dict(operation.rules)["authorization"], "UNKNOWN")
        self.assertEqual(dict(operation.rules)["audit"], "UNKNOWN")

    def test_two_notifications_together_link_an_earlier_sibling(self) -> None:
        data = _without_gateway("double_commit_one_dispatch")
        rows = data["effects"]
        rows[0]["operation_id"] = None
        rows.append(
            dict(
                rows[1], event_id="e3", at="2026-01-15T12:02:01Z", state="pending", attempt_id=None
            )
        )
        rows[1]["operation_id"] = None
        report = verify_execution(**data)
        self.assertEqual(report.operations[0].effect_ids, ("ref-41", "ref-42"))
        self.assertIn("DUPLICATE_EFFECT", report.reason_codes)
        rows.reverse()
        self.assertEqual(verify_execution(**data), report)

    def test_contradictory_sibling_links_even_without_gateway(self) -> None:
        data = _without_gateway("independent_refunds")
        rows = data["effects"]
        rows[1]["attempt_id"] = rows[0]["attempt_id"]
        # The second operation ID becomes available on a separate event.
        rows.append(dict(rows[1], event_id="e3", attempt_id=None))
        rows[1]["operation_id"] = None
        with self.assertRaises(InputError) as raised:
            verify_execution(**data)
        self.assertEqual(raised.exception.code, "CONFLICTING_LINK")

    def test_unrelated_dispatch_and_unknown_origin_remain_unlinked(self) -> None:
        for origin in ("try-2", None):
            with self.subTest(origin=origin):
                data = _without_gateway("double_commit_one_dispatch")
                data["effects"][1].update(operation_id=None, attempt_id=origin)
                report = verify_execution(**data)
                self.assertEqual(report.unlinked, ("ref-42",))
                self.assertEqual(report.operations[0].min_committed, 1)
                self.assertNotIn("DUPLICATE_EFFECT", report.reason_codes)

    def test_partial_ledger_may_still_supply_the_origin(self) -> None:
        data = deepcopy(_CASES["lagging_ledger"])
        row = data["effects"][0]
        row["attempt_id"] = None
        initial = verify_execution(**data)
        self.assertEqual(initial.verdict, "UNKNOWN")
        self.assertEqual(initial.operations[0].min_committed, 1)
        data["effects"].append(
            dict(row, event_id="e3", at="2026-01-15T12:02:30Z", attempt_id="try-1")
        )
        data["coverage"].update(effects_final=True, effects_until=data["scope"]["end"])
        self.assertTrue(verify_execution(**data).passed)

    def test_complete_gateway_can_disprove_an_origin_despite_ledger_lag(self) -> None:
        data = deepcopy(_CASES["lagging_ledger"])
        data["effects"][0]["attempt_id"] = "missing"
        report = verify_execution(**data)
        self.assertEqual(report.verdict, "FAIL")
        self.assertIn("MISSING_ATTEMPT", report.reason_codes)
        data["effects"][0]["attempt_id"] = None
        data["attempts"] = []
        self.assertEqual(verify_execution(**data).verdict, "FAIL")

    def test_late_grants_disproved_only_with_complete_log_and_comparable_clocks(self) -> None:
        data = _without_gateway("retry_one_effect")
        data["approvals"][0]["at"] = "2026-01-15T12:03:00Z"
        report = verify_execution(**data)
        self.assertEqual(report.verdict, "FAIL")
        self.assertIn("GRANT_NOT_YET_VALID", report.reason_codes)
        data["coverage"]["clocks_comparable"] = False
        self.assertEqual(verify_execution(**data).verdict, "UNKNOWN")
        data["coverage"].update(approvals_until=None, clocks_comparable=True)
        self.assertEqual(verify_execution(**data).verdict, "UNKNOWN")

    def test_exclude_all_parameter_matches_without_assigning_a_grant(self) -> None:
        data = _without_gateway("wrong_ledger_amount")
        data["coverage"]["clocks_comparable"] = False
        report = verify_execution(**data)
        self.assertIn("NO_MATCHING_GRANT", report.reason_codes)
        self.assertEqual(dict(report.operations[0].rules)["execution_consistency"], "FAIL")
        data["coverage"]["approvals_until"] = None
        self.assertEqual(verify_execution(**data).verdict, "UNKNOWN")
        data["coverage"]["approvals_until"] = data["scope"]["end"]
        data["approvals"].append(
            dict(
                data["approvals"][0],
                event_id="g2",
                approval_id="ap-2",
                params=data["effects"][0]["params"],
            )
        )
        # One possible grant does not establish which grant was actually used.
        possible = verify_execution(**data)
        self.assertEqual(possible.verdict, "UNKNOWN")
        self.assertEqual(dict(possible.operations[0].rules)["execution_consistency"], "UNKNOWN")
