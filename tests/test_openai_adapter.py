"""Verify the boundary without making the SDK a core runtime dependency."""

import json
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from agent_reconcile import InputError, Params, verify_execution
from agent_reconcile.openai_agents import bind_refund

CASES = json.loads((Path(__file__).parents[1] / "refund-cases.json").read_bytes())["cases"]


def interruption(**changes: object) -> SimpleNamespace:
    arguments = {"payment_id": "pay-7", "amount_minor": 500_000, "currency": "RUB"}
    raw: dict[str, Any] = {
        "type": "function_call",
        "name": "issue_refund",
        "call_id": "sdk-call",
        "arguments": json.dumps(arguments),
    }
    raw.update(changes)
    return SimpleNamespace(
        type="tool_approval_item", raw_item=SimpleNamespace(**raw),
        tool_name=raw["name"], tool_namespace=None,
        call_id=raw["call_id"], arguments=raw["arguments"],
    )


class RefundBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.snapshot = deepcopy(CASES[0]["input"])
        self.grant = self.snapshot["approvals"][0]
        self.scope = self.snapshot["scope"]
        self.context = SimpleNamespace(
            tool_name="issue_refund", tool_call_id="sdk-call", tool_namespace=None
        )
        self.binding = bind_refund(interruption(), grant=self.grant, scope=self.scope)

    def test_replay_does_not_merge_two_dispatches(self) -> None:
        attempts = []
        for original in self.snapshot["attempts"]:
            gateway = dict(original)
            gateway.pop("operation_id")
            gateway.pop("approval_id")
            attempts.append(self.binding.dispatch(self.context, **gateway))
        self.snapshot["attempts"] = attempts
        self.assertNotEqual(attempts[0].attempt_id, attempts[1].attempt_id)
        verify_execution(**self.snapshot).assert_passed()
        self.snapshot["effects"] = CASES[1]["input"]["effects"]
        self.assertIn("DUPLICATE_EFFECT", verify_execution(**self.snapshot).reason_codes)

    def test_actor_and_payload_come_from_gateway_not_from_grant(self) -> None:
        attempt = self.binding.dispatch(
            self.context, event_id="e", attempt_id="try-1",
            at="2026-01-15T12:01:00Z", actor_id="different-actor",
            params=Params("refund", "pay-7", 700_000, "RUB"),
        )
        self.snapshot["attempts"] = [attempt]
        report = verify_execution(**self.snapshot)
        self.assertIn("ACTOR_MISMATCH", report.reason_codes)
        self.assertIn("PARAMETER_MISMATCH", report.reason_codes)

    def test_binding_does_not_retain_mutable_input(self) -> None:
        self.grant["params"]["amount_minor"] = 1
        self.scope["expected_operations"].clear()
        self.assertEqual(self.binding.grant.params.amount_minor, 500_000)
        self.assertEqual(self.binding.scope.expected_operations, ("op-17",))

    def test_reject_ambiguous_or_different_tool(self) -> None:
        for updates in (
            {"name": "wire"}, {"type": "mcp_call"}, {"namespace": "other"},
            {"call_id": ""}, {"call_id": None}, {"arguments": "not-json"},
            {"arguments": '{"payment_id":"p","amount_minor":1,"amount_minor":2,"currency":"RUB"}'},
            {"arguments": '{"payment_id":"pay-7","amount_minor":true,"currency":"RUB"}'},
            {"arguments": '{"payment_id":"pay-7","amount_minor":1,"currency":"RUB","actor":"a"}'},
        ):
            with self.subTest(updates=updates), self.assertRaises(InputError):
                bind_refund(interruption(**updates), grant=self.grant, scope=self.scope)

    def test_refuse_new_values_and_unknown_operations(self) -> None:
        self.grant["params"]["payment_id"] = "SECRET"
        with self.assertRaises(InputError) as caught:
            bind_refund(interruption(), grant=self.grant, scope=self.scope)
        self.assertEqual(caught.exception.code, "SDK_GRANT_MISMATCH")
        self.assertNotIn("SECRET", str(caught.exception))
        self.grant["operation_id"] = "op-99"
        with self.assertRaises(InputError) as caught:
            bind_refund(interruption(), grant=self.grant, scope=self.scope)
        self.assertEqual(caught.exception.code, "GRANT_SCOPE_MISMATCH")

    def test_reject_context_from_another_call(self) -> None:
        for attr in ("tool_name", "tool_namespace", "tool_call_id"):
            ctx = deepcopy(self.context)
            setattr(ctx, attr, "other")
            with self.subTest(attr=attr), self.assertRaises(InputError) as caught:
                self.binding.dispatch(
                    ctx, event_id="e", attempt_id="try-1", at="2026-01-15T12:01:00Z",
                    actor_id="support-1", params=self.binding.grant.params,
                )
            self.assertEqual(caught.exception.code, "SDK_CALL_MISMATCH")

    def test_sdk_wrapper_cannot_override_raw_call(self) -> None:
        item = interruption()
        item.raw_item.call_id = "other"
        with self.assertRaises(InputError):
            bind_refund(item, grant=self.grant, scope=self.scope)
