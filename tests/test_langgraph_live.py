"""Exercise the real LangGraph review, checkpoint and retry with a local provider."""

import unittest
from importlib.util import find_spec
from unittest.mock import patch

from agent_reconcile import InputError, verify_execution
from agent_reconcile.langgraph import InterruptBinding
from examples import langgraph_refund


@unittest.skipUnless(find_spec("langgraph"), "Install the langgraph extra to run graph scenarios")
class LangGraphReplayTests(unittest.TestCase):
    def test_one_review_survives_the_failed_dispatch(self) -> None:
        # Observe the real adapter calls without replacing any graph behavior.
        with (
            patch.object(langgraph_refund, "_grant", wraps=langgraph_refund._grant) as issue,
            patch.object(
                InterruptBinding, "dispatch", autospec=True, side_effect=InterruptBinding.dispatch
            ) as send,
        ):
            evidence = langgraph_refund.snapshot("safe")
        issue.assert_called_once_with()
        self.assertEqual(len(evidence["approvals"]), 1)
        self.assertEqual(send.call_count, 2)
        calls = send.call_args_list
        reviewed = calls[0].args[0]
        self.assertTrue(reviewed.interrupt_id)
        for call in calls:
            self.assertIs(call.args[0], reviewed)
            self.assertEqual(call.kwargs["thread_id"], "thread-17")
            self.assertEqual(call.kwargs["interrupt_id"], reviewed.interrupt_id)
        attempts = evidence["attempts"]
        self.assertEqual([a["attempt_id"] for a in attempts], ["try-1", "try-2"])
        self.assertEqual([a["run_id"] for a in attempts], ["run-A", "run-B"])
        self.assertEqual({a["approval_id"] for a in attempts}, {"ap-1"})
        self.assertEqual({a["idempotency_key"] for a in attempts}, {"key-17"})
        self.assertEqual([e["attempt_id"] for e in evidence["effects"]], ["try-1"])
        verify_execution(**evidence).assert_passed()

    def test_distinct_refunds_and_incomplete_export(self) -> None:
        duplicate = langgraph_refund.snapshot("duplicate")
        partial = langgraph_refund.snapshot("partial")
        self.assertEqual(duplicate["approvals"], partial["approvals"])
        self.assertEqual(duplicate["attempts"], partial["attempts"])
        self.assertEqual([e["effect_id"] for e in duplicate["effects"]], ["ref-41", "ref-42"])
        self.assertEqual(partial["effects"], duplicate["effects"][:1])
        report = verify_execution(**duplicate)
        self.assertEqual(report.verdict, "FAIL")
        self.assertIn("DUPLICATE_EFFECT", report.reason_codes)
        report = verify_execution(**partial)
        self.assertEqual(report.verdict, "UNKNOWN")
        self.assertIn("EFFECTS_INCOMPLETE", report.reason_codes)

    def test_retry_uses_the_actual_outgoing_amount(self) -> None:
        evidence = langgraph_refund.snapshot("tampered")
        self.assertEqual(evidence["approvals"][0]["params"]["amount_minor"], 500_000)
        amounts = [a["params"]["amount_minor"] for a in evidence["attempts"]]
        self.assertEqual(amounts, [500_000, 500_001])
        report = verify_execution(**evidence)
        self.assertEqual(report.verdict, "FAIL")
        self.assertIn("PARAMETER_MISMATCH", report.reason_codes)
        self.assertEqual(report.operations[0].min_committed, 1)

    def test_rejection_skips_grant_and_dispatch(self) -> None:
        with patch.object(langgraph_refund, "_grant", wraps=langgraph_refund._grant) as issue:
            evidence = langgraph_refund.snapshot("reject")
        issue.assert_not_called()
        self.assertEqual(evidence["approvals"], [])
        self.assertEqual(evidence["attempts"], [])
        self.assertEqual(evidence["effects"], [])

    def test_payload_cannot_override_the_reviewers_limit(self) -> None:
        grant = langgraph_refund._grant()
        grant["params"]["amount_minor"] = 499_999
        with (
            patch.object(langgraph_refund, "_grant", return_value=grant),
            self.assertRaises(InputError) as caught,
        ):
            langgraph_refund.snapshot("safe")
        self.assertEqual(caught.exception.code, "SDK_GRANT_MISMATCH")
