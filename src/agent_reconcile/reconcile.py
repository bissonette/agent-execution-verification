"""Reconstruct trusted links. Never join on amount, timing, run ID or retry key."""

from collections import defaultdict
from dataclasses import asdict, dataclass, field, replace
from typing import TypeVar

from .inputs import provider_params
from .models import (
    ActionParams,
    Attempt,
    Effect,
    Evidence,
    Grant,
    InputError,
    PartialParams,
    Revoke,
)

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
        raise InputError("CONFLICTING_LINK", "Inconsistent trusted references for an effect")
    return next(iter(values), None)


def _merge_params(
    left: ActionParams | PartialParams, right: ActionParams | PartialParams
) -> ActionParams | PartialParams:
    """Resolve missing versions exclusively from the same provider effect."""
    if left == right:
        return left
    if not isinstance(left, PartialParams) and not isinstance(right, PartialParams):
        raise InputError("CONFLICTING_EFFECT", "Parameters changed within one effect")

    def values(params: ActionParams | PartialParams) -> dict[str, object]:
        if isinstance(params, PartialParams):
            return {"action": params.action, **dict(params.fields)}
        return asdict(params)

    merged = values(left)
    for key, value in values(right).items():
        if value is not None:
            if merged[key] is not None and merged[key] != value:
                raise InputError("CONFLICTING_EFFECT", "Parameters changed within one effect")
            merged[key] = value
    return provider_params(merged, f"{left.action}.v1")


def _resolve(history: list[Effect]) -> Effect:
    """Merge an effect's status history, retaining its original dispatch identity."""
    origin = _one_id({e.attempt_id for e in history if e.attempt_id is not None})
    operation_id = _one_id({e.operation_id for e in history if e.operation_id is not None})
    first = history[0]
    params = first.params
    terminal: Effect | None = None
    for event in history:
        params = _merge_params(params, event.params)
        if terminal is not None and (
            (event.state == "pending" and event.at > terminal.at)
            or event.state not in ("pending", terminal.state)
        ):
            raise InputError("CONFLICTING_EFFECT", "Invalid transition after terminal state")
        if event.state != "pending" and terminal is None:
            terminal = event
    return replace(terminal or first, operation_id=operation_id, attempt_id=origin, params=params)


def _index_attempts(rows: tuple[Attempt, ...]) -> dict[str, Attempt]:
    """Redelivery can repeat an event or publish a new copy of one dispatch."""
    attempts: dict[str, Attempt] = {}
    for dispatch in _unique(rows):
        previous = attempts.setdefault(dispatch.attempt_id, dispatch)
        if replace(dispatch, event_id=previous.event_id) != previous:
            raise InputError("CONFLICTING_ATTEMPT", "One dispatch ID has multiple definitions")
    return attempts


def _dispatch_links(attempts: dict[str, Attempt], effects: list[Effect]) -> dict[str, str]:
    """Validate all dispatch-to-operation links before propagating any of them."""
    links = {key: attempt.operation_id for key, attempt in attempts.items()}
    for effect in effects:
        key, operation = effect.attempt_id, effect.operation_id
        if key is None or operation is None:
            continue
        if links.setdefault(key, operation) != operation:
            raise InputError("CONFLICTING_LINK", "One dispatch identifies two operations")
    return links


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

    attempts = _index_attempts(evidence.attempts)
    for dispatch in attempts.values():
        op = ops.setdefault(dispatch.operation_id, Operation(dispatch.operation_id))
        op.attempts[dispatch.attempt_id] = dispatch

    histories: dict[str, list[Effect]] = defaultdict(list)
    observations: list[Effect] = []
    for event in _unique(evidence.effects):
        if event.effect_id is None:
            observations.append(event)
        else:
            histories[event.effect_id].append(event)
    # A provider may expose each half of a link in a different notification.
    # A trusted pair then identifies sibling effects from the same dispatch,
    # even if the gateway export is missing. It never creates a gateway record.
    effects = [_resolve(histories[key]) for key in sorted(histories)]
    effects.extend(observations)
    links = _dispatch_links(attempts, effects)
    unlinked: list[Effect] = []
    for effect in effects:
        if effect.operation_id is None and effect.attempt_id is not None:
            effect = replace(effect, operation_id=links.get(effect.attempt_id))
        if effect.operation_id is None:
            unlinked.append(effect)
        else:
            op = ops.setdefault(effect.operation_id, Operation(effect.operation_id))
            op.effects.append(effect)
    return Index(
        ops, grants, revoked, unlinked,
        first_events={key: history[0] for key, history in histories.items()},
        missing_origin=any(row.attempt_id is None for row in unlinked),
    )
