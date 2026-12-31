"""Delegation is an explicit policy and record format, never an inferred upgrade."""

import json
import unittest
from dataclasses import asdict, dataclass, fields, replace
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from agent_reconcile import ChainGrant, Grant, InputError, Params, Policy, Revoke, Scope
from agent_reconcile.inputs import _approval, load_policy, parse_evidence
from agent_reconcile.models import MAX_DELEGATION_DEPTH, Evidence
from agent_reconcile.openai_agents import bind_refund

START = datetime(2026, 1, 15, 12, tzinfo=UTC)
SCOPE = Scope("shop", "provider", "account", START, START + timedelta(hours=1), ("op",))
_BASE: dict[str, Any] = {
    "event_id": "e1",
    "at": START,
    "operation_id": "op",
    "approval_id": "root",
    "approver_id": "human",
    "actor_id": "supervisor",
    "expires_at": SCOPE.end,
    "params": Params("refund", "payment", 500, "USD"),
}
DIRECT = Grant(**_BASE)
CHAIN = Policy(profile="refund.chain.v1", delegation="chain")
ROOT = ChainGrant(**_BASE, parent_approval_id=None, remaining_depth=MAX_DELEGATION_DEPTH)
CHILD = replace(
    ROOT,
    event_id="e2",
    approval_id="child",
    parent_approval_id="root",
    approver_id="supervisor",
    actor_id="worker",
    remaining_depth=0,
)
REVOKE = Revoke("r1", START + timedelta(minutes=5), "op", "root")


def _parse(*rows: object, policy: object = CHAIN) -> Evidence:
    return parse_evidence(
        scope=SCOPE, coverage={}, policy=policy, approvals=rows, attempts=[], effects=[]
    )


class ChainContractTests(unittest.TestCase):
    def test_round_trip_typed_and_serialized_evidence(self) -> None:
        evidence = _parse(ROOT, asdict(CHILD), REVOKE)
        self.assertEqual(evidence.approvals, (ROOT, CHILD, REVOKE))
        self.assertEqual(evidence.policy, CHAIN)
        self.assertEqual(parse_evidence(**asdict(evidence)), evidence)
        self.assertEqual(_parse(DIRECT, policy=Policy()).approvals, (DIRECT,))
        self.assertEqual(MAX_DELEGATION_DEPTH, 8)
        chain_fields = {f.name for f in fields(ChainGrant) if f.kw_only}
        self.assertEqual(chain_fields, {"parent_approval_id", "remaining_depth"})

    def test_each_grant_must_match_the_selected_profile(self) -> None:
        for record in (DIRECT, asdict(DIRECT)):
            with self.subTest(record=record), self.assertRaises(InputError):
                _parse(ROOT, record)
        for record in (ROOT, asdict(ROOT)):
            with self.subTest(record=record), self.assertRaises(InputError):
                _parse(DIRECT, record, policy=Policy())
            with self.assertRaises(InputError):
                _approval(record, "grant", SCOPE)

    def test_explicit_parent_and_depth_are_required_even_on_root(self) -> None:
        for name in ("remaining_depth", "parent_approval_id"):
            row = asdict(ROOT)
            del row[name]
            with self.subTest(field=name), self.assertRaisesRegex(InputError, name):
                _parse(row)

    def test_rejects_unknown_fields_and_chain_fields_on_revocations(self) -> None:
        @dataclass(frozen=True)
        class ExtendedChainGrant(ChainGrant):
            allow_changes: bool = True

        for bad in (
            {**asdict(ROOT), "allow_changes": True},
            ExtendedChainGrant(**_BASE, parent_approval_id=None, remaining_depth=0),
            {**asdict(REVOKE), "parent_approval_id": None},
            {**asdict(REVOKE), "remaining_depth": 0},
        ):
            with self.subTest(record=bad), self.assertRaises(InputError):
                _parse(bad)

    def test_typed_and_mapping_depth_must_be_a_bounded_integer(self) -> None:
        for bad in (-1, 9, True, False, 2.0, "2", None, []):
            row: dict[str, Any] = {**asdict(ROOT), "remaining_depth": bad}
            for record in (row, ChainGrant(**row)):
                with self.subTest(depth=bad), self.assertRaisesRegex(InputError, "remaining_depth"):
                    _parse(record)
        for depth in range(MAX_DELEGATION_DEPTH + 1):
            grant = replace(ROOT, remaining_depth=depth)
            self.assertEqual(_parse(grant).approvals, (grant,))

    def test_typed_and_mapping_parent_is_null_or_valid_identifier(self) -> None:
        for bad in ("", "  ", "\n", False, 2, ["root"]):
            row: dict[str, Any] = {**asdict(CHILD), "parent_approval_id": bad}
            for record in (row, ChainGrant(**row)):
                with (
                    self.subTest(parent=bad),
                    self.assertRaisesRegex(InputError, "parent_approval_id"),
                ):
                    _parse(record)
        with self.assertRaisesRegex(InputError, "expires_at"):
            _parse(replace(CHILD, expires_at=START))

    def test_sdk_remains_direct_only(self) -> None:
        arguments = json.dumps({"payment_id": "payment", "amount_minor": 500, "currency": "USD"})
        raw = {
            "type": "function_call",
            "call_id": "call",
            "name": "issue_refund",
            "arguments": arguments,
        }
        interruption = {
            "type": "tool_approval_item",
            "call_id": "call",
            "tool_name": "issue_refund",
            "arguments": arguments,
            "raw_item": raw,
        }
        bound = bind_refund(interruption, grant=DIRECT, scope=SCOPE)
        self.assertEqual(bound.grant, DIRECT)
        for grant in (ROOT, asdict(ROOT)):
            with self.assertRaises(InputError) as caught:
                bind_refund(interruption, grant=grant, scope=SCOPE)
            self.assertEqual(caught.exception.code, "INVALID_INPUT")


class ChainPolicyTests(unittest.TestCase):
    def test_policy_requires_matching_profile_and_delegation(self) -> None:
        for key, bad in (
            ("profile", "refund.v1"),
            ("profile", "refund.chain.v2"),
            ("delegation", "forbid"),
            ("delegation", "delegate"),
            ("version", True),
            ("authorization_at", "commit"),
            ("max_effects", 2),
        ):
            row: dict[str, Any] = {**asdict(CHAIN), key: bad}
            for source in (row, Policy(**row)):
                with self.subTest(field=key, bad=bad), self.assertRaises(InputError) as caught:
                    load_policy(source)
                self.assertEqual(caught.exception.code, "UNSUPPORTED_POLICY")
        self.assertEqual(load_policy(Policy()), Policy())

    def test_json_policy_preserves_chain_and_optional_completion(self) -> None:
        policy = replace(CHAIN, require_effect=False)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "policy.json"
            path.write_text(json.dumps(asdict(policy)), encoding="utf-8")
            self.assertEqual(_parse(ROOT, policy=path).policy, policy)

    @unittest.skipIf(find_spec("yaml") is None, "optional PyYAML extra is unavailable")
    def test_yaml_policy_must_also_opt_in_explicitly(self) -> None:
        text = (
            "version: 1\nprofile: refund.chain.v1\nauthorization_at: dispatch\n"
            "delegation: chain\nmax_effects: 1\nrequire_effect: true\n"
        )
        with TemporaryDirectory() as directory:
            path = Path(directory) / "policy.yaml"
            path.write_text(text, encoding="utf-8")
            self.assertEqual(_parse(ROOT, CHILD, policy=path).policy, CHAIN)
            invalid = text.replace("delegation: chain", "delegation: forbid")
            path.write_text(invalid, encoding="utf-8")
            with self.assertRaises(InputError):
                _parse(ROOT, CHILD, policy=path)
