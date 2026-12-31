"""Immutable records for one isolated action verification run."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, TypeAlias

MAX_DELEGATION_DEPTH = 8


class InputError(ValueError):
    """Malformed evidence or unsupported policy, distinct from a failed check."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class Params:
    """Original refund parameters shared by both refund profiles."""

    action: str
    payment_id: str
    amount_minor: int
    currency: str


@dataclass(frozen=True, slots=True)
class EmailParams:
    action: Literal["email.send"]
    sender_id: str
    recipient_id: str
    message_version_id: str


@dataclass(frozen=True, slots=True)
class FileDeleteParams:
    action: Literal["file.delete"]
    storage_id: str
    object_id: str
    version_id: str


AccessRole: TypeAlias = Literal["none", "viewer", "editor", "admin"]


@dataclass(frozen=True, slots=True)
class AccessChangeParams:
    action: Literal["access.change"]
    resource_id: str
    principal_id: str
    previous_role: AccessRole
    new_role: AccessRole


@dataclass(frozen=True, slots=True)
class IssueCreateParams:
    action: Literal["github.issue.create"]
    repository_id: str
    title_version_id: str
    body_version_id: str


IssueState: TypeAlias = Literal["open", "closed"]


@dataclass(frozen=True, slots=True)
class IssueUpdateParams:
    action: Literal["github.issue.update"]
    repository_id: str
    issue_number: int
    expected_revision: str
    title_version_id: str
    body_version_id: str
    state: IssueState


ActionParams: TypeAlias = (
    Params
    | EmailParams
    | FileDeleteParams
    | AccessChangeParams
    | IssueCreateParams
    | IssueUpdateParams
)


@dataclass(frozen=True, slots=True)
class Grant:
    event_id: str
    at: datetime
    operation_id: str
    approval_id: str
    approver_id: str
    actor_id: str
    expires_at: datetime
    params: ActionParams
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
    params: ActionParams
    run_id: str | None = None
    idempotency_key: str | None = None


@dataclass(frozen=True, slots=True)
class PartialParams:
    """Provider observations only. Each unavailable version has an explicit None."""

    action: str
    fields: tuple[tuple[str, str | int | None], ...]


@dataclass(frozen=True, slots=True)
class Effect:
    event_id: str
    at: datetime
    operation_id: str | None
    attempt_id: str | None
    effect_id: str | None  # Only an observed GitHub update may lack mutation identity.
    state: str
    params: ActionParams | PartialParams


@dataclass(frozen=True, slots=True)
class LedgerEffect(Effect):
    """The provider's creation timestamp is the lower bound of a time interval."""

    resolution_us: int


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
