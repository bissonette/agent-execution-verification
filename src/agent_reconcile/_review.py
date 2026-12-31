"""Shared validation at the review and gateway boundaries of direct-grant SDKs."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import TypeAlias

from .inputs import _approval, _attempt, _scope, load_policy
from .models import ActionParams, Attempt, Grant, InputError, Policy, Scope

Record: TypeAlias = Mapping[str, object]
DEFAULT_POLICY = Policy()


def _field(obj: object, key: str) -> object:
    if isinstance(obj, Mapping):
        return obj.get(key)
    return getattr(obj, key, None)


def _adapter_policy(value: Policy | Record) -> Policy:
    # Data received by adapters must never be treated as a policy file path.
    if not isinstance(value, (Policy, Mapping)):
        raise InputError("INVALID_POLICY", "Adapters require an explicit policy object")
    return load_policy(value)


def _review_scope(
    scope: Scope | Record, grant: Grant | Record, policy: Policy | Record
) -> tuple[Scope, Grant, str]:
    selected = _adapter_policy(policy)
    if selected.delegation != "forbid":
        raise InputError("UNSUPPORTED_POLICY", "SDK review bindings require direct grants")
    window = _scope(scope)
    decision = _approval(grant, "grant", window, profile=selected.profile)
    if not isinstance(decision, Grant) or decision.operation_id not in window.expected_operations:
        raise InputError("GRANT_SCOPE_MISMATCH", "Expected a grant within the selected scope")
    return window, decision, selected.profile


@dataclass(frozen=True, slots=True)
class _ReviewedAction:
    scope: Scope
    grant: Grant
    profile: str = field(default="refund.v1", kw_only=True)

    def _dispatch(
        self,
        *,
        event_id: str,
        attempt_id: str,
        at: datetime | str,
        actor_id: str,
        params: ActionParams | Record,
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
            profile=self.profile,
        )
