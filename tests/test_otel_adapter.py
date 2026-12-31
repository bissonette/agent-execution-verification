"""Exercise the gateway event contract without importing an SDK."""

import json
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from agent_reconcile import Coverage, InputError, verify_execution
from agent_reconcile.opentelemetry import (
    EVENT_NAME,
    INSTRUMENTATION_SCOPE,
    PAYLOAD_KEY,
    DispatchExport,
    read_dispatches,
    record_dispatch,
)

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "delegated-refund.json"


class Span:
    def __init__(self) -> None:
        self.instrumentation_scope = SimpleNamespace(name=INSTRUMENTATION_SCOPE)
        self.dropped_events = 0
        self.events: list[SimpleNamespace] = []

    def add_event(self, name: str, attributes: dict[str, str]) -> None:
        self.events.append(SimpleNamespace(name=name, attributes=attributes, dropped_attributes=0))


class GatewayContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data = json.loads(EXAMPLE.read_bytes())
        self.rows = self.data.pop("attempts")
        self.coverage = self.data.pop("coverage")
        self.scope = self.data["scope"]
        self.span = Span()
        for row in self.rows:
            record_dispatch(self.span, row, scope=self.scope)

    def read(self, ids: Any = ("try-1", "try-2")) -> DispatchExport:
        return read_dispatches(
            [self.span], scope=self.scope, coverage=self.coverage, expected_attempt_ids=ids
        )

    def test_round_trip_with_reordered_and_repeated_events(self) -> None:
        self.span.events.reverse()
        self.span.events.append(self.span.events[0])
        batch = self.read(iter(["try-2", "try-1"]))
        self.assertEqual(batch.gaps, ())
        self.assertEqual([a.attempt_id for a in batch.attempts], ["try-1", "try-2"])
        original = verify_execution(**self.data, attempts=self.rows, coverage=self.coverage)
        actual = verify_execution(**self.data, attempts=batch.attempts, coverage=batch.coverage)
        self.assertEqual(actual, original)
        actual.assert_passed()

    def test_no_manifest_and_confirmed_empty_manifest_have_distinct_meanings(self) -> None:
        self.span.events.clear()
        self.assertEqual(self.read(None).gaps, ("NO_DISPATCH_MANIFEST",))
        self.assertIsNone(self.read(None).coverage.attempts_until)
        self.assertEqual(self.read([]).gaps, ())
        self.assertIsNotNone(self.read([]).coverage.attempts_until)

    def test_unexpected_and_missing_ids_are_separate_and_sorted(self) -> None:
        before = self.read().coverage
        batch = self.read(["z", "a"])
        self.assertEqual(batch.missing_attempt_ids, ("a", "z"))
        self.assertEqual(batch.unexpected_attempt_ids, ("try-1", "try-2"))
        self.assertEqual(batch.coverage, replace(before, attempts_until=None))
        self.assertEqual(len(batch.attempts), 2)
        self.assertEqual(self.read().coverage, before)

    def test_complete_manifest_cannot_upgrade_partial_gateway_history(self) -> None:
        self.coverage["attempts_until"] = "2026-01-15T12:01:30Z"
        batch = self.read()
        result = verify_execution(**self.data, attempts=batch.attempts, coverage=batch.coverage)
        self.assertEqual(result.verdict, "UNKNOWN")
        self.assertIn("ATTEMPTS_INCOMPLETE", result.reason_codes)
        self.assertEqual(result.operations[0].min_committed, 1)
        self.coverage = Coverage()
        self.assertEqual(self.read().coverage, Coverage())

    def test_missing_retry_does_not_mask_observed_parameter_change(self) -> None:
        self.span.events.clear()
        self.rows[0]["params"]["amount_minor"] += 1
        record_dispatch(self.span, self.rows[0], scope=self.scope)
        batch = self.read()
        result = verify_execution(**self.data, attempts=batch.attempts, coverage=batch.coverage)
        self.assertEqual(result.verdict, "FAIL")
        self.assertIn("PARAMETER_MISMATCH", result.reason_codes)
        self.assertIn("ATTEMPTS_INCOMPLETE", result.reason_codes)

    def test_scope_and_event_type_must_both_match(self) -> None:
        self.span.instrumentation_scope.name = "agent"
        self.assertEqual(self.read().attempts, ())
        self.span.instrumentation_scope.name = INSTRUMENTATION_SCOPE
        self.span.events[1].name = "tool.end"
        self.assertEqual(self.read().missing_attempt_ids, ("try-2",))
        self.assertEqual(self.span.events[0].name, EVENT_NAME)

    def test_refuse_events_from_other_partitions_or_time_windows(self) -> None:
        for key in ("tenant_id", "provider", "account_id", "end"):
            changed = "2026-01-15T12:01:00Z" if key == "end" else "other"
            with self.subTest(field=key), self.assertRaises(InputError):
                read_dispatches(
                    [self.span], coverage=self.coverage, scope={**self.scope, key: changed}
                )

    def test_malformed_or_ambiguous_payload_is_never_an_empty_export(self) -> None:
        attrs = self.span.events[0].attributes
        payload = attrs[PAYLOAD_KEY]
        for invalid in (
            None, 0, "SECRET", payload[:-1], '{"attempt":"SECRET",' + payload[1:],
            payload.replace('"amount_minor":500000', '"amount_minor":true'),
            payload.replace('"params":{', '"params":{"extra":"SECRET",'),
            payload.replace('"attempt":{', '"attempt":{"approval_id":"SECRET",'),
        ):
            attrs[PAYLOAD_KEY] = invalid
            with self.subTest(kind=type(invalid)), self.assertRaises(InputError) as caught:
                self.read()
            self.assertNotIn("SECRET", str(caught.exception))

    def test_conflicting_redeliveries_fail_before_manifest_comparison(self) -> None:
        row = {**self.rows[0], "actor_id": "unexpected"}
        record_dispatch(self.span, row, scope=self.scope)
        with self.assertRaises(InputError) as conflict:
            self.read()
        self.assertEqual(conflict.exception.code, "CONFLICTING_EVENT")
        self.span.events.pop()
        record_dispatch(self.span, {**row, "event_id": "another"}, scope=self.scope)
        with self.assertRaises(InputError) as conflict:
            self.read()
        self.assertEqual(conflict.exception.code, "CONFLICTING_ATTEMPT")

    def test_reject_invalid_loss_counters_and_manifest_ids(self) -> None:
        for ids in ("try-1", [""], [1], ["try-1", "try-1"], {"try-1": 1}):
            with self.subTest(ids=ids), self.assertRaises(InputError):
                self.read(ids)
        for value in (True, -1, 0.1, "0", None):
            self.span.dropped_events = value
            with self.subTest(counter=value), self.assertRaises(InputError):
                self.read()

    def test_explicit_loss_preserves_readable_events_but_invalidates_coverage(self) -> None:
        self.span.dropped_events = 1
        self.span.events[0].dropped_attributes = 1
        batch = self.read()
        self.assertEqual(batch.gaps, ("DROPPED_ATTRIBUTES", "DROPPED_EVENTS"))
        self.assertIsNone(batch.coverage.attempts_until)
        self.assertEqual(len(batch.attempts), 2)
        self.span.events[0].attributes = {}
        self.assertEqual(self.read().missing_attempt_ids, ("try-1",))
        self.span.events[0].dropped_attributes = 0
        with self.assertRaises(InputError):
            self.read()
