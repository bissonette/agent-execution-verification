"""Verify that the documented two-worker refund keeps one authorization boundary."""

import json
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from agent_reconcile import verify_execution

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "delegated-refund.json"


class DelegatedRefundExampleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.snapshot: dict[str, Any] = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        self.grants = {item["approval_id"]: item for item in self.snapshot["approvals"]}

    def test_retry_by_another_worker_obeys_the_original_grant(self) -> None:
        report = verify_execution(**self.snapshot)
        report.assert_passed()
        operation = report.to_dict()["operations"]["op-17"]
        self.assertEqual(operation["rules"]["delegation"], "PASS")
        self.assertEqual(operation["rules"]["idempotency"], "PASS")
        self.assertEqual(operation["min_committed"], 1)

    def test_matching_request_and_leaf_can_still_exceed_the_parent(self) -> None:
        self.grants["ap-worker-2"]["params"]["amount_minor"] = 700_000
        self.snapshot["attempts"][1]["params"]["amount_minor"] = 700_000
        report = verify_execution(**self.snapshot)
        self.assertEqual(report.verdict, "FAIL")
        rules = report.to_dict()["operations"]["op-17"]["rules"]
        self.assertEqual(rules["authorization"], "FAIL")
        self.assertEqual(rules["parameter_integrity"], "FAIL")
        self.assertEqual(rules["delegation"], "FAIL")
        # Only the first worker's unmodified request produced a refund.
        self.assertEqual(rules["execution_consistency"], "PASS")
        self.assertEqual(rules["idempotency"], "PASS")

    def test_committed_refund_must_also_match_the_ancestors(self) -> None:
        # Every local record agrees, yet the approved amount was 500,000.
        self.grants["ap-worker-1"]["params"]["amount_minor"] = 700_000
        self.snapshot["attempts"][0]["params"]["amount_minor"] = 700_000
        self.snapshot["effects"][0]["params"]["amount_minor"] = 700_000
        report = verify_execution(**self.snapshot)
        self.assertEqual(report.verdict, "FAIL")
        rules = report.to_dict()["operations"]["op-17"]["rules"]
        for rule in ("delegation", "authorization", "parameter_integrity", "execution_consistency"):
            self.assertEqual(rules[rule], "FAIL", rule)
        self.assertEqual(rules["idempotency"], "PASS")

    def test_unused_grant_cannot_extend_the_parent_deadline(self) -> None:
        self.snapshot["attempts"].pop()
        self.grants["ap-worker-2"]["expires_at"] = "2026-01-15T12:04:31Z"
        self.snapshot["coverage"]["clocks_comparable"] = False
        report = verify_execution(**self.snapshot)
        self.assertEqual(report.verdict, "FAIL")
        self.assertEqual(report.to_dict()["operations"]["op-17"]["rules"]["delegation"], "FAIL")

    def test_two_valid_branches_still_share_one_refund_limit(self) -> None:
        effects = self.snapshot["effects"]
        effects.append(
            {
                **effects[0],
                "event_id": "e2",
                "at": "2026-01-15T12:02:02Z",
                "attempt_id": "try-2",
                "effect_id": "ref-42",
            }
        )
        report = verify_execution(**self.snapshot)
        self.assertEqual(report.verdict, "FAIL")
        operation = report.to_dict()["operations"]["op-17"]
        self.assertEqual(operation["rules"]["delegation"], "PASS")
        self.assertEqual(operation["rules"]["idempotency"], "FAIL")
        self.assertEqual(operation["min_committed"], 2)

    def test_revocation_at_every_second_of_the_example_window(self) -> None:
        # Independent timeline of the example, in seconds since 12:00 UTC.
        # Each pair gives the last descendant grant and the last dispatch.
        deadlines = {
            "ap-root": (90, 120),
            "ap-lead": (90, 120),
            "ap-worker-1": (-1, 60),
            "ap-worker-2": (-1, 120),
        }
        start = datetime.fromisoformat(self.snapshot["scope"]["start"])
        original = self.snapshot["approvals"]
        for key, (issued, sent) in deadlines.items():
            for second in range(600):
                revoke = {
                    "event_id": "rev",
                    "at": (start + timedelta(seconds=second)).isoformat(),
                    "kind": "revoke",
                    "operation_id": "op-17",
                    "approval_id": key,
                }
                self.snapshot["approvals"] = [*original, revoke]
                for clocks in (True, False):
                    self.snapshot["coverage"]["clocks_comparable"] = clocks
                    if clocks:
                        expected = "FAIL" if second <= sent else "PASS"
                    else:
                        # The approval service can still order its own decisions.
                        expected = "FAIL" if second <= issued else "UNKNOWN"
                    report = verify_execution(**self.snapshot)
                    case = (key, second, clocks)
                    self.assertEqual(report.verdict, expected, case)
                    self.assertEqual(dict(report.operations[0].rules)["delegation"], expected, case)
