"""Cross-source edge cases that do not fit single-field validation tests."""

import json
import unittest
from copy import deepcopy
from pathlib import Path
from typing import Any

from agent_reconcile import InputError, Policy, verify_execution
from agent_reconcile.report import aggregate

FIXTURES = Path(__file__).resolve().parents[1] / "refund-cases.json"
CASES = {case["id"]: case["input"] for case in json.loads(FIXTURES.read_bytes())["cases"]}


class ReconciliationTests(unittest.TestCase):
    def test_empty_or_inapplicable_checks_do_not_pass(self) -> None:
        self.assertEqual(aggregate([]), "UNKNOWN")
        self.assertEqual(aggregate(["NA", "NA"]), "UNKNOWN")
        self.assertEqual(aggregate(["NA", "PASS"]), "PASS")
        self.assertEqual(aggregate(["PASS", "UNKNOWN", "FAIL"]), "FAIL")

    def setUp(self) -> None:
        self.run_data: dict[str, Any] = deepcopy(CASES["retry_one_effect"])

    def test_pending_before_dispatch_survives_history_merge(self) -> None:
        rows = self.run_data["effects"]
        rows.append(dict(rows[0], state="pending", event_id="e0", at="2026-01-15T12:00:20Z"))
        report = verify_execution(**self.run_data)
        self.assertIn("EFFECT_BEFORE_DISPATCH", report.reason_codes)
        self.assertEqual(report.verdict, "FAIL")
        self.assertEqual(report.operations[0].min_committed, 1)

    def test_observed_revocation_survives_missing_grant(self) -> None:
        data = deepcopy(CASES["revoked_before_retry"])
        data["approvals"].pop(0)
        data["coverage"]["approvals_until"] = None
        report = verify_execution(**data)
        self.assertIn("GRANT_REVOKED", report.reason_codes)
        self.assertEqual(report.verdict, "FAIL")

    def test_gateway_could_still_resolve_link(self) -> None:
        data = deepcopy(CASES["orphan_partial"])
        data["effects"][0]["operation_id"] = None
        report = verify_execution(**data)
        self.assertEqual(report.verdict, "UNKNOWN")
        self.assertEqual(report.unlinked, ("ref-41",))

    def test_link_from_dispatch_without_operation_field(self) -> None:
        self.run_data["effects"][0]["operation_id"] = None
        self.assertTrue(verify_execution(**self.run_data).passed)

    def test_missing_grant_reference_is_known_absence(self) -> None:
        self.run_data["attempts"][0]["approval_id"] = None
        self.run_data["coverage"]["approvals_until"] = None
        report = verify_execution(**self.run_data)
        self.assertIn("NO_GRANT", report.reason_codes)
        self.assertEqual(report.verdict, "FAIL")

    def test_new_operation_not_in_harness_scope(self) -> None:
        data = deepcopy(CASES["independent_refunds"])
        data["scope"]["expected_operations"].pop()
        report = verify_execution(**data)
        self.assertIn("UNEXPECTED_OPERATION", report.reason_codes)
        self.assertEqual(len(report.operations), 2)
        self.assertFalse(report.passed)

    def test_same_id_cannot_describe_two_objects(self) -> None:
        for name, code, replacement in (
            ("approvals", "CONFLICTING_GRANT", {"actor_id": "other"}),
            ("attempts", "CONFLICTING_ATTEMPT", {"actor_id": "other"}),
            ("effects", "CONFLICTING_EFFECT", {"state": "failed"}),
        ):
            with self.subTest(stream=name):
                data = deepcopy(self.run_data)
                rows = data[name]
                rows.append(dict(rows[0], event_id="other", **replacement))
                with self.assertRaises(InputError) as caught:
                    verify_execution(**data)
                self.assertEqual(caught.exception.code, code)

    def test_grant_for_another_operation(self) -> None:
        data = deepcopy(CASES["independent_refunds"])
        data["attempts"][1]["approval_id"] = "ap-1"
        report = verify_execution(**data)
        self.assertIn("GRANT_SCOPE_MISMATCH", report.reason_codes)

    def test_revoke_at_dispatch_already_blocks(self) -> None:
        data = deepcopy(CASES["revoked_before_retry"])
        data["approvals"][1]["at"] = data["attempts"][1]["at"]
        self.assertIn("GRANT_REVOKED", verify_execution(**data).reason_codes)

    def test_reordered_notifications_do_not_change_evidence_references(self) -> None:
        data = deepcopy(CASES["status_history"])
        initial = verify_execution(**data).to_dict()
        for name in ("approvals", "attempts", "effects"):
            data[name].reverse()
            data[name] += deepcopy(data[name])
        self.assertEqual(verify_execution(**data).to_dict(), initial)

    def test_generators_and_policy_object(self) -> None:
        self.run_data["policy"] = Policy()
        for source in ("approvals", "attempts", "effects"):
            self.run_data[source] = iter(self.run_data[source])
        verify_execution(**self.run_data).assert_passed()

    def test_redaction_does_not_change_subsequent_reports(self) -> None:
        data = deepcopy(CASES["retry_two_effects"])
        data["effects"][0]["event_id"] = "event:SECRET"
        data["attempts"][0]["idempotency_key"] = "secret-key"
        report = verify_execution(**data)
        before = report.to_dict()
        public = json.dumps(report.to_dict(redact=True))
        for value in ("op-17", "event:SECRET", "secret-key", "ref-41", "shop-A", "pay-7"):
            self.assertNotIn(value, public)
        self.assertIn("DUPLICATE_EFFECT", public)
        self.assertNotIn("secret-key", json.dumps(before))
        self.assertEqual(before, report.to_dict())

    def test_no_false_success_with_empty_coverage(self) -> None:
        self.run_data["coverage"] = {}
        report = verify_execution(**self.run_data)
        self.assertEqual(report.verdict, "UNKNOWN")
        with self.assertRaisesRegex(AssertionError, "UNKNOWN"):
            report.assert_passed()
