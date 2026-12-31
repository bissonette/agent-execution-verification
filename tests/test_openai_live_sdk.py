"""Use the real Agents SDK locally, with no hosted model or API credential."""

import os
import unittest
from importlib.util import find_spec
from unittest.mock import patch

from agent_reconcile import InputError, verify_execution
from examples import openai_refund


@unittest.skipUnless(find_spec("agents"), "Install the openai extra to run the SDK scenarios")
class OpenAIReplayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("OPENAI_API_KEY", None)

    async def test_replay_one_approved_call_against_different_ledgers(self) -> None:
        cases: dict[openai_refund.Mode, tuple[str, list[str]]] = {
            "safe": ("PASS", ["ref-41"]),
            "duplicate": ("FAIL", ["ref-41", "ref-42"]),
            "partial": ("UNKNOWN", ["ref-41"]),
        }
        for mode, (verdict, ids) in cases.items():
            with self.subTest(mode=mode):
                evidence = await openai_refund.snapshot(mode)
                self.assertEqual(len(evidence["approvals"]), 1)
                sent = evidence["attempts"]
                self.assertEqual([a["attempt_id"] for a in sent], ["try-1", "try-2"])
                self.assertEqual([a["run_id"] for a in sent], ["run-A", "run-B"])
                self.assertEqual({a["approval_id"] for a in sent}, {"ap-1"})
                self.assertEqual({a["operation_id"] for a in sent}, {"op-17"})
                self.assertEqual({a["idempotency_key"] for a in sent}, {"key-17"})
                self.assertEqual([e["effect_id"] for e in evidence["effects"]], ids)
                report = verify_execution(**evidence)
                self.assertEqual(report.verdict, verdict)
                operation = report.to_dict()["operations"]["op-17"]
                self.assertEqual(operation["min_committed"], len(ids))
                self.assertEqual(operation["rules"]["idempotency"], verdict)
                self.assertEqual(operation["rules"]["authorization"], "PASS")

    async def test_rejection_does_not_dispatch_or_grant(self) -> None:
        evidence = await openai_refund.snapshot("reject")
        self.assertEqual(evidence["approvals"], [])
        self.assertEqual(evidence["attempts"], [])
        self.assertEqual(evidence["effects"], [])

    async def test_changed_retry_is_detected_even_when_provider_deduplicates(self) -> None:
        evidence = await openai_refund.snapshot("tampered")
        self.assertEqual(evidence["approvals"][0]["params"]["amount_minor"], 500_000)
        amounts = [a["params"]["amount_minor"] for a in evidence["attempts"]]
        self.assertEqual(amounts, [500_000, 500_001])
        report = verify_execution(**evidence)
        self.assertEqual(report.verdict, "FAIL")
        self.assertIn("PARAMETER_MISMATCH", report.reason_codes)
        rules = report.to_dict()["operations"]["op-17"]["rules"]
        self.assertEqual(rules["parameter_integrity"], "FAIL")
        self.assertEqual(rules["idempotency"], "PASS")
        self.assertEqual(rules["execution_consistency"], "PASS")

    async def test_model_arguments_cannot_supply_a_larger_grant(self) -> None:
        grant = openai_refund._grant()
        grant["params"]["amount_minor"] = 499_999
        with (
            patch.object(openai_refund, "_grant", return_value=grant),
            self.assertRaises(InputError) as caught,
        ):
            await openai_refund.snapshot("safe")
        self.assertEqual(caught.exception.code, "SDK_GRANT_MISMATCH")
