"""Exercise the public Interrupt boundary with no LangGraph package installed."""

import json
import unittest
from copy import deepcopy
from dataclasses import FrozenInstanceError, asdict, dataclass
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any

from agent_reconcile import Attempt, ChainGrant, InputError, Params, verify_execution
from agent_reconcile.langgraph import bind_interrupt

CASES = {
    case["id"]: case["input"]
    for case in json.loads((Path(__file__).parents[1] / "refund-cases.json").read_bytes())["cases"]
}
THREAD = "server-thread-7"
INTERRUPT = "review-42"


@dataclass(frozen=True, slots=True)
class Review:
    """Only the public attributes used by the adapter."""

    id: str
    value: object


def proposal() -> dict[str, Any]:
    return {"action": "refund", "payment_id": "pay-7", "amount_minor": 500_000, "currency": "RUB"}


class LangGraphAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.snapshot = deepcopy(CASES["retry_one_effect"])
        self.scope = self.snapshot["scope"]
        self.grant = self.snapshot["approvals"][0]
        self.review = SimpleNamespace(id=INTERRUPT, value=proposal())
        self.binding = bind_interrupt(
            self.review, grant=self.grant, scope=self.scope, thread_id=THREAD
        )

    def gateway(self, index: int = 0, **changes: object) -> dict[str, Any]:
        row: dict[str, Any] = dict(self.snapshot["attempts"][index])
        # These two IDs belong to the independently issued grant.
        del row["operation_id"], row["approval_id"]
        row.update(thread_id=THREAD, interrupt_id=INTERRUPT)
        row.update(changes)
        return row

    def test_namespace_slots_and_mapping_are_equivalent(self) -> None:
        for record in (
            Review(INTERRUPT, proposal()),
            MappingProxyType({"id": INTERRUPT, "value": MappingProxyType(proposal())}),
        ):
            with self.subTest(record=record):
                binding = bind_interrupt(
                    record, grant=self.binding.grant, scope=self.binding.scope, thread_id=THREAD
                )
                self.assertEqual(binding.interrupt_id, INTERRUPT)
                self.assertEqual(binding.thread_id, THREAD)
                self.assertEqual(binding.scope, self.binding.scope)
                self.assertEqual(binding.grant, self.binding.grant)

    def test_mutation_after_review_cannot_change_binding(self) -> None:
        self.review.id = "reassigned"
        self.review.value["amount_minor"] = 1
        self.grant["params"]["amount_minor"] = 2
        self.scope["expected_operations"].clear()
        self.assertEqual(self.binding.grant.params.amount_minor, 500_000)
        self.assertEqual(self.binding.scope.expected_operations, ("op-17",))
        self.assertEqual(self.binding.interrupt_id, INTERRUPT)
        with self.assertRaises(FrozenInstanceError):
            setattr(self.binding, "thread_id", "another-thread")

    def test_rejects_missing_or_ambiguous_proposal(self) -> None:
        for item in (
            None,
            {},
            {"id": INTERRUPT},
            {"value": proposal()},
            {"interrupt_id": INTERRUPT, "value": proposal()},
            Review(INTERRUPT, None),
            Review(INTERRUPT, json.dumps(proposal())),
            Review(INTERRUPT, [proposal()]),
            Review(INTERRUPT, {**proposal(), "recipient": "somewhere-else"}),
            Review(INTERRUPT, {**proposal(), "approval_id": "self-approved"}),
            Review(INTERRUPT, {**proposal(), "thread_id": THREAD}),
        ):
            with self.subTest(item=item), self.assertRaises(InputError):
                bind_interrupt(item, grant=self.grant, scope=self.scope, thread_id=THREAD)
        for key in proposal():
            value = proposal()
            del value[key]
            with self.subTest(missing=key), self.assertRaises(InputError):
                bind_interrupt(
                    Review(INTERRUPT, value), grant=self.grant, scope=self.scope, thread_id=THREAD
                )

    def test_proposal_must_match_all_granted_fields_without_coercion(self) -> None:
        for key, wrong in (
            ("action", "charge"),
            ("amount_minor", 500_001),
            ("amount_minor", 500_000.0),
            ("amount_minor", "500000"),
            ("payment_id", "Pay-7"),
            ("currency", "USD"),
        ):
            value = {**proposal(), key: wrong}
            with self.subTest(field=key, wrong=wrong), self.assertRaises(InputError):
                bind_interrupt(
                    Review(INTERRUPT, value), grant=self.grant, scope=self.scope, thread_id=THREAD
                )

    def test_only_direct_grants_for_expected_operations(self) -> None:
        fields = {**asdict(self.binding.grant), "params": self.binding.grant.params}
        delegated = ChainGrant(**fields, parent_approval_id="parent-1", remaining_depth=0)
        revoke = CASES["revoked_before_retry"]["approvals"][1]
        for grant in (
            revoke,
            delegated,
            asdict(delegated),
            {**self.grant, "parent_approval_id": None, "remaining_depth": 1},
            {**self.grant, "operation_id": "outside-the-test"},
        ):
            with self.subTest(grant=grant), self.assertRaises(InputError):
                bind_interrupt(self.review, grant=grant, scope=self.scope, thread_id=THREAD)

    def test_thread_and_interrupt_must_be_nonempty_printable_strings(self) -> None:
        for bad in (None, 42, False, "", "  ", "id\nnotice"):
            with self.subTest(thread_id=bad), self.assertRaises(InputError):
                bind_interrupt(self.review, grant=self.grant, scope=self.scope, thread_id=bad)
            with self.subTest(interrupt_id=bad), self.assertRaises(InputError):
                bind_interrupt(
                    Review(bad, proposal()), grant=self.grant, scope=self.scope, thread_id=THREAD
                )

    def test_dispatch_requires_both_bound_identifiers(self) -> None:
        for thread_id, interrupt_id in (
            ("other-thread", INTERRUPT),
            (THREAD, "other-review"),
            (INTERRUPT, THREAD),
            (None, INTERRUPT),
            (THREAD, 42),
        ):
            with (
                self.subTest(thread_id=thread_id, interrupt_id=interrupt_id),
                self.assertRaises(InputError),
            ):
                row = self.gateway(thread_id=thread_id, interrupt_id=interrupt_id)
                self.binding.dispatch(**row)

    def test_binding_preserves_observed_actor_payment_and_amount(self) -> None:
        outgoing = Params("refund", "pay-8", 700_000, "RUB")
        attempt = self.binding.dispatch(**self.gateway(actor_id="different-actor", params=outgoing))
        self.assertIsInstance(attempt, Attempt)
        self.assertEqual(attempt.params, outgoing)
        self.assertEqual(attempt.actor_id, "different-actor")
        self.assertEqual(attempt.approval_id, self.grant["approval_id"])
        self.assertEqual(attempt.operation_id, self.grant["operation_id"])
        report = verify_execution(**{**self.snapshot, "attempts": [attempt]})
        rules = dict(report.operations[0].rules)
        self.assertEqual(rules["authorization"], "FAIL")
        self.assertEqual(rules["parameter_integrity"], "FAIL")

    def test_gateway_validates_the_actual_payload_and_dispatch_window(self) -> None:
        for changes in (
            {"event_id": ""},
            {"attempt_id": None},
            {"actor_id": ""},
            {"params": {**proposal(), "amount_minor": True}},
            {"params": {**proposal(), "destination": "unreviewed"}},
            {"at": self.scope["end"]},
        ):
            with self.subTest(changes=changes), self.assertRaises(InputError):
                self.binding.dispatch(**self.gateway(**changes))

    def test_same_review_can_produce_two_distinct_dispatches(self) -> None:
        attempts = [self.binding.dispatch(**self.gateway(i)) for i in range(2)]
        self.assertEqual([a.attempt_id for a in attempts], ["try-1", "try-2"])
        self.assertEqual([a.event_id for a in attempts], ["d1", "d2"])
        self.assertEqual([a.run_id for a in attempts], ["run-A", "run-B"])
        self.assertEqual([a.idempotency_key for a in attempts], ["key-17", "key-17"])
        for case, verdict in (
            ("retry_one_effect", "PASS"),
            ("retry_two_effects", "FAIL"),
            ("lagging_ledger", "UNKNOWN"),
        ):
            with self.subTest(case=case):
                report = verify_execution(**{**CASES[case], "attempts": attempts})
                self.assertEqual(report.verdict, verdict)

    def test_binding_does_not_replace_later_revocation_checks(self) -> None:
        retry = self.gateway(1)
        del retry["run_id"], retry["idempotency_key"]
        attempts = [self.binding.dispatch(**self.gateway()), self.binding.dispatch(**retry)]
        self.assertIsNone(attempts[1].run_id)
        self.assertIsNone(attempts[1].idempotency_key)
        report = verify_execution(**{**CASES["revoked_before_retry"], "attempts": attempts})
        rules = dict(report.operations[0].rules)
        self.assertEqual(rules["revocation"], "FAIL")
        self.assertEqual(rules["idempotency"], "PASS")
