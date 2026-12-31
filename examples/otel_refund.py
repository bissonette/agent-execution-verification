"""Replay a durable dispatch journal into a local OpenTelemetry exporter."""

from importlib.util import find_spec

from agent_reconcile import verify_execution
from agent_reconcile.opentelemetry import INSTRUMENTATION_SCOPE, read_dispatches, record_dispatch

from .refund_restart import Mode, snapshot


def replay(mode: Mode) -> None:
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    evidence = snapshot(mode)
    journal = evidence.pop("attempts")
    manifest = tuple(request["attempt_id"] for request in journal)
    coverage = evidence.pop("coverage")
    exporter = InMemorySpanExporter()
    provider = TracerProvider(resource=Resource({"service.name": "local-gateway"}))
    try:
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer(INSTRUMENTATION_SCOPE)
        for request in journal:
            with tracer.start_as_current_span("refund.send") as span:
                record_dispatch(span, request, scope=evidence["scope"])
        spans = exporter.get_finished_spans()
    finally:
        provider.shutdown()

    # Supply the same ledger and decisions to every run. Only observation changes.
    for title, exported, expected in (
        ("complete", spans, manifest),
        ("retry lost", spans[:1], manifest),
        ("no manifest", spans, None),
    ):
        batch = read_dispatches(
            exported, scope=evidence["scope"], coverage=coverage, expected_attempt_ids=expected
        )
        report = verify_execution(**evidence, attempts=batch.attempts, coverage=batch.coverage)
        gaps = ", ".join(batch.gaps) or "none"
        print(
            f"{mode:9}  {title:11}  {report.verdict:7}  "
            f"min_committed={report.operations[0].min_committed}  gaps={gaps}"
        )


if __name__ == "__main__":
    if find_spec("opentelemetry") is None or find_spec("opentelemetry.sdk") is None:
        raise SystemExit('Install the SDK with python -m pip install -e ".[otel]"')
    replay("safe")
    replay("duplicate")
