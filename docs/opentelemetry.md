# Action evidence from OpenTelemetry

The examples below use a refund. For [other action profiles](actions.md), pass the selected `policy` to `record_dispatch`, `read_dispatches` and `read_otlp_dispatches`. The CLI uses the snapshot or external policy automatically. The event name includes the action, for example `agent_reconcile.file.delete.dispatch.v1`. Each gateway export must contain only one action type.

A refund gateway emits an event for each physical send. The verifier checks the observed attempt IDs against the gateway's independent journal. The approval service and payment ledger remain separate inputs.

## Try it with two files

The CLI reads a single [OTLP JSON trace request](https://opentelemetry.io/docs/specs/otlp/#json-protobuf-encoding) without installing any SDK. The example uses synthetic identifiers.

```sh
python -m pip install .
agent-reconcile verify --input examples/otel/snapshot.json --otlp examples/otel/traces.json --report result.json
```

[The snapshot](../examples/otel/snapshot.json) lists two expected attempt IDs, one approval and one committed refund. [The trace file](../examples/otel/traces.json) contains both sends. The result is PASS. The CLI report includes a `telemetry` section with gap codes and missing and unexpected counts. Raw attempt IDs stay out of this report.

To reproduce incomplete telemetry, save a copy of the trace with the second span removed.

```python
import json
from pathlib import Path

traces = json.loads(Path("examples/otel/traces.json").read_bytes())
traces["resourceSpans"][0]["scopeSpans"][0]["spans"].pop()
Path("partial.json").write_text(json.dumps(traces), encoding="utf-8")
```

```sh
agent-reconcile verify --input examples/otel/snapshot.json --otlp partial.json --report partial-result.json
```

The second command exits with **2**. The report shows UNKNOWN, `MISSING_DISPATCHES`, a missing count of 1 and one confirmed refund. The missing send might have changed a parameter or used a revoked grant. This incomplete view cannot establish that all dispatches were authorized.

When using `--otlp`, omit `attempts` from the snapshot. Include `expected_attempt_ids` only if a trusted source can enumerate the full set of physical dispatch IDs for this partition and window. An empty array positively asserts zero sends. Omit the field for unknown coverage. Supplying both a trace file and inline attempts is an error.

## Instrument a gateway

For the [local example](../examples/otel_refund.py), install the optional Python SDK. It replays the journal produced by the worker crash test through an in-memory exporter. The example sends no data to a collector.

```sh
python -m pip install ".[otel]"
python -m examples.otel_refund
```

| Ledger | Full export with matching IDs | Lost retry span | No independent ID list |
| --- | --- | --- | --- |
| One committed refund | PASS | UNKNOWN | UNKNOWN |
| Two committed refunds | FAIL | FAIL | FAIL |

At your gateway, instrument the physical dispatch boundary. Supply an `Attempt` or its mapping equivalent. Use the actual outgoing parameters and the original send timestamp, even during journal replay.

```python
from agent_reconcile.opentelemetry import INSTRUMENTATION_SCOPE, record_dispatch

tracer = provider.get_tracer(INSTRUMENTATION_SCOPE)
with tracer.start_as_current_span("refund.send") as span:
    record_dispatch(span, observed_attempt, scope=scope)
```

Use a dedicated trusted exporter. **The event contains the full attempt**, including its parameters, payment ID and any retry key, plus the tenant, provider and account. Use synthetic data or stable surrogate values consistently across all sources. Never export secrets, live payment credentials or customer details. Redaction of the CLI report does not sanitize upstream traces.

## Import finished spans

```python
from agent_reconcile import verify_execution
from agent_reconcile.opentelemetry import read_dispatches

batch = read_dispatches(
    exporter.get_finished_spans(),
    scope=scope,
    coverage=coverage,
    expected_attempt_ids=gateway_manifest,
)
report = verify_execution(
    scope=scope,
    coverage=batch.coverage,
    policy=policy,
    approvals=review_history,
    attempts=batch.attempts,
    effects=provider_ledger,
)
report.assert_passed()
```

Use **`batch.coverage`** in the verifier. Reusing the original coverage discards loss detection. For a decoded OTLP JSON document, `read_otlp_dispatches(document, ...)` accepts the same keyword arguments. Reject duplicate keys when decoding JSON or use the CLI. Keep `batch.missing_attempt_ids` and `batch.unexpected_attempt_ids` in a trusted process.

| Gap code | Trigger |
| --- | --- |
| `NO_DISPATCH_MANIFEST` | No independent list of IDs |
| `MISSING_DISPATCHES` | The gateway recorded an ID absent from the export |
| `UNEXPECTED_DISPATCHES` | The export contains an ID absent from the journal |
| `DROPPED_EVENTS` | A gateway span reports event loss |
| `DROPPED_ATTRIBUTES` | A dispatch event reports attribute loss |

Any gap clears `attempts_until`. All other coverage fields and readable attempts remain available. No match can increase the supplied coverage. Malformed payloads, conflicting copies of an event and mixed partitions raise `InputError` (CLI exit 3). The verifier retains proven violations when valid evidence is incomplete.

## Format and trust boundary

The adapter reads finished Python SDK spans or one OTLP JSON object with `resourceSpans`, `scopeSpans` and `spans`. It selects the instrumentation scope `agent_reconcile.gateway` and event `agent_reconcile.refund.dispatch.v1`. Its `agent_reconcile.payload` attribute contains one JSON string with `partition` and `attempt`. The time in the payload is authoritative. Generic tool spans, completion status and model responses supply no dispatches or payment effects.

The JSON reader projects these fields and the standard loss counters. It does not validate unrelated trace metadata or accept binary protobuf, newline-delimited batches or arbitrary vendor JSON. Export one isolated snapshot at a time. Preserve payloads, loss counters and scope names.

The application must authenticate the gateway and the origins of each input. A span name cannot establish who emitted it. A manifest can identify a missing request but cannot detect a forged payload that reuses a legitimate ID. Building the manifest from the exported spans defeats the check. See the [evidence contract](contract.md) for the other assumptions.
