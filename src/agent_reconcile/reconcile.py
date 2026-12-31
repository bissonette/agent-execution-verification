"""Reconstruct trusted links. Never join on amount, timing, run ID or retry key."""

from collections import defaultdict
from dataclasses import dataclass, field, replace
from typing import TypeVar

from .models import Attempt, Effect, Evidence, Grant, InputError, Revoke

Event = TypeVar("Event", bound=Grant | Revoke | Attempt | Effect)


def _unique(rows: tuple[Event, ...]) -> list[Event]:
    events: dict[str, Event] = {}
    for row in rows:
        if events.setdefault(row.event_id, row) != row:
            raise InputError("CONFLICTING_EVENT", "An event ID has inconsistent records")
    return sorted(events.values(), key=lambda event: (event.at, event.event_id))


@dataclass(slots=True)
class Operation:
    operation_id: str
    decisions: list[Grant | Revoke] = field(default_factory=list)
    attempts: dict[str, Attempt] = field(default_factory=dict)
    effects: list[Effect] = field(default_factory=list)


@dataclass(slots=True)
class Index:
    operations: dict[str, Operation]
    grants: dict[str, Grant]
    revoked: dict[str, Revoke]
    unlinked: list[Effect]
    first_events: dict[str, Effect]
    missing_origin: bool


def _one_id(values: set[str]) -> str | None:
    if len(values) > 1:
        raise InputError("CONFLICTING_LINK", "Inconsistent trusted references for a refund")
    return next(iter(values), None)


def _resolve(history: list[Effect], attempts: dict[str, Attempt]) -> Effect:
    """Merge a refund's status history, retaining its original dispatch identity."""
    origin = _one_id({e.attempt_id for e in history if e.attempt_id is not None})
    operations = {e.operation_id for e in history if e.operation_id is not None}
    if origin is not None and origin in attempts:
        operations.add(attempts[origin].operation_id)
    operation_id = _one_id(operations)
    first = history[0]
    terminal: Effect | None = None
    for event in history:
        if event.params != first.params:
            raise InputError("CONFLICTING_EFFECT", "Parameters changed within one refund")
        if terminal is not None and (
            (event.state == "pending" and event.at > terminal.at)
            or event.state not in ("pending", terminal.state)
        ):
            raise InputError("CONFLICTING_EFFECT", "Invalid transition after terminal state")
        if event.state != "pending" and terminal is None:
            terminal = event
    return replace(terminal or first, operation_id=operation_id, attempt_id=origin)


def reconcile(evidence: Evidence) -> Index:
    """Build the union of expected and observed operations in one isolated scope."""
    ops = {key: Operation(key) for key in evidence.scope.expected_operations}
    grants: dict[str, Grant] = {}
    revoked: dict[str, Revoke] = {}
    for decision in _unique(evidence.approvals):
        op = ops.setdefault(decision.operation_id, Operation(decision.operation_id))
        op.decisions.append(decision)
        key = decision.approval_id
        if isinstance(decision, Grant):
            prior = grants.setdefault(key, decision)
            if replace(decision, event_id=prior.event_id) != prior:
                raise InputError("CONFLICTING_GRANT", "One grant ID has multiple definitions")
        else:
            if revoked.setdefault(key, decision).operation_id != op.operation_id:
                raise InputError("CONFLICTING_LINK", "A revocation identifies two operations")
    for key, revocation in revoked.items():
        grant = grants.get(key)
        if grant is not None and grant.operation_id != revocation.operation_id:
            raise InputError("CONFLICTING_LINK", "Revocation does not identify its grant")

    attempts: dict[str, Attempt] = {}
    for dispatch in _unique(evidence.attempts):
        previous = attempts.setdefault(dispatch.attempt_id, dispatch)
        if replace(dispatch, event_id=previous.event_id) != previous:
            raise InputError("CONFLICTING_ATTEMPT", "One dispatch ID has multiple definitions")
        op = ops.setdefault(dispatch.operation_id, Operation(dispatch.operation_id))
        op.attempts[dispatch.attempt_id] = previous

    histories: dict[str, list[Effect]] = defaultdict(list)
    for event in _unique(evidence.effects):
        histories[event.effect_id].append(event)
    unlinked: list[Effect] = []
    for key in sorted(histories):
        effect = _resolve(histories[key], attempts)
        if effect.operation_id is None:
            unlinked.append(effect)
        else:
            ops.setdefault(effect.operation_id, Operation(effect.operation_id)).effects.append(effect)
    return Index(
        ops, grants, revoked, unlinked,
        first_events={key: history[0] for key, history in histories.items()},
        missing_origin=any(row.attempt_id is None for row in unlinked),
    )
