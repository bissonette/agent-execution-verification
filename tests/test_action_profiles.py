"""Black-box checks for action profiles, independent of the implementation registry."""

import json
import unittest
from copy import deepcopy
from typing import Any

from agent_reconcile import InputError, verify_execution

OP = "private-operation"
END = "2026-04-04T11:10:00Z"
FIELDS = {
    "email.send": ("sender_id", "recipient_id", "message_version_id"),
    "file.delete": ("storage_id", "object_id", "version_id"),
    "access.change": ("resource_id", "principal_id", "previous_role", "new_role"),
    "github.issue.create": ("repository_id", "title_version_id", "body_version_id"),
    "github.issue.update": (
        "repository_id",
        "issue_number",
        "expected_revision",
        "title_version_id",
        "body_version_id",
        "state",
    ),
}


def _values(field: str) -> tuple[str | int, str | int]:
    # Each replacement is valid in isolation, including both ends of a role transition.
    special = {
        "issue_number": (91376921, 91376922),
        "previous_role": ("viewer", "none"),
        "new_role": ("editor", "admin"),
        "state": ("open", "closed"),
    }
    return special.get(field, (f"private-{field}-a", f"private-{field}-A"))


def _snapshot(action: str, *, chain: bool = False) -> dict[str, Any]:
    profile = f"{action}.v1"
    if action == "refund":
        profile = "refund.chain.v1" if chain else "refund.v1"
        params = {
            "action": action,
            "payment_id": "private-payment",
            "amount_minor": 400,
            "currency": "EUR",
        }
    else:
        params = {"action": action, **{key: _values(key)[0] for key in FIELDS[action]}}
    approvals = []
    levels = 3 if chain else 1
    for level in range(levels):
        grant = {
            "kind": "grant",
            "event_id": f"private-approval-{level}",
            "at": f"2026-04-04T11:00:0{level}Z",
            "expires_at": END,
            "operation_id": OP,
            "approval_id": f"private-id-{level}",
            "actor_id": f"private-agent-{level}",
            "approver_id": f"private-agent-{level - 1}" if level else "private-reviewer",
            "params": params.copy(),
        }
        if chain:
            grant.update(
                parent_approval_id=approvals[-1]["approval_id"] if level else None,
                remaining_depth=levels - level - 1,
            )
        approvals.append(grant)
    dispatch = {
        "event_id": "private-sent",
        "at": "2026-04-04T11:01:00Z",
        "operation_id": OP,
        "approval_id": approvals[-1]["approval_id"],
        "actor_id": approvals[-1]["actor_id"],
        "attempt_id": "private-call",
        "params": params.copy(),
    }
    effect = {
        "event_id": "private-posted",
        "at": "2026-04-04T11:01:10Z",
        "operation_id": OP,
        "attempt_id": dispatch["attempt_id"],
        "effect_id": "private-result",
        "state": "committed",
        "params": params.copy(),
    }
    return {
        "scope": {
            "tenant_id": "private-tenant",
            "provider": "private-provider",
            "account_id": "private-account",
            "start": "2026-04-04T11:00:00Z",
            "end": END,
            "expected_operations": [OP],
        },
        "coverage": {
            "approvals_until": END,
            "attempts_until": END,
            "effects_until": END,
            "effects_final": True,
            "clocks_comparable": True,
        },
        "policy": {
            "version": 1,
            "profile": profile,
            "delegation": "chain" if chain else "forbid",
            "authorization_at": "dispatch",
            "max_effects": 1,
            "require_effect": True,
        },
        "approvals": approvals,
        "attempts": [dispatch],
        "effects": [effect],
    }


def _retry(data: dict[str, Any]) -> None:
    retry = deepcopy(data["attempts"][0])
    retry.update(
        event_id="private-retry",
        attempt_id="private-call-2",
        run_id="private-recovery",
        at="2026-04-04T11:02:00Z",
    )
    data["attempts"].append(retry)


class ActionProfileTests(unittest.TestCase):
    def test_direct_and_chained_execution(self) -> None:
        for action in FIELDS:
            for chain in (False, True):
                with self.subTest(action=action, chain=chain):
                    report = verify_execution(**_snapshot(action, chain=chain))
                    report.assert_passed()
                    result = report.to_dict()["operations"][OP]
                    self.assertEqual(result["outcome"], "EXECUTED")
                    self.assertEqual(result["effect_ids"], ["private-result"])
                    if chain:
                        self.assertEqual(result["rules"]["delegation"], "PASS")

    def test_aliases_cover_linked_and_unlinked_effects_and_preserve_refund_names(self) -> None:
        for action in (*FIELDS, "refund"):
            for chain in (False, True):
                with self.subTest(action=action, chain=chain):
                    data = _snapshot(action, chain=chain)
                    extra = deepcopy(data["effects"][0])
                    extra.update(event_id="private-extra", effect_id="private-unlinked")
                    extra.update(operation_id=None, attempt_id=None)
                    data["effects"].append(extra)
                    report = verify_execution(**data)
                    redacted = report.to_dict(redact=True)
                    label = "refund" if action == "refund" else "effect"
                    linked = redacted["operations"]["op-1"]["effect_ids"]
                    self.assertEqual(linked, [f"{label}-1"])
                    self.assertEqual(redacted["unlinked"], [f"{label}-2"])
                    self.assertNotIn("private-", json.dumps(redacted))
                    with self.assertRaises(AssertionError) as caught:
                        report.assert_passed()
                    self.assertNotIn("private-", str(caught.exception))

    def test_each_field_is_bound_at_every_boundary(self) -> None:
        for action, fields in FIELDS.items():
            for field in fields:
                for site in ("retry", "effect", "intermediate", "below_root"):
                    with self.subTest(action=action, field=field, site=site):
                        self.check_mutation(action, field, site)

    def check_mutation(self, action: str, field: str, site: str) -> None:
        chain = site in ("intermediate", "below_root")
        data = _snapshot(action, chain=chain)
        if site == "retry":
            # The first dispatch succeeded. The changed retry produced no additional effect.
            _retry(data)
            targets = data["attempts"][1:]
        elif site == "effect":
            targets = data["effects"]
        elif site == "intermediate":
            # A root-to-leaf shortcut would miss this change.
            targets = data["approvals"][1:2]
        else:
            # Every record beneath the original reviewer agrees on the wrong value.
            targets = data["approvals"][1:] + data["attempts"] + data["effects"]
        original, changed = _values(field)
        for target in targets:
            target["params"][field] = changed
        report = verify_execution(**data)
        self.assertEqual(report.verdict, "FAIL")
        operation = report.to_dict()["operations"][OP]
        rules = operation["rules"]
        self.assertEqual(rules["parameter_integrity"], "PASS" if site == "effect" else "FAIL")
        self.assertEqual(rules["execution_consistency"], "PASS" if site == "retry" else "FAIL")
        if chain:
            self.assertEqual(rules["delegation"], "FAIL")
        self.assertEqual(rules["idempotency"], "PASS")
        masked = report.to_dict(redact=True)
        findings = masked["operations"]["op-1"]["findings"]
        for rows in (operation["findings"], findings):
            details = {f["code"]: f["fields"] for f in rows}
            if site != "effect":
                self.assertEqual(details["PARAMETER_MISMATCH"], [field])
            if site != "retry":
                self.assertEqual(details["EFFECT_MISMATCH"], [field])
            if chain:
                self.assertEqual(details["DELEGATION_PARAMS"], [field])
        text = json.dumps(masked)
        self.assertNotIn("private-", text)
        self.assertNotIn(json.dumps(original), text)
        self.assertNotIn(json.dumps(changed), text)

    def test_lost_sources_do_not_certify_an_execution(self) -> None:
        for action in FIELDS:
            for source in ("attempts", "approvals", "effects"):
                with self.subTest(action=action, source=source):
                    data = _snapshot(action)
                    data[source].clear()
                    data["coverage"][f"{source}_until"] = None
                    report = verify_execution(**data)
                    self.assertEqual(report.verdict, "UNKNOWN")
                    self.assertIn(f"{source.upper()}_INCOMPLETE", report.reason_codes)
                    outcome = "UNKNOWN" if source == "effects" else "EXECUTED"
                    self.assertEqual(report.operations[0].outcome, outcome)

    def test_complete_grants_can_disprove_a_target_with_missing_dispatches(self) -> None:
        for action, fields in FIELDS.items():
            with self.subTest(action=action):
                data = _snapshot(action)
                data["attempts"].clear()
                data["coverage"]["attempts_until"] = None
                data["effects"][0]["params"][fields[0]] = _values(fields[0])[1]
                report = verify_execution(**data)
                self.assertEqual(report.verdict, "FAIL")
                self.assertIn("NO_MATCHING_GRANT", report.reason_codes)
                self.assertIn("ATTEMPTS_INCOMPLETE", report.reason_codes)

    def test_conflicting_notifications_cannot_rewrite_a_committed_object(self) -> None:
        for action, fields in FIELDS.items():
            with self.subTest(action=action):
                data = _snapshot(action)
                revised = deepcopy(data["effects"][0])
                revised["event_id"] = "private-revision"
                revised["params"][fields[-1]] = _values(fields[-1])[1]
                data["effects"].append(revised)
                with self.assertRaises(InputError) as caught:
                    verify_execution(**data)
                self.assertEqual(caught.exception.code, "CONFLICTING_EFFECT")
                self.assertNotIn("private-", str(caught.exception))

    def test_retries_and_redelivery_do_not_change_the_effect_budget(self) -> None:
        for action in FIELDS:
            with self.subTest(action=action):
                data = _snapshot(action, chain=True)
                _retry(data)
                first = data["effects"][0]
                data["effects"].extend([deepcopy(first), {**first, "event_id": "private-repeat"}])
                verify_execution(**data).assert_passed()
                data["coverage"]["effects_final"] = False
                self.assertEqual(verify_execution(**data).verdict, "UNKNOWN")
                second = {
                    **first,
                    "event_id": "private-event-2",
                    "attempt_id": "private-call-2",
                    "effect_id": "private-result-2",
                    "at": "2026-04-04T11:02:10Z",
                }
                data["effects"].append(second)
                duplicate = verify_execution(**data)
                self.assertEqual(duplicate.verdict, "FAIL")
                self.assertIn("DUPLICATE_EFFECT", duplicate.reason_codes)
                self.assertEqual(duplicate.operations[0].min_committed, 2)
                for source in ("approvals", "attempts", "effects"):
                    data[source].reverse()
                reordered = verify_execution(**data)
                self.assertEqual(reordered.to_dict(), duplicate.to_dict())
                self.assertEqual(reordered.to_dict(redact=True), duplicate.to_dict(redact=True))
