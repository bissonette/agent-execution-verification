"""Functional checks for chain grants, independent of the direct-profile fixtures."""

import json
import unittest
from copy import deepcopy
from datetime import datetime
from itertools import permutations
from typing import Any

from agent_reconcile import ChainGrant, InputError, Params, verify_execution

OP = "private-request"
PARAMS = {
    "action": "refund",
    "payment_id": "private-payment",
    "amount_minor": 3456,
    "currency": "EUR",
}


def _at(second: int) -> str:
    return f"2026-05-10T09:00:{second:02d}Z"


def _chain(edges: int = 2) -> dict[str, Any]:
    """One dispatch at :30, followed by one confirmed refund at :40."""
    grants = [
        {
            "kind": "grant",
            "event_id": f"private-grant-{i}",
            "at": _at(i + 1),
            "expires_at": _at(50),
            "operation_id": OP,
            "approval_id": f"private-id-{i}",
            "parent_approval_id": f"private-id-{i - 1}" if i else None,
            "approver_id": f"private-actor-{i - 1}" if i else "private-reviewer",
            "actor_id": f"private-actor-{i}",
            "remaining_depth": max(0, min(edges, 8) - i),
            "params": PARAMS.copy(),
        }
        for i in range(edges + 1)
    ]
    dispatch = {
        "event_id": "private-sent",
        "at": _at(30),
        "operation_id": OP,
        "approval_id": grants[-1]["approval_id"],
        "actor_id": grants[-1]["actor_id"],
        "attempt_id": "private-attempt",
        "params": PARAMS.copy(),
    }
    refund = {
        "event_id": "private-commit",
        "at": _at(40),
        "operation_id": OP,
        "attempt_id": dispatch["attempt_id"],
        "effect_id": "private-refund",
        "state": "committed",
        "params": PARAMS.copy(),
    }
    return {
        "approvals": grants,
        "attempts": [dispatch],
        "effects": [refund],
        "scope": {
            "tenant_id": "private-tenant",
            "provider": "private-provider",
            "account_id": "private-account",
            "start": _at(0),
            "end": _at(59),
            "expected_operations": [OP],
        },
        "coverage": {
            "approvals_until": _at(59),
            "attempts_until": _at(59),
            "effects_until": _at(59),
            "effects_final": True,
            "clocks_comparable": True,
        },
        "policy": {
            "version": 1,
            "profile": "refund.chain.v1",
            "authorization_at": "dispatch",
            "delegation": "chain",
            "max_effects": 1,
            "require_effect": True,
        },
    }


def _revoke(position: int, second: int) -> dict[str, str]:
    return {
        "kind": "revoke",
        "at": _at(second),
        "event_id": f"private-revoke-{position}",
        "operation_id": OP,
        "approval_id": f"private-id-{position}",
    }


def _sibling(snapshot: dict[str, Any]) -> dict[str, Any]:
    """A second, initially unused, grant to the same actor on a parallel path."""
    sibling = deepcopy(snapshot["approvals"][-1])
    sibling.update(event_id="private-branch", approval_id="private-sibling")
    snapshot["approvals"].append(sibling)
    return sibling


class ChainSchemaTests(unittest.TestCase):
    def test_typed_grant_cannot_silently_lose_parent_fields(self) -> None:
        data = _chain()
        original = verify_execution(**data).to_dict()
        for i, row in enumerate(data["approvals"]):
            fields = dict(row)
            for key in ("at", "expires_at"):
                fields[key] = datetime.fromisoformat(row[key])
            fields["params"] = Params(**row["params"])
            data["approvals"][i] = ChainGrant(**fields)
        self.assertEqual(verify_execution(**data).to_dict(), original)
        data["policy"].update(profile="refund.v1", delegation="forbid")
        with self.assertRaises(InputError):
            verify_execution(**data)


class DelegationTests(unittest.TestCase):
    def check(
        self,
        data: dict[str, Any],
        verdict: str,
        *,
        code: str | None = None,
        operation: str = OP,
        **rules: str,
    ) -> None:
        report = verify_execution(**data)
        self.assertEqual(report.verdict, verdict, report.reason_codes)
        result = report.to_dict()["operations"][operation]
        for name, status in rules.items():
            self.assertEqual(result["rules"][name], status, name)
        if code is not None:
            self.assertIn(code, {finding["code"] for finding in result["findings"]})

    def test_valid_paths_including_eight_hops(self) -> None:
        for edges in (1, 2, 8):
            with self.subTest(edges=edges):
                self.check(_chain(edges), "PASS", delegation="PASS", authorization="PASS")

    def test_existing_grant_cannot_be_reparented_by_a_later_event(self) -> None:
        data = _chain()
        replacement = deepcopy(data["approvals"][-1])
        replacement.update(event_id="revision", parent_approval_id="private-id-0")
        data["approvals"].append(replacement)
        with self.assertRaises(InputError) as caught:
            verify_execution(**data)
        self.assertEqual(caught.exception.code, "CONFLICTING_GRANT")

    def test_equal_windows_and_strictly_smaller_budgets_are_valid(self) -> None:
        data = _chain()
        for row, depth in zip(data["approvals"], (8, 3, 0), strict=True):
            row.update(at=_at(1), remaining_depth=depth)
        self.check(data, "PASS", delegation="PASS")

    def test_excessive_depth_and_non_decreasing_budgets(self) -> None:
        self.check(_chain(9), "FAIL", delegation="FAIL", code="DELEGATION_DEPTH")
        for depth in (1, 2):
            with self.subTest(depth=depth):
                data = _chain()
                data["approvals"][-1]["remaining_depth"] = depth
                self.check(data, "FAIL", delegation="FAIL", code="DELEGATION_DEPTH")

    def test_cycle_in_grant_ids(self) -> None:
        for position in (0, 2):
            with self.subTest(position=position):
                data = _chain()
                root = data["approvals"][0]
                target = data["approvals"][position]
                root["parent_approval_id"] = target["approval_id"]
                root["approver_id"] = target["actor_id"]
                self.check(data, "FAIL", delegation="FAIL", code="DELEGATION_CYCLE")

    def test_actor_must_not_reappear_on_a_path(self) -> None:
        data = _chain()
        actor = data["approvals"][0]["actor_id"]
        data["approvals"][-1]["actor_id"] = actor
        data["attempts"][0]["actor_id"] = actor
        self.check(data, "FAIL", delegation="FAIL", code="DELEGATION_CYCLE")

    def test_invalid_unused_grants_still_fail_without_comparable_clocks(self) -> None:
        for patch, code in (
            ({"approver_id": "impostor"}, "DELEGATION_ISSUER"),
            ({"at": _at(1)}, "DELEGATION_WINDOW"),
            ({"expires_at": _at(51)}, "DELEGATION_WINDOW"),
            ({"remaining_depth": 1}, "DELEGATION_DEPTH"),
            ({"params": {**PARAMS, "amount_minor": 3455}}, "DELEGATION_PARAMS"),
        ):
            with self.subTest(patch=patch):
                data = _chain()
                _sibling(data).update(patch)
                data["coverage"]["clocks_comparable"] = False
                self.check(data, "FAIL", delegation="FAIL", code=code)

    def test_issuance_is_checked_even_if_no_dispatch_was_made(self) -> None:
        data = _chain()
        data.update(attempts=[], effects=[])
        data["policy"]["require_effect"] = False
        data["coverage"]["clocks_comparable"] = False
        data["approvals"][-1]["approver_id"] = "impostor"
        self.check(data, "FAIL", delegation="FAIL", code="DELEGATION_ISSUER")

    def test_child_cannot_move_to_another_operation(self) -> None:
        data = _chain()
        _sibling(data)["operation_id"] = "other"
        data["scope"]["expected_operations"].append("other")
        data["policy"]["require_effect"] = False
        self.check(data, "FAIL", operation="other", delegation="FAIL", code="DELEGATION_SCOPE")

    def test_matching_leaf_cannot_conceal_a_parameter_change_from_the_root(self) -> None:
        for key, value in (("amount_minor", 3457), ("payment_id", "other"), ("currency", "USD")):
            with self.subTest(key=key):
                data = _chain()
                for row in data["approvals"][1:] + data["attempts"] + data["effects"]:
                    row["params"][key] = value
                self.check(
                    data,
                    "FAIL",
                    code="DELEGATION_PARAMS",
                    delegation="FAIL",
                    parameter_integrity="FAIL",
                    execution_consistency="FAIL",
                )

    def test_missing_ancestor_depends_on_approval_coverage(self) -> None:
        for until, expected in ((_at(59), "FAIL"), (None, "UNKNOWN")):
            with self.subTest(until=until):
                data = _chain()
                data["approvals"].pop(0)
                data["coverage"]["approvals_until"] = until
                self.check(data, expected, delegation=expected, code="UNRESOLVED_PARENT")

    def test_known_revocation_of_missing_parent_still_blocks_issuance(self) -> None:
        data = _chain()
        data["approvals"][0] = _revoke(0, 2)
        data["coverage"].update(approvals_until=None, clocks_comparable=False)
        self.check(data, "FAIL", delegation="FAIL", code="DELEGATION_REVOKED")

    def test_partial_history_cannot_hide_a_known_actor_mismatch(self) -> None:
        data = _chain()
        data["approvals"].pop(0)
        data["coverage"].update(approvals_until=None, clocks_comparable=False)
        data["attempts"][0]["actor_id"] = "impostor"
        self.check(data, "FAIL", delegation="FAIL", authorization="FAIL", code="ACTOR_MISMATCH")

    def test_revocation_at_grandchild_issuance_uses_only_the_approval_clock(self) -> None:
        data = _chain()
        data["approvals"].append(_revoke(0, 3))
        data["coverage"]["clocks_comparable"] = False
        self.check(data, "FAIL", delegation="FAIL", code="DELEGATION_REVOKED")

    def test_revocation_at_dispatch_applies_to_every_ancestor(self) -> None:
        for index in (0, 1):
            with self.subTest(index=index):
                data = _chain()
                data["approvals"].append(_revoke(index, 30))
                self.check(data, "FAIL", revocation="FAIL", delegation="FAIL", code="GRANT_REVOKED")

    def test_revocation_after_dispatch_but_before_commit_is_valid(self) -> None:
        data = _chain()
        data["approvals"].append(_revoke(0, 31))
        self.check(data, "PASS", revocation="PASS", delegation="PASS")

    def test_revocation_between_dispatches_blocks_even_a_deduplicated_retry(self) -> None:
        data = _chain()
        data["approvals"].append(_revoke(0, 31))
        retry = deepcopy(data["attempts"][0])
        retry.update(event_id="retry", attempt_id="send-2", at=_at(35))
        data["attempts"].insert(0, retry)
        self.check(
            data,
            "FAIL",
            revocation="FAIL",
            delegation="FAIL",
            idempotency="PASS",
            code="GRANT_REVOKED",
        )

    def test_revoking_one_sibling_does_not_revoke_the_other(self) -> None:
        data = _chain()
        sibling = _sibling(data)
        revoke = {**_revoke(2, 20), "approval_id": sibling["approval_id"]}
        data["approvals"].append(revoke)
        self.check(data, "PASS", revocation="PASS", delegation="PASS")

    def test_uncertain_dispatch_order_is_not_a_proven_revocation(self) -> None:
        data = _chain()
        data["approvals"].append(_revoke(0, 29))
        data["coverage"]["clocks_comparable"] = False
        self.check(
            data, "UNKNOWN", delegation="UNKNOWN", revocation="UNKNOWN", expiration="UNKNOWN"
        )

    def test_narrower_validity_can_end_between_dispatch_and_commit(self) -> None:
        data = _chain()
        data["approvals"][1].update(at=_at(10), expires_at=_at(45))
        data["approvals"][2].update(at=_at(30), expires_at=_at(31))
        self.check(data, "PASS", delegation="PASS", expiration="PASS")

    def test_ancestor_expiry_at_dispatch_even_if_leaf_remains_valid(self) -> None:
        data = _chain()
        data["approvals"][0]["expires_at"] = _at(30)
        self.check(data, "FAIL", delegation="FAIL", expiration="FAIL", code="GRANT_EXPIRED")

    def test_parallel_branches_share_one_refund_limit(self) -> None:
        data = _chain()
        sibling = _sibling(data)
        # Reusing an actor across two paths is legitimate.
        self.check(data, "PASS", delegation="PASS")
        attempt = deepcopy(data["attempts"][0])
        attempt.update(event_id="send-2", approval_id=sibling["approval_id"], attempt_id="try-2")
        data["attempts"].append(attempt)
        effect = deepcopy(data["effects"][0])
        effect.update(event_id="commit-2", effect_id="refund-2", attempt_id="try-2")
        data["effects"].append(effect)
        self.check(data, "FAIL", delegation="PASS", idempotency="FAIL", code="DUPLICATE_EFFECT")

    def test_evidence_is_redacted_and_stable_across_all_decision_orders(self) -> None:
        data = _chain()
        data["approvals"].append(_revoke(0, 29))
        report = verify_execution(**data)
        full = report.to_dict()
        redacted = report.to_dict(redact=True)
        self.assertNotIn("private-", json.dumps(redacted))
        findings = full["operations"][OP]["findings"]
        evidence = {ref for item in findings for ref in item["evidence"]}
        self.assertIn("approvals:private-revoke-0", evidence)
        self.assertIn("attempts:private-sent", evidence)
        for order in permutations(data["approvals"]):
            reordered = verify_execution(**{**data, "approvals": order})
            self.assertEqual(reordered.to_dict(), full)
            self.assertEqual(reordered.to_dict(redact=True), redacted)
