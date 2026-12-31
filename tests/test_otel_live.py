"""Use the real OpenTelemetry SDK with a local, synchronous, in-memory exporter."""

from __future__ import annotations

import unittest
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec

from agent_reconcile import (
    Attempt,
    Coverage,
    Effect,
    Grant,
    Params,
    Policy,
    Report,
    Scope,
    verify_execution,
)

HAS_SDK = find_spec("opentelemetry") is not None and find_spec("opentelemetry.sdk") is not None
if HAS_SDK:
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import SpanLimits, TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.sdk.trace.sampling import ALWAYS_OFF, ALWAYS_ON
    from opentelemetry.trace import Tracer

    from agent_reconcile.opentelemetry import (
        INSTRUMENTATION_SCOPE,
        read_dispatches,
        record_dispatch,
    )


START = datetime(2026, 3, 10, 12, tzinfo=UTC)
END = START + timedelta(minutes=5)
SCOPE = Scope("merchant", "ledger", "account", START, END, ("refund",))
COVERAGE = Coverage(END, END, END, effects_final=True, clocks_comparable=True)
INCOMPLETE = replace(COVERAGE, attempts_until=None)
PARAMS = Params("refund", "payment", 4800, "USD")
GRANT = Grant("grant", START, "refund", "approval", "reviewer", "agent", END, PARAMS)
FIRST = Attempt(
    event_id="gateway-1",
    at=START + timedelta(seconds=10, microseconds=123456),
    operation_id="refund",
    approval_id="approval",
    actor_id="agent",
    attempt_id="send-1",
    params=PARAMS,
    run_id="run-1",
    idempotency_key="retry-key",
)
RETRY = replace(
    FIRST,
    event_id="gateway-2",
    at=FIRST.at + timedelta(minutes=1),
    attempt_id="send-2",
    run_id="run-2",
)
# An independently collected gateway manifest, never derived from exported spans.
MANIFEST = ("send-1", "send-2")
POSTING = Effect(
    "posted", FIRST.at + timedelta(seconds=1), "refund", "send-1", "ref-1", "committed", PARAMS
)


def _report(
    attempts: tuple[Attempt, ...], coverage: Coverage, effects: tuple[Effect, ...] = (POSTING,)
) -> Report:
    return verify_execution(
        scope=SCOPE,
        coverage=coverage,
        policy=Policy(),
        approvals=(GRANT,),
        attempts=attempts,
        effects=effects,
    )


@unittest.skipUnless(HAS_SDK, "Install the otel extra to exercise the SDK exporter")
class OpenTelemetryTests(unittest.TestCase):
    def recorder(
        self, *, sample: bool = True, limits: SpanLimits | None = None
    ) -> tuple[Tracer, InMemorySpanExporter]:
        provider = TracerProvider(
            sampler=ALWAYS_ON if sample else ALWAYS_OFF,
            resource=Resource({"service.name": "local-gateway"}),
            span_limits=limits,
            shutdown_on_exit=False,
        )
        self.addCleanup(provider.shutdown)
        exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        return provider.get_tracer(INSTRUMENTATION_SCOPE), exporter

    def test_multiple_dispatches_in_one_span_preserve_gateway_records(self) -> None:
        tracer, exporter = self.recorder()
        with tracer.start_as_current_span("recovery") as span:
            record_dispatch(span, FIRST, scope=SCOPE)
            retry = {**asdict(RETRY), "at": RETRY.at.isoformat()}
            record_dispatch(span, retry, scope=SCOPE)
        spans = exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        self.assertEqual(len(spans[0].events), 2)
        batch = read_dispatches(
            iter(spans), scope=SCOPE, coverage=COVERAGE, expected_attempt_ids=MANIFEST
        )
        self.assertCountEqual(batch.attempts, (FIRST, RETRY))
        self.assertEqual(batch.coverage, COVERAGE)
        self.assertEqual(batch.missing_attempt_ids, ())
        self.assertEqual(batch.unexpected_attempt_ids, ())
        self.assertEqual(_report(batch.attempts, batch.coverage).verdict, "PASS")

    def test_no_manifest_or_wrong_set_cannot_certify_completeness(self) -> None:
        tracer, exporter = self.recorder()
        for dispatch in (FIRST, RETRY):
            with tracer.start_as_current_span("dispatch") as span:
                record_dispatch(span, dispatch, scope=SCOPE)
        spans = exporter.get_finished_spans()
        no_manifest = read_dispatches(spans, scope=SCOPE, coverage=COVERAGE)
        wrong_set = read_dispatches(
            spans, scope=SCOPE, coverage=COVERAGE, expected_attempt_ids=("send-1", "send-3")
        )
        self.assertIn("NO_DISPATCH_MANIFEST", no_manifest.gaps)
        self.assertEqual(wrong_set.missing_attempt_ids, ("send-3",))
        self.assertEqual(wrong_set.unexpected_attempt_ids, ("send-2",))
        for batch in (no_manifest, wrong_set):
            self.assertCountEqual(batch.attempts, (FIRST, RETRY))
            self.assertEqual(batch.coverage, INCOMPLETE)
            self.assertEqual(_report(batch.attempts, batch.coverage).verdict, "UNKNOWN")

    def test_lost_span_cannot_erase_an_independently_proven_duplicate(self) -> None:
        tracer, exporter = self.recorder()
        for dispatch in (FIRST, RETRY):
            with tracer.start_as_current_span("dispatch") as span:
                record_dispatch(span, dispatch, scope=SCOPE)
        batch = read_dispatches(
            exporter.get_finished_spans()[:1],
            scope=SCOPE,
            coverage=COVERAGE,
            expected_attempt_ids=MANIFEST,
        )
        self.assertEqual(batch.attempts, (FIRST,))
        self.assertEqual(batch.missing_attempt_ids, ("send-2",))
        self.assertEqual(batch.coverage, INCOMPLETE)
        self.assertEqual(_report(batch.attempts, batch.coverage).verdict, "UNKNOWN")
        duplicate = replace(
            POSTING,
            event_id="second-posting",
            effect_id="ref-2",
            attempt_id=RETRY.attempt_id,
            at=RETRY.at + timedelta(seconds=1),
        )
        report = _report(batch.attempts, batch.coverage, (POSTING, duplicate))
        self.assertEqual(report.verdict, "FAIL")
        self.assertIn("DUPLICATE_EFFECT", report.reason_codes)
        self.assertEqual(report.operations[0].min_committed, 2)

    def test_sampling_disabled_exports_no_evidence(self) -> None:
        tracer, exporter = self.recorder(sample=False)
        with tracer.start_as_current_span("unsampled") as span:
            self.assertFalse(span.is_recording())
            record_dispatch(span, FIRST, scope=SCOPE)
            record_dispatch(span, RETRY, scope=SCOPE)
        spans = exporter.get_finished_spans()
        self.assertEqual(spans, ())
        batch = read_dispatches(
            spans, scope=SCOPE, coverage=COVERAGE, expected_attempt_ids=MANIFEST
        )
        self.assertEqual(batch.attempts, ())
        self.assertEqual(batch.missing_attempt_ids, MANIFEST)
        self.assertEqual(batch.coverage, INCOMPLETE)
        self.assertEqual(_report(batch.attempts, batch.coverage).verdict, "UNKNOWN")

    def test_dropped_event_matters_even_if_surviving_ids_match(self) -> None:
        tracer, exporter = self.recorder(limits=SpanLimits(max_events=1))
        with tracer.start_as_current_span("bounded") as span:
            # A repeated notification survives, masking the lossy export in a set comparison.
            record_dispatch(span, FIRST, scope=SCOPE)
            record_dispatch(span, FIRST, scope=SCOPE)
        spans = exporter.get_finished_spans()
        self.assertEqual(spans[0].dropped_events, 1)
        self.assertEqual(len(spans[0].events), 1)
        batch = read_dispatches(
            spans, scope=SCOPE, coverage=COVERAGE, expected_attempt_ids=("send-1",)
        )
        self.assertEqual(batch.attempts, (FIRST,))
        self.assertEqual(batch.missing_attempt_ids, ())
        self.assertEqual(batch.unexpected_attempt_ids, ())
        self.assertIn("DROPPED_EVENTS", batch.gaps)
        self.assertEqual(batch.coverage, INCOMPLETE)
        self.assertEqual(_report(batch.attempts, batch.coverage).verdict, "UNKNOWN")

    def test_event_without_payload_does_not_create_a_dispatch(self) -> None:
        tracer, exporter = self.recorder(limits=SpanLimits(max_event_attributes=0))
        with tracer.start_as_current_span("bounded") as span:
            record_dispatch(span, FIRST, scope=SCOPE)
        spans = exporter.get_finished_spans()
        self.assertGreater(spans[0].events[0].dropped_attributes, 0)
        batch = read_dispatches(
            spans, scope=SCOPE, coverage=COVERAGE, expected_attempt_ids=("send-1",)
        )
        self.assertEqual(batch.attempts, ())
        self.assertEqual(batch.missing_attempt_ids, ("send-1",))
        self.assertIn("DROPPED_ATTRIBUTES", batch.gaps)
        self.assertEqual(batch.coverage, INCOMPLETE)

    def test_generic_tool_span_cannot_supply_a_dispatch_or_commit(self) -> None:
        tracer, exporter = self.recorder()
        with tracer.start_as_current_span("execute_tool refund") as span:
            span.set_attribute("gen_ai.operation.name", "execute_tool")
            span.set_attribute("gen_ai.tool.name", "refund")
            span.add_event("tool.result", {"state": "committed", "effect_id": "untrusted"})
        batch = read_dispatches(
            exporter.get_finished_spans(), scope=SCOPE, coverage=COVERAGE, expected_attempt_ids=()
        )
        self.assertEqual(batch.attempts, ())
        report = _report(batch.attempts, batch.coverage, effects=())
        self.assertEqual(report.operations[0].min_committed, 0)
        self.assertEqual(report.operations[0].outcome, "NOT_EXECUTED")
        self.assertIn("EFFECT_REQUIRED", report.reason_codes)
