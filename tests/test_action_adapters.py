"""Verify both review boundaries against the same five direct-action snapshots."""

import json
import unittest
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from agent_reconcile import Attempt, InputError, Policy, verify_execution
from agent_reconcile.langgraph import InterruptBinding, bind_interrupt
from agent_reconcile.openai_agents import ToolBinding, bind_tool

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
CHANGES = {
    "email-send": {"recipient_id": "contact-9"},
    "file-delete": {"version_id": "version-8"},
    "access-change": {"new_role": "admin"},
    "issue-create": {"body_version_id": "body-v2"},
    "issue-update": {"issue_number": 53},
}


def _snapshot(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((EXAMPLES / "actions" / f"{name}.json").read_bytes())
    return data


def _tool(arguments: dict[str, Any]) -> SimpleNamespace:
    call = SimpleNamespace(
        type="function_call",
        name="perform_action",
        call_id="call-1",
        arguments=json.dumps(arguments),
    )
    return SimpleNamespace(
        type="tool_approval_item",
        raw_item=call,
        tool_name=call.name,
        call_id=call.call_id,
        arguments=call.arguments,
    )


def _approval(data: dict[str, Any]) -> dict[str, Any]:
    return {"grant": data["approvals"][0], "scope": data["scope"], "policy": data["policy"]}


class ActionAdapterTests(unittest.TestCase):
    def test_bindings_preserve_the_server_profile_and_actual_dispatches(self) -> None:
        context = SimpleNamespace(tool_name="perform_action", tool_call_id="call-1")
        for name, changes in CHANGES.items():
            with self.subTest(example=name):
                data = _snapshot(name)
                review = _approval(data)
                params = review["grant"]["params"]
                args = {k: v for k, v in params.items() if k != "action"}
                tool = bind_tool(_tool(args), tool_name="perform_action", **review)
                item = SimpleNamespace(id="review-1", value=params.copy())
                graph = bind_interrupt(item, thread_id="thread-1", **review)
                # Mutating the caller's policy after approval cannot switch the saved profile.
                data["policy"] = review["policy"].copy()
                review["policy"]["profile"] = "refund.v1"
                for binding in (tool, graph):
                    self.assertEqual(binding.profile, data["policy"]["profile"])

                def dispatch(
                    row: dict[str, Any],
                    tool: ToolBinding = tool,
                    graph: InterruptBinding = graph,
                ) -> Attempt:
                    gateway = {
                        k: v for k, v in row.items() if k not in ("operation_id", "approval_id")
                    }
                    left = tool.dispatch(context, **gateway)
                    right = graph.dispatch(thread_id="thread-1", interrupt_id="review-1", **gateway)
                    self.assertEqual(left, right)
                    timestamp = left.at.isoformat().replace("+00:00", "Z")
                    self.assertEqual({**asdict(left), "at": timestamp}, row)
                    return left

                first, retry = data["attempts"]
                attempts = [dispatch(first), dispatch(retry)]
                data["attempts"] = attempts
                verify_execution(**data).assert_passed()
                # A changed outbound value belongs in evidence, even after a valid review.
                attempts[1] = dispatch({**retry, "params": {**retry["params"], **changes}})
                report = verify_execution(**data)
                self.assertEqual(report.verdict, "FAIL")
                self.assertIn("PARAMETER_MISMATCH", report.reason_codes)

    def test_proposal_cannot_replace_protected_fields_or_select_an_action(self) -> None:
        for name, changes in CHANGES.items():
            with self.subTest(example=name):
                review = _approval(_snapshot(name))
                params = review["grant"]["params"]
                args = {k: v for k, v in params.items() if k != "action"}
                # Tool arguments must omit action, even when it matches the grant.
                for proposal in ({**args, **changes}, params):
                    with self.assertRaises(InputError):
                        bind_tool(_tool(proposal), tool_name="perform_action", **review)
                # Graph interrupts carry the action explicitly under the server's profile.
                for value in ({**params, **changes}, {**params, "action": "refund"}):
                    with self.assertRaises(InputError):
                        item = SimpleNamespace(id="review-1", value=value)
                        bind_interrupt(item, thread_id="thread-1", **review)

    def test_policy_paths_wrong_profiles_and_delegation_are_rejected(self) -> None:
        direct = _approval(_snapshot("email-send"))
        chain = _approval(json.loads((EXAMPLES / "delegated-refund.json").read_bytes()))
        path = EXAMPLES / "security.yaml"
        invalid = [{**direct, "policy": value} for value in (str(path), path, Policy())]
        with patch.object(Path, "open") as opened:
            for review in [*invalid, chain]:
                params = review["grant"]["params"]
                args = {k: v for k, v in params.items() if k != "action"}
                item = SimpleNamespace(id="review-1", value=params.copy())
                policy = review["policy"]
                with self.subTest(policy=policy, sdk="openai"), self.assertRaises(InputError):
                    bind_tool(_tool(args), tool_name="perform_action", **review)
                with self.subTest(policy=policy, sdk="graph"), self.assertRaises(InputError):
                    bind_interrupt(item, thread_id="thread-1", **review)
            opened.assert_not_called()
