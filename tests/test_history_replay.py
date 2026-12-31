"""Examples are executable, and the final control must not leak into previous reads."""

import io
import json
import unittest
from contextlib import redirect_stdout
from copy import deepcopy

from agent_reconcile import RefundHistoryReport, verify_refund_history
from examples.history_replay import DATA, main, replay


def load(name):
    return json.loads((DATA / (name + ".json")).read_bytes())


class HistoryReplayTests(unittest.TestCase):
    def test_decisions_and_counts(self):
        cleared, lost, masked, checked = replay().values()
        self.assertIsInstance(cleared, RefundHistoryReport)
        cleared.assert_passed()
        self.assertEqual([step.verdict for step in cleared.steps], ["UNKNOWN", "PASS"])
        self.assertEqual([step.pending_count for step in cleared.steps], [1, 0])
        self.assertEqual([step.verdict for step in lost.steps], ["UNKNOWN", "FAIL", "FAIL"])
        self.assertEqual([step.committed_count for step in lost.steps], [1, 2, 2])
        self.assertEqual(lost.steps[-1].visible_count, 1)
        self.assertEqual(lost.steps[-1].retained_count, 1)
        self.assertEqual(lost.exit_code, 1)
        self.assertIn("DUPLICATE_EFFECT", lost.reason_codes)
        self.assertIn("PREVIOUS_LINKS_ABSENT", lost.steps[-1].gaps)
        self.assertTrue(masked.passed)
        self.assertEqual(checked.exit_code, 2)
        self.assertEqual(masked.steps[:-1], checked.steps[:-1])
        self.assertIn("CONTROL_TOTALS_MISMATCH", checked.reason_codes)
        self.assertNotIn("DUPLICATE_EFFECT", checked.reason_codes)
        with self.assertRaisesRegex(AssertionError, "CONTROL_TOTALS_MISMATCH"):
            checked.assert_passed()

    def test_late_refund_refutes_a_previous_claim_of_finality(self):
        snapshot = load("snapshot")
        first = load("masked")["reads"][0]
        second = load("duplicate")["reads"][1]
        history = {"mode": "test", "reads": [first, second]}
        result = verify_refund_history(history, **snapshot)
        self.assertEqual([step.verdict for step in result.steps], ["PASS", "FAIL"])
        self.assertIn("FINAL_EXPORT_CONTRADICTED", result.reason_codes)
        self.assertIn("DUPLICATE_EFFECT", result.reason_codes)
        # A late failed refund still disproves the earlier account-wide inventory claim.
        history["reads"][1] = load("cleared")["reads"][1]
        result = verify_refund_history(history, **snapshot)
        self.assertEqual(result.reason_codes, ("FINAL_EXPORT_CONTRADICTED",))
        self.assertEqual(result.exit_code, 1)
        first["coverage"]["effects_final"] = False
        verify_refund_history(history, **snapshot).assert_passed()

    def test_delegated_refund_survives_recovery(self):
        snapshot = json.loads((DATA.parent / "delegated-refund.json").read_bytes())
        current = load("snapshot")
        for record in snapshot["approvals"] + snapshot["attempts"]:
            if "params" in record:
                record["params"] = deepcopy(current["attempts"][0]["params"])
        del snapshot["effects"]
        snapshot.update(scope=current["scope"], coverage=current["coverage"])
        verify_refund_history(load("cleared"), **snapshot).assert_passed()
        result = verify_refund_history(load("duplicate"), **snapshot)
        self.assertIn("DUPLICATE_EFFECT", result.reason_codes)
        self.assertEqual(dict(result.report.operations[0].rules)["delegation"], "PASS")

    def test_summary_is_safe_for_an_actions_job(self):
        stream = io.StringIO()
        with redirect_stdout(stream):
            main()
        output = stream.getvalue()
        self.assertIn("UNKNOWN → FAIL → FAIL", output)
        self.assertIn("MISMATCH", output)
        for token in ("op-17", "try-1", "123456", "shop-A", "500000", "support-agent"):
            self.assertNotIn(token, output)
