"""Regression cases for evidence that arrives, disappears or conflicts across reads."""

import json
import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any

from agent_reconcile import InputError, Report
from agent_reconcile.history import verify_refund_history
from agent_reconcile.inputs import parse_evidence

DATA = Path(__file__).resolve().parents[1] / "examples" / "refunds"
PROVIDERS = ("stripe", "yookassa")
Record = dict[str, Any]


def _case(provider: str, *names: str) -> tuple[Record, Record]:
    root = DATA / provider
    snapshot = json.loads((root / "snapshot.json").read_bytes())
    context = snapshot.pop("provider_context")
    coverage = {key: snapshot["coverage"].pop(key) for key in ("effects_until", "effects_final")}
    reads = [
        {
            "observed_at": f"2026-01-15T12:{minute:02d}:00Z",
            "coverage": coverage.copy(),
            "links": deepcopy(context["links"]),
            "ledger": json.loads((root / f"{name}.json").read_bytes()),
        }
        for minute, name in enumerate(names, 11)
    ]
    return {"mode": context["mode"], "reads": reads}, snapshot


def _retry(read: Record) -> Record:
    ledger = read["ledger"]
    key = "data" if ledger["provider"] == "stripe" else "items"
    row: Record = ledger["pages"][0]["response"][key][0]
    return row


class RefundHistoryEdges(unittest.TestCase):
    def rejected(self, history: Any, snapshot: Record) -> None:
        original = deepcopy((history, snapshot))
        with self.assertRaises(InputError) as caught:
            verify_refund_history(history, **snapshot)
        self.assertEqual((history, snapshot), original)
        for token in ("private", "acct_ExampleShop", "re_First", "re_Retry", "op-17", "try-1"):
            self.assertNotIn(token, str(caught.exception))

    def test_strict_history_and_read_envelopes(self) -> None:
        history, snapshot = _case("stripe", "safe")
        read = history["reads"][0]
        for invalid in (
            None, [], {}, {"reads": [read]}, {"mode": "test"},
            {**history, "mode": True}, {**history, "mode": "private-mode"},
            {**history, "private-key": []},
        ):
            with self.subTest(kind=type(invalid)):
                self.rejected(invalid, snapshot)
        for reads in (None, {}, [], "private", [None], [1], [read, {}]):
            with self.subTest(kind=type(reads)):
                self.rejected({**history, "reads": reads}, snapshot)
        for key in ("observed_at", "ledger", "coverage"):
            incomplete = {k: v for k, v in read.items() if k != key}
            self.rejected({**history, "reads": [incomplete]}, snapshot)
        for key, value in (
            ("ledger", "private.json"), ("ledger", []), ("links", None), ("links", {}),
            ("links", [False]), ("links", [read["links"][0]] * 2), ("coverage", []),
            ("coverage", None), ("coverage", {"effects_final": 1}),
            ("coverage", {"effects_until": 0}), ("private-key", "private-value"),
        ):
            with self.subTest(field=key, kind=type(value)):
                self.rejected({**history, "reads": [{**read, key: value}]}, snapshot)

    def test_coverage_cannot_move_between_sources(self) -> None:
        history, snapshot = _case("stripe", "safe")
        for key, value in (("effects_until", None), ("effects_final", False)):
            changed = {**snapshot, "coverage": {**snapshot["coverage"], key: value}}
            self.rejected(history, changed)
        for key, value in snapshot["coverage"].items():
            changed = deepcopy(history)
            changed["reads"][0]["coverage"][key] = value
            self.rejected(changed, snapshot)
        no_gateway = verify_refund_history(history, **{**snapshot, "coverage": {}})
        self.assertEqual(no_gateway.verdict, "UNKNOWN")
        history["reads"][0]["coverage"] = {}
        self.assertEqual(verify_refund_history(history, **snapshot).verdict, "UNKNOWN")

    def test_typed_one_shot_gateway_records_are_available_for_every_read(self) -> None:
        history, snapshot = _case("stripe", "safe", "safe")
        typed = parse_evidence(**snapshot, effects=[])
        result = verify_refund_history(
            history,
            scope=typed.scope,
            policy=typed.policy,
            coverage=typed.coverage,
            approvals=iter(typed.approvals),
            attempts=iter(typed.attempts),
        )
        self.assertEqual([s.verdict for s in result.steps], ["PASS", "PASS"])
        for coverage in (
            replace(typed.coverage, effects_final=True),
            replace(typed.coverage, effects_until=typed.scope.end),
        ):
            self.rejected(history, {**snapshot, "coverage": coverage})

    def test_read_time_order_is_checked_as_utc_instants(self) -> None:
        history, snapshot = _case("stripe", "safe", "safe")
        first, second = history["reads"]
        first["observed_at"] = snapshot["scope"]["end"]
        second["observed_at"] = "2026-01-15T12:10:00.000001+00:00"
        self.assertEqual(verify_refund_history(history, **snapshot).verdict, "PASS")
        for timestamp in (
            None, 1, True, "private", "2026-01-15T12:10:00", "2026-01-15T15:10:00+03:00",
            "2026-01-15T12:09:59.999999Z", "2026-01-15T12:10:00.0000001Z",
        ):
            with self.subTest(timestamp=timestamp):
                self.rejected({**history, "reads": [{**first, "observed_at": timestamp}]}, snapshot)
        future = {**first, "coverage": {"effects_until": second["observed_at"]}}
        self.rejected({**history, "reads": [future, second]}, snapshot)
        self.rejected({**history, "reads": [second, first]}, snapshot)
        second["observed_at"] = "2026-01-15T12:10:00.000000+00:00"
        self.rejected(history, snapshot)

    def test_scope_and_mode_apply_to_every_read(self) -> None:
        history, snapshot = _case("stripe", "safe", "safe")
        self.rejected({**history, "mode": "live"}, snapshot)
        fields = (("account_id", "private-shop"), ("mode", "live"), ("provider", "yookassa"))
        for key, value in fields:
            changed = deepcopy(history)
            changed["reads"][1]["ledger"][key] = value
            self.rejected(changed, snapshot)
        self.rejected(history, {**snapshot, "policy": "private.yaml"})
        policy = {**snapshot["policy"], "profile": "email.send.v1"}
        self.rejected(history, {**snapshot, "policy": policy})

    def test_missing_refund_does_not_suspend_binding_conflict_checks(self) -> None:
        for provider in PROVIDERS:
            for field in ("attempt_id", "operation_id"):
                with self.subTest(provider=provider, field=field):
                    history, snapshot = _case(provider, "truncated", "truncated", "truncated")
                    first, middle, last = history["reads"]
                    missing = first["links"][0]
                    self.assertNotEqual(missing["refund_id"], _retry(first)["id"])
                    del middle["links"]
                    last["links"][0][field] = "private-replacement"
                    self.rejected(history, snapshot)
                    # A missing pointer can be filled, but cannot erase a known one.
                    middle["links"] = deepcopy(first["links"])
                    middle["links"][0]["attempt_id"] = None
                    self.rejected(history, snapshot)

    def test_a_dispatch_cannot_belong_to_two_operations_even_without_its_receipt(self) -> None:
        history, snapshot = _case("stripe", "truncated", "truncated")
        first, second = history["reads"]
        second["links"][0]["operation_id"] = "private-operation"
        # Test the gateway binding independently of earlier journal entries.
        self.rejected({**history, "reads": [second]}, snapshot)
        # Even a dispatch absent from the gateway log cannot change owners.
        first["links"][0]["attempt_id"] = "private-unseen-dispatch"
        second["links"][0].update(
            refund_id="re_private_other", attempt_id="private-unseen-dispatch"
        )
        self.rejected(history, snapshot)

    def test_one_id_cannot_be_repriced_retargeted_or_recreated(self) -> None:
        changes = {
            "stripe": {
                "amount": 5001, "currency": "eur", "charge": "ch_private", "created": 1768478523,
            },
            "yookassa": {
                "amount": {"value": "5000.01", "currency": "RUB"},
                "payment_id": "private-other", "created_at": "2026-01-15T12:02:03Z",
            },
        }
        for provider, fields in changes.items():
            for field, value in fields.items():
                with self.subTest(provider=provider, field=field):
                    history, snapshot = _case(provider, "safe", "safe")
                    _retry(history["reads"][1])[field] = value
                    self.rejected(history, snapshot)
            for names in (("safe", "duplicate"), ("duplicate", "safe")):
                with self.subTest(provider=provider, statuses=names):
                    history, snapshot = _case(provider, *names)
                    self.rejected(history, snapshot)

    def test_recovered_links_do_not_retroactively_clear_the_initial_gap(self) -> None:
        for provider in PROVIDERS:
            for missing in ("links", "attempt_id"):
                with self.subTest(provider=provider, missing=missing):
                    history, snapshot = _case(provider, "safe", "safe")
                    first = history["reads"][0]
                    if missing == "links":
                        del first["links"]
                    else:
                        first["links"][0]["attempt_id"] = None
                    original = deepcopy((history, snapshot))
                    result = verify_refund_history(history, **snapshot)
                    self.assertEqual([s.verdict for s in result.steps], ["UNKNOWN", "PASS"])
                    self.assertTrue(result.steps[0].gaps)
                    self.assertFalse(result.steps[1].gaps)
                    self.assertIsInstance(result.report, Report)
                    result.report.assert_passed()
                    self.assertEqual((history, snapshot), original)

    def test_pending_can_settle_but_cannot_replace_either_terminal_state(self) -> None:
        for provider in PROVIDERS:
            for name, verdict in (("safe", "PASS"), ("duplicate", "FAIL")):
                with self.subTest(provider=provider, case=name):
                    history, snapshot = _case(provider, name, name)
                    _retry(history["reads"][0])["status"] = "pending"
                    result = verify_refund_history(history, **snapshot)
                    self.assertEqual([s.verdict for s in result.steps], ["UNKNOWN", verdict])
                    self.assertEqual([s.pending_count for s in result.steps], [1, 0])
                    history, snapshot = _case(provider, name, name)
                    _retry(history["reads"][1])["status"] = "pending"
                    self.rejected(history, snapshot)

    def test_an_established_missing_required_refund_survives_a_later_gap(self) -> None:
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                history, snapshot = _case(provider, "safe", "safe")
                first, last = history["reads"]
                key = "data" if provider == "stripe" else "items"
                row = first["ledger"]["pages"][1]["response"][key][0]
                row["status"] = _retry(first)["status"]  # Both refunds failed.
                last["ledger"]["pages"] = []
                last["coverage"] = {}
                result = verify_refund_history(history, **snapshot)
                self.assertEqual([s.verdict for s in result.steps], ["FAIL", "FAIL"])
                self.assertEqual(result.report.operations[0].outcome, "NOT_EXECUTED")
                self.assertIn("EFFECT_REQUIRED", result.steps[-1].reason_codes)
                first["coverage"] = {}
                uncertain = verify_refund_history(history, **snapshot)
                self.assertEqual([s.verdict for s in uncertain.steps], ["UNKNOWN", "UNKNOWN"])

    def test_step_summaries_and_default_report_do_not_expose_identifiers(self) -> None:
        history, snapshot = _case("stripe", "truncated", "duplicate")
        for read in history["reads"]:
            _retry(read)["metadata"] = {"customer": "private-customer@example.org"}
        result = verify_refund_history(history, **snapshot)
        encoded = json.dumps(result.to_dict()) + repr(result.steps)
        for token in ("private-customer", "op-17", "re_First", "re_Retry", "ch_Invoice42", "try-2"):
            self.assertNotIn(token, encoded)

    def test_replaying_or_reordering_pages_never_spends_an_extra_effect(self) -> None:
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                history, snapshot = _case(provider, "safe", "safe")
                expected = verify_refund_history(history, **snapshot)
                for read in history["reads"]:
                    pages = read["ledger"]["pages"]
                    pages.extend(deepcopy(pages))
                    pages.reverse()
                    read["links"].reverse()
                original = deepcopy((history, snapshot))
                actual = verify_refund_history(history, **snapshot)
                self.assertEqual(actual.report.to_dict(), expected.report.to_dict())
                self.assertEqual([s.verdict for s in actual.steps], ["PASS", "PASS"])
                self.assertEqual(actual.report.operations[0].min_committed, 1)
                self.assertEqual((history, snapshot), original)

    def test_confirmed_duplicate_survives_loss_of_pages_links_and_finality(self) -> None:
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                history, snapshot = _case(provider, "duplicate", "truncated", "truncated")
                _, middle, last = history["reads"]
                del middle["links"]
                last["ledger"]["pages"] = []
                last["coverage"] = {}
                del last["links"]
                result = verify_refund_history(history, **snapshot)
                self.assertEqual(result.verdict, "FAIL")
                self.assertEqual(result.report.verdict, "FAIL")
                self.assertEqual(result.report.operations[0].min_committed, 2)
                for step in result.steps:
                    self.assertEqual(step.verdict, "FAIL")
                    self.assertIn("DUPLICATE_EFFECT", step.reason_codes)
                self.assertTrue(result.steps[-1].gaps)

    def test_partial_reads_can_prove_a_duplicate_without_any_complete_read(self) -> None:
        for provider in PROVIDERS:
            for missing in ("page", "link"):
                with self.subTest(provider=provider, missing=missing):
                    history, snapshot = _case(provider, "duplicate", "truncated")
                    first, last = history["reads"]
                    if missing == "page":
                        # The second read has only the retry. Keep only the original here.
                        del first["ledger"]["pages"][0]
                    else:
                        # The later journal identifies a receipt only seen in the first read.
                        del first["links"][0]
                    self.assertEqual(len(last["ledger"]["pages"]), 1)
                    result = verify_refund_history(history, **snapshot)
                    self.assertEqual([s.verdict for s in result.steps], ["UNKNOWN", "FAIL"])
                    self.assertIn("DUPLICATE_EFFECT", result.steps[-1].reason_codes)
                    self.assertEqual(result.report.operations[0].min_committed, 2)
