"""Immutable records for an isolated refund verification run."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

MAX_DELEGATION_DEPTH = 8


class InputError(ValueError):
    """Malformed evidence or unsupported policy, distinct from a failed check."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class Params:
    action: str
    payment_id: str
    amount_minor: int
    currency: str


@dataclass(frozen=True, slots=True)
class Grant:
    event_id: str
    at: datetime
    operation_id: str
    approval_id: str
    approver_id: str
    actor_id: str
    expires_at: datetime
    params: Params
    kind: Literal["grant"] = "grant"


@dataclass(frozen=True, slots=True, kw_only=True)
class ChainGrant(Grant):
    """A grant in the opt-in chain profile. Roots explicitly declare no parent."""

    parent_approval_id: str | None
    remaining_depth: int


@dataclass(frozen=True, slots=True)
class Revoke:
    event_id: str
    at: datetime
    operation_id: str
    approval_id: str
    kind: Literal["revoke"] = "revoke"


@dataclass(frozen=True, slots=True)
class Attempt:
    event_id: str
    at: datetime
    operation_id: str
    approval_id: str | None
    attempt_id: str
    actor_id: str
    params: Params
    run_id: str | None = None
    idempotency_key: str | None = None


@dataclass(frozen=True, slots=True)
class Effect:
    event_id: str
    at: datetime
    operation_id: str | None
    attempt_id: str | None
    effect_id: str
    state: str
    params: Params


@dataclass(frozen=True, slots=True)
class Scope:
    tenant_id: str
    provider: str
    account_id: str
    start: datetime
    end: datetime
    expected_operations: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Coverage:
    """Omitted guarantees stay unknown, even for an apparently complete export."""

    approvals_until: datetime | None = None
    attempts_until: datetime | None = None
    effects_until: datetime | None = None
    effects_final: bool = False
    clocks_comparable: bool = False


@dataclass(frozen=True, slots=True)
class Policy:
    version: int = 1
    profile: str = "refund.v1"
    authorization_at: str = "dispatch"
    delegation: str = "forbid"
    max_effects: int = 1
    require_effect: bool = True


@dataclass(frozen=True, slots=True)
class Evidence:
    approvals: tuple[Grant | Revoke, ...]
    attempts: tuple[Attempt, ...]
    effects: tuple[Effect, ...]
    policy: Policy
    scope: Scope
    coverage: Coverage
