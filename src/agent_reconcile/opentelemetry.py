"""Transport observed gateway dispatches through the OpenTelemetry Python SDK.

Only explicit gateway events are evidence. The caller supplies independent
coverage and the expected IDs for the entire account and time window.
"""

import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from typing import Protocol

from ._review import DEFAULT_POLICY, Record, _adapter_policy, _field
from .inputs import _attempt, _coverage, _id, _rows, _scope
from .models import Attempt, Coverage, InputError, Policy, Scope
from .reconcile import _index_attempts

INSTRUMENTATION_SCOPE = "agent_reconcile.gateway"
EVENT_NAME = "agent_reconcile.refund.dispatch.v1"
PAYLOAD_KEY = "agent_reconcile.payload"


class EventSpan(Protocol):
    def add_event(self, name: str, attributes: Mapping[str, str], /) -> object: ...


@dataclass(frozen=True, slots=True)
class DispatchExport:
    """Only attempts and coverage enter the verifier. Keep raw IDs private."""

    attempts: tuple[Attempt, ...]
    coverage: Coverage
    missing_attempt_ids: tuple[str, ...]
    unexpected_attempt_ids: tuple[str, ...]
    gaps: tuple[str, ...]


def _partition(scope: Scope) -> dict[str, str]:
    return {
        "tenant_id": scope.tenant_id,
        "provider": scope.provider,
        "account_id": scope.account_id,
    }


def _event_name(profile: str) -> str:
    if profile in ("refund.v1", "refund.chain.v1"):
        return EVENT_NAME
    return f"agent_reconcile.{profile.removesuffix('.v1')}.dispatch.v1"


def _dispatch_event(name: object) -> bool:
    return (
        isinstance(name, str)
        and name.startswith("agent_reconcile.")
        and name.endswith(".dispatch.v1")
    )


def record_dispatch(
    span: EventSpan,
    attempt: Attempt | Record,
    *,
    scope: Scope | Record,
    policy: Policy | Record = DEFAULT_POLICY,
) -> None:
    """Record a physical send. Use synthetic or surrogate IDs in a trusted pipeline.

    A single JSON attribute keeps nulls and integer amounts intact. Event time
    is the gateway observation, independent of export time and span duration.
    Calling this on a non-recording span cannot guarantee delivery.
    """
    window = _scope(scope)
    profile = _adapter_policy(policy).profile
    row = _attempt(attempt, "dispatch", window, profile=profile)
    payload = {
        "partition": _partition(window),
        "attempt": {**asdict(row), "at": row.at.isoformat()},
    }
    try:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError, OverflowError):
        raise InputError("INVALID_DISPATCH", "Cannot encode a gateway event") from None
    span.add_event(_event_name(profile), {PAYLOAD_KEY: encoded})


def _invalid_event() -> InputError:
    return InputError("INVALID_DISPATCH_EVENT", "Invalid gateway event or loss counter")


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _invalid_event()
    return result


def _decode(raw: object, window: Scope, profile: str) -> Attempt:
    if not isinstance(raw, str):
        raise _invalid_event()
    try:
        payload = json.loads(raw, object_pairs_hook=_unique_pairs)
    except (ValueError, RecursionError):
        raise _invalid_event() from None
    if not isinstance(payload, dict) or set(payload) != {"partition", "attempt"}:
        raise _invalid_event()
    if payload["partition"] != _partition(window):
        raise InputError("DISPATCH_SCOPE_MISMATCH", "Gateway event belongs to another account")
    return _attempt(payload["attempt"], "dispatch", window, profile=profile)


def _lost(record: object, key: str) -> bool:
    count = _field(record, key)
    if type(count) is not int or count < 0:
        raise _invalid_event()
    return count > 0


def _read_span(span: object, window: Scope, profile: str, gaps: set[str]) -> Iterable[Attempt]:
    if _field(_field(span, "instrumentation_scope"), "name") != INSTRUMENTATION_SCOPE:
        return
    if _lost(span, "dropped_events"):
        gaps.add("DROPPED_EVENTS")
    for event in _rows(_field(span, "events"), "span.events"):
        name = _field(event, "name")
        if not _dispatch_event(name):
            continue
        if name != _event_name(profile):
            raise InputError("DISPATCH_PROFILE_MISMATCH", "Unexpected gateway action profile")
        lost = _lost(event, "dropped_attributes")
        if lost:
            gaps.add("DROPPED_ATTRIBUTES")
        attrs = _field(event, "attributes")
        if not isinstance(attrs, Mapping) or PAYLOAD_KEY not in attrs:
            if lost:
                continue
            raise _invalid_event()
        yield _decode(attrs[PAYLOAD_KEY], window, profile)


def read_dispatches(
    spans: Iterable[object],
    *,
    scope: Scope | Record,
    coverage: Coverage | Record,
    expected_attempt_ids: Iterable[str] | None = None,
    policy: Policy | Record = DEFAULT_POLICY,
) -> DispatchExport:
    """Extract dispatches from trusted, finished ReadableSpan objects.

    Obtain the manifest from an independent, complete gateway journal. Never
    derive it from the spans themselves. Even an exact match cannot upgrade
    an incomplete source guarantee. Conflicting records are input errors.
    """
    window = _scope(scope)
    guarantees = _coverage(coverage)
    gaps: set[str] = set()
    profile = _adapter_policy(policy).profile
    rows = (
        row for span in _rows(spans, "spans")
        for row in _read_span(span, window, profile, gaps)
    )
    attempts = _index_attempts(tuple(rows))
    missing: tuple[str, ...] = ()
    unexpected: tuple[str, ...] = ()
    if expected_attempt_ids is None:
        gaps.add("NO_DISPATCH_MANIFEST")
    else:
        expected: set[str] = set()
        for value in _rows(expected_attempt_ids, "expected_attempt_ids"):
            identifier = _id(value, "expected_attempt_ids")
            if identifier in expected:
                raise InputError("INVALID_MANIFEST", "Gateway manifest IDs must be unique")
            expected.add(identifier)
        missing = tuple(sorted(expected - attempts.keys()))
        unexpected = tuple(sorted(attempts.keys() - expected))
        if missing:
            gaps.add("MISSING_DISPATCHES")
        if unexpected:
            gaps.add("UNEXPECTED_DISPATCHES")
    if gaps:
        guarantees = replace(guarantees, attempts_until=None)
    return DispatchExport(
        tuple(attempts.values()), guarantees, missing, unexpected, tuple(sorted(gaps))
    )


def _invalid_otlp() -> InputError:
    return InputError("INVALID_OTLP", "Expected an OTLP JSON trace export with gateway events")


def _object(value: object) -> Record:
    if not isinstance(value, dict):
        raise _invalid_otlp()
    return value


def _objects(value: object) -> Iterable[Record]:
    if not isinstance(value, list):
        raise _invalid_otlp()
    for item in value:
        yield _object(item)


def _counter(record: Record, key: str, forbidden: str) -> int:
    # Protobuf JSON omits zero counters. Reject snake_case aliases instead
    # of silently converting an explicit loss signal to zero.
    count = record.get(key, 0)
    if forbidden in record or type(count) is not int or not 0 <= count < 2**32:
        raise _invalid_otlp()
    return count


def _otlp_events(span: Record) -> Iterable[Record]:
    for event in _objects(span.get("events", [])):
        if not _dispatch_event(event.get("name")):
            continue
        attributes: dict[str, str] = {}
        for item in _objects(event.get("attributes", [])):
            if item.get("key") != PAYLOAD_KEY:
                continue
            value = _object(item.get("value"))
            raw = value.get("stringValue")
            if attributes or set(value) != {"stringValue"} or not isinstance(raw, str):
                raise _invalid_otlp()
            attributes[PAYLOAD_KEY] = raw
        yield {
            "name": event["name"],
            "attributes": attributes,
            "dropped_attributes": _counter(
                event, "droppedAttributesCount", "dropped_attributes_count"
            ),
        }


def _otlp_spans(document: object) -> Iterable[Record]:
    """Project just the gateway evidence fields from one ExportTraceServiceRequest."""
    root = _object(document)
    if "resource_spans" in root:
        raise _invalid_otlp()
    for resource in _objects(root.get("resourceSpans")):
        if "scope_spans" in resource:
            raise _invalid_otlp()
        for group in _objects(resource.get("scopeSpans", [])):
            scope = _object(group.get("scope", {}))
            if scope.get("name") != INSTRUMENTATION_SCOPE:
                continue
            for span in _objects(group.get("spans", [])):
                yield {
                    "instrumentation_scope": scope,
                    "events": _otlp_events(span),
                    "dropped_events": _counter(span, "droppedEventsCount", "dropped_events_count"),
                }


def read_otlp_dispatches(
    document: object,
    *,
    scope: Scope | Record,
    coverage: Coverage | Record,
    expected_attempt_ids: Iterable[str] | None = None,
    policy: Policy | Record = DEFAULT_POLICY,
) -> DispatchExport:
    """Read one decoded OTLP JSON trace request using the same rules as the SDK.

    The exporter must preserve the gateway instrumentation scope, event name,
    string payload and loss counters. The CLI rejects duplicate JSON keys at
    decode time. Python callers are responsible for decoding just as strictly.
    """
    return read_dispatches(
        _otlp_spans(document),
        scope=scope,
        coverage=coverage,
        policy=policy,
        expected_attempt_ids=expected_attempt_ids,
    )
