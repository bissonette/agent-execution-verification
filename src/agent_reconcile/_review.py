"""Shared validation at the review and gateway boundaries of direct-grant SDKs."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TypeAlias

from .inputs import _approval, _attempt, _scope
from .models import Attempt, Grant, InputError, Params, Scope

Record: TypeAlias = Mapping[str, object]


def _field(obj: object, key: str) -> object:
    if isinstance(obj, Mapping):
        return obj.get(key)
    return getattr(obj, key, None)


def _review_scope(scope: Scope | Record, grant: Grant | Record) -> tuple[Scope, Grant]:
    window = _scope(scope)
    decision = _approval(grant, "grant", window)
    if not isinstance(decision, Grant) or decision.operation_id not in window.expected_operations:
        raise InputError("GRANT_SCOPE_MISMATCH", "Expected a grant within the selected scope")
    return window, decision


@dataclass(frozen=True, slots=True)
class _ReviewedRefund:
    scope: Scope
    grant: Grant

    def _dispatch(
        self,
        *,
        event_id: str,
        attempt_id: str,
        at: datetime | str,
        actor_id: str,
        params: Params | Record,
        run_id: str | None,
        idempotency_key: str | None,
    ) -> Attempt:
        # Keep the actual actor and outgoing request, including any divergence.
        return _attempt(
            {
                "event_id": event_id,
                "at": at,
                "operation_id": self.grant.operation_id,
                "approval_id": self.grant.approval_id,
                "attempt_id": attempt_id,
                "actor_id": actor_id,
                "params": params,
                "run_id": run_id,
                "idempotency_key": idempotency_key,
            },
            "dispatch",
            self.scope,
        )
