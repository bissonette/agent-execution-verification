"""Decoded OTLP JSON envelopes assembled without the SDK or its event writer."""

import json
import unittest
from datetime import UTC, datetime, timedelta
from typing import Any

from agent_reconcile import Coverage, InputError, Scope
from agent_reconcile.opentelemetry import (
    EVENT_NAME,
    INSTRUMENTATION_SCOPE,
    PAYLOAD_KEY,
    DispatchExport,
    read_otlp_dispatches,
)

START = datetime(2026, 4, 4, 11, tzinfo=UTC)
END = START + timedelta(minutes=1)
SCOPE = Scope("store", "provider", "account", START, END, ("refund",))
COVERAGE = Coverage(END, END, END, effects_final=True, clocks_comparable=True)


def _event(n: int = 1) -> dict[str, Any]:
    attempt = {
        "event_id": f"event-{n}",
        "at": f"2026-04-04T11:00:0{n}Z",
        "operation_id": "refund",
        "approval_id": "decision",
        "actor_id": "handler",
        "attempt_id": f"send-{n}",
        "params": {"action": "refund", "payment_id": "p", "amount_minor": 800, "currency": "USD"},
    }
    partition = {"tenant_id": "store", "provider": "provider", "account_id": "account"}
    payload = json.dumps({"partition": partition, "attempt": attempt})
    attribute = {"key": PAYLOAD_KEY, "value": {"stringValue": payload}}
    return {"name": EVENT_NAME, "attributes": [attribute]}


def _document(*spans: dict[str, Any]) -> dict[str, Any]:
    return {
        "resourceSpans": [
            {"scopeSpans": [{"scope": {"name": INSTRUMENTATION_SCOPE}, "spans": [span]}]}
            for span in spans
        ]
    }


def _read(document: object, ids: tuple[str, ...] = ("send-1",)) -> DispatchExport:
    return read_otlp_dispatches(
        document, scope=SCOPE, coverage=COVERAGE, expected_attempt_ids=ids
    )


class OtlpEnvelopeTests(unittest.TestCase):
    def test_multiple_resources_are_order_independent_and_redelivery_is_harmless(self) -> None:
        first = _document({"events": [_event(2), _event()]}, {"events": [_event()]})
        second = _document({"events": [_event()]}, {"events": [_event(), _event(2)]})
        ids = ("send-1", "send-2")
        result = _read(first, ids)
        self.assertEqual(result, _read(second, ids))
        self.assertEqual(tuple(a.attempt_id for a in result.attempts), ids)
        self.assertEqual(result.attempts[1].at, START + timedelta(seconds=2))
        self.assertEqual(result.coverage, COVERAGE)
        self.assertEqual(result.gaps, ())

    def test_only_gateway_scope_and_explicit_events_count(self) -> None:
        document = _document({"events": [{"name": "tool.result"}, _event()]})
        document["resourceSpans"][0]["scopeSpans"].append(
            {"scope": {"name": "application"}, "spans": [{"events": [_event(2)]}]}
        )
        self.assertEqual(_read(document), _read(_document({"events": [_event()]})))

    def test_empty_export_requires_an_explicit_resource_array(self) -> None:
        self.assertEqual(_read({"resourceSpans": []}, ()).coverage, COVERAGE)
        for malformed in ({}, {"resource_spans": []}, {"resourceSpans": {}}, []):
            with self.subTest(document=malformed), self.assertRaises(InputError):
                _read(malformed, ())

    def test_invalid_nested_containers_are_not_treated_as_empty(self) -> None:
        for document in (
            {"resourceSpans": [{"scopeSpans": {}}]},
            {"resourceSpans": [{"scope_spans": []}]},
            {"resourceSpans": [{"scopeSpans": [{"scope": [], "spans": []}]}]},
            _document({"events": {}}),
            _document({"events": [None]}),
            _document({"events": [{"name": EVENT_NAME, "attributes": {}}]}),
        ):
            with self.subTest(document=document), self.assertRaises(InputError):
                _read(document)

    def test_payload_must_be_a_single_string_any_value(self) -> None:
        attribute = _event()["attributes"][0]
        text = attribute["value"]["stringValue"]
        for value in (
            text,
            {"intValue": "8"},
            {"stringValue": True},
            {"string_value": text},
            {"stringValue": text, "boolValue": True},
        ):
            with self.subTest(value=value), self.assertRaises(InputError):
                event = _event()
                event["attributes"][0]["value"] = value
                _read(_document({"events": [event]}))
        event = _event()
        event["attributes"].append(attribute)
        with self.assertRaises(InputError):
            _read(_document({"events": [event]}))

    def test_missing_payload_needs_positive_loss_evidence(self) -> None:
        event = {"name": EVENT_NAME, "attributes": []}
        with self.assertRaises(InputError):
            _read(_document({"events": [event]}))
        lost = {**event, "droppedAttributesCount": 1}
        result = _read(_document({"events": [lost]}))
        self.assertEqual(result.missing_attempt_ids, ("send-1",))
        self.assertIn("DROPPED_ATTRIBUTES", result.gaps)
        self.assertIsNone(result.coverage.attempts_until)

    def test_loss_counters_are_uint32_and_use_otlp_json_names(self) -> None:
        result = _read(_document({"events": [_event()], "droppedEventsCount": 2**32 - 1}))
        self.assertEqual(result.gaps, ("DROPPED_EVENTS",))
        self.assertIsNone(result.coverage.attempts_until)
        for target, key, alias in (
            ("span", "droppedEventsCount", "dropped_events_count"),
            ("event", "droppedAttributesCount", "dropped_attributes_count"),
        ):
            for field, value in ((alias, 1), (key, -1), (key, 2**32), (key, True), (key, "1")):
                with self.subTest(field=field, value=value), self.assertRaises(InputError):
                    event = _event()
                    span: dict[str, Any] = {"events": [event]}
                    record = span if target == "span" else event
                    record[field] = value
                    _read(_document(span))
