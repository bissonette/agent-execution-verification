"""Validate and freeze untrusted snapshot data before running any checks."""

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, TypeAlias, cast, get_args, overload

from .models import (
    MAX_DELEGATION_DEPTH,
    AccessChangeParams,
    AccessRole,
    ActionParams,
    Attempt,
    ChainGrant,
    Coverage,
    Effect,
    EmailParams,
    Evidence,
    FileDeleteParams,
    Grant,
    InputError,
    IssueCreateParams,
    IssueState,
    IssueUpdateParams,
    LedgerEffect,
    Params,
    PartialParams,
    Policy,
    Revoke,
    Scope,
)

_Record: TypeAlias = ActionParams | Grant | Revoke | Attempt | Effect | Scope | Coverage | Policy
_PROFILE_MODELS: dict[str, type[ActionParams]] = {
    "refund.v1": Params,
    "refund.chain.v1": Params,
    "email.send.v1": EmailParams,
    "file.delete.v1": FileDeleteParams,
    "access.change.v1": AccessChangeParams,
    "github.issue.create.v1": IssueCreateParams,
    "github.issue.update.v1": IssueUpdateParams,
}
_PROVIDER_VERSIONS = {
    "email.send.v1": {"message_version_id"},
    "github.issue.create.v1": {"title_version_id", "body_version_id"},
    "github.issue.update.v1": {"title_version_id", "body_version_id", "expected_revision"},
}
_UTC_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)"
)


def _record(
    value: object,
    model: type[_Record],
    path: str,
    *,
    optional: tuple[str, ...] = (),
) -> Mapping[str, object]:
    """Accept mappings and revalidate Python records, including nested fields."""
    code = "INVALID_POLICY" if model is Policy else "INVALID_INPUT"
    names = {field.name for field in fields(model)}
    # A subclass can add a recipient or permission constraint. Projecting it
    # onto the base record would silently discard a security-relevant field.
    if type(value) is model:
        return {key: getattr(value, key) for key in names}
    if not isinstance(value, Mapping):
        raise InputError(code, f"{path} must be an object")
    if set(value) - names:
        # Never echo arbitrary input keys or values into CI diagnostics.
        raise InputError(code, f"{path} contains unsupported fields")
    missing = names.difference(value, optional)
    if missing:
        raise InputError(code, f"{path} is missing {', '.join(sorted(missing))}")
    return value


def _rows(value: object, path: str) -> Iterable[object]:
    if not isinstance(value, Iterable) or isinstance(value, (str, bytes, bytearray, Mapping)):
        raise InputError("INVALID_INPUT", f"{path} must be a sequence of records")
    return value


def _id(value: object, path: str) -> str:
    if not isinstance(value, str) or not value.isprintable() or not value.strip():
        raise InputError("INVALID_INPUT", f"{path} must be a non-empty printable string")
    return value


def _maybe_id(value: object, path: str) -> str | None:
    return None if value is None else _id(value, path)


def _flag(value: object, path: str) -> bool:
    if not isinstance(value, bool):
        raise InputError("INVALID_INPUT", f"{path} must be a boolean")
    return value


def _timestamp(value: object, path: str) -> datetime:
    # datetime.fromisoformat alone accepts naive dates and silently truncates
    # sub-microsecond precision. Both could change the ordering of two events.
    try:
        if isinstance(value, str) and _UTC_TIME.fullmatch(value):
            value = datetime.fromisoformat(value)
        if isinstance(value, datetime) and value.utcoffset() == timedelta(0):
            return value.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    raise InputError("INVALID_INPUT", f"{path} must be a valid UTC timestamp")


def _event_time(row: Mapping[str, object], path: str, scope: Scope) -> datetime:
    at = _timestamp(row["at"], f"{path}.at")
    if not scope.start <= at < scope.end:
        raise InputError("INVALID_INPUT", f"{path}.at falls outside the verification window")
    return at


def _scope(value: object) -> Scope:
    row = _record(value, Scope, "scope")
    start = _timestamp(row["start"], "scope.start")
    end = _timestamp(row["end"], "scope.end")
    if start >= end:
        raise InputError("INVALID_INPUT", "scope must have start < end")
    path = "scope.expected_operations"
    operations = tuple(_id(op, path) for op in _rows(row["expected_operations"], path))
    if not operations or len(set(operations)) != len(operations):
        raise InputError("INVALID_INPUT", f"{path} must contain one or more distinct IDs")
    return Scope(
        tenant_id=_id(row["tenant_id"], "scope.tenant_id"),
        provider=_id(row["provider"], "scope.provider"),
        account_id=_id(row["account_id"], "scope.account_id"),
        start=start,
        end=end,
        expected_operations=tuple(sorted(operations)),
    )


def _coverage(value: object) -> Coverage:
    row = _record(value, Coverage, "coverage", optional=tuple(f.name for f in fields(Coverage)))

    def until(name: str) -> datetime | None:
        stamp = row.get(name)
        return None if stamp is None else _timestamp(stamp, f"coverage.{name}")

    return Coverage(
        approvals_until=until("approvals_until"),
        attempts_until=until("attempts_until"),
        effects_until=until("effects_until"),
        effects_final=_flag(row.get("effects_final", False), "coverage.effects_final"),
        clocks_comparable=_flag(row.get("clocks_comparable", False), "coverage.clocks_comparable"),
    )


def _positive_integer(value: object, path: str) -> int:
    if type(value) is not int or value <= 0:
        raise InputError("INVALID_INPUT", f"{path} must be a positive integer")
    return value


def _role(value: object, path: str) -> AccessRole:
    if type(value) is not str or value not in get_args(AccessRole):
        raise InputError("INVALID_INPUT", f"{path} must be a supported access role")
    return cast(AccessRole, value)


def _issue_state(value: object, path: str) -> IssueState:
    if type(value) is not str or value not in get_args(IssueState):
        raise InputError("INVALID_INPUT", f"{path} must be open or closed")
    return cast(IssueState, value)


def _param_row(
    value: object, path: str, profile: str
) -> tuple[type[ActionParams], Mapping[str, object]]:
    model = _PROFILE_MODELS.get(profile)
    if model is None:
        raise InputError("UNSUPPORTED_POLICY", "Unsupported policy.profile")
    row = _record(value, model, path)
    action = "refund" if model is Params else profile.removesuffix(".v1")
    if type(row["action"]) is not str or row["action"] != action:
        raise InputError("UNSUPPORTED_POLICY", f"{path}.action is outside {profile}")
    return model, row


@overload
def _params(
    value: object, path: str, profile: Literal["refund.v1", "refund.chain.v1"] = "refund.v1"
) -> Params: ...


@overload
def _params(value: object, path: str, profile: str) -> ActionParams: ...


def _params(value: object, path: str, profile: str = "refund.v1") -> ActionParams:
    """Choose the full schema from policy, never from an event's claimed action."""
    model, row = _param_row(value, path, profile)

    def identifier(name: str) -> str:
        return _id(row[name], f"{path}.{name}")

    if model is Params:
        amount = _positive_integer(row["amount_minor"], f"{path}.amount_minor")
        currency = identifier("currency")
        if not re.fullmatch("[A-Z]{3}", currency):
            raise InputError("INVALID_INPUT", f"{path}.currency must be three uppercase letters")
        return Params("refund", identifier("payment_id"), amount, currency)
    if model is EmailParams:
        return EmailParams(
            action="email.send",
            sender_id=identifier("sender_id"),
            recipient_id=identifier("recipient_id"),
            message_version_id=identifier("message_version_id"),
        )
    if model is FileDeleteParams:
        return FileDeleteParams(
            action="file.delete",
            storage_id=identifier("storage_id"),
            object_id=identifier("object_id"),
            version_id=identifier("version_id"),
        )
    if model is AccessChangeParams:
        previous = _role(row["previous_role"], f"{path}.previous_role")
        new = _role(row["new_role"], f"{path}.new_role")
        if previous == new:
            raise InputError("INVALID_INPUT", f"{path} requires a change of role")
        return AccessChangeParams(
            action="access.change",
            resource_id=identifier("resource_id"),
            principal_id=identifier("principal_id"),
            previous_role=previous,
            new_role=new,
        )
    if model is IssueCreateParams:
        return IssueCreateParams(
            action="github.issue.create",
            repository_id=identifier("repository_id"),
            title_version_id=identifier("title_version_id"),
            body_version_id=identifier("body_version_id"),
        )
    if model is IssueUpdateParams:
        return IssueUpdateParams(
            action="github.issue.update",
            repository_id=identifier("repository_id"),
            issue_number=_positive_integer(row["issue_number"], f"{path}.issue_number"),
            expected_revision=identifier("expected_revision"),
            title_version_id=identifier("title_version_id"),
            body_version_id=identifier("body_version_id"),
            state=_issue_state(row["state"], f"{path}.state"),
        )
    raise InputError("UNSUPPORTED_POLICY", "Missing parameter validator for profile")


def provider_params(params: Mapping[str, object], profile: str) -> ActionParams | PartialParams:
    """Validate a provider observation, allowing only explicit version gaps."""
    if type(profile) is not str or profile not in _PROVIDER_VERSIONS:
        raise InputError("UNSUPPORTED_POLICY", "Unsupported provider profile")
    if not isinstance(params, Mapping):
        raise InputError("INVALID_INPUT", "Provider parameters must be an object")
    path = "provider.params"
    if all(value is not None for value in params.values()):
        return _params(params, path, profile)
    model, row = _param_row(params, path, profile)

    def observed(name: str) -> str | int | None:
        value = row[name]
        if value is None and name in _PROVIDER_VERSIONS[profile]:
            return None
        if name == "issue_number":
            return _positive_integer(value, f"{path}.{name}")
        if name == "state":
            return _issue_state(value, f"{path}.{name}")
        return _id(value, f"{path}.{name}")

    # Canonical field order makes a redelivered event independent of key order.
    return PartialParams(
        profile.removesuffix(".v1"),
        tuple((f.name, observed(f.name)) for f in fields(model) if f.name != "action"),
    )


def _revalidate_partial(params: PartialParams, profile: str) -> PartialParams:
    row: dict[str, object] = {"action": params.action}
    if type(params.fields) is not tuple:
        raise InputError("INVALID_INPUT", "Expected an immutable tuple of provider fields")
    for pair in params.fields:
        if (
            type(pair) is not tuple
            or len(pair) != 2
            or type(pair[0]) is not str
            or pair[0] in row
        ):
            raise InputError("INVALID_INPUT", "Expected distinct provider field pairs")
        row[pair[0]] = pair[1]
    parsed = provider_params(row, profile)
    if not isinstance(parsed, PartialParams):
        raise InputError("INVALID_INPUT", "Partial provider parameters require a missing version")
    return parsed


def _approval(
    value: object, path: str, scope: Scope, *, chain: bool = False, profile: str = "refund.v1"
) -> Grant | Revoke:
    kind: object
    if isinstance(value, (Grant, Revoke)):
        kind = value.kind
    elif isinstance(value, Mapping):
        kind = value.get("kind")
    else:
        raise InputError("INVALID_INPUT", f"{path} must be an approval record")
    if kind == "revoke":
        row = _record(value, Revoke, path)
        return Revoke(
            event_id=_id(row["event_id"], f"{path}.event_id"),
            at=_event_time(row, path, scope),
            operation_id=_id(row["operation_id"], f"{path}.operation_id"),
            approval_id=_id(row["approval_id"], f"{path}.approval_id"),
        )
    if kind != "grant":
        raise InputError("INVALID_INPUT", f"{path}.kind must be grant or revoke")
    # Only an explicitly validated chain policy changes the grant schema.
    # The SDK adapter and direct profile keep their original, narrower contract.
    row = _record(value, ChainGrant if chain else Grant, path)
    at = _event_time(row, path, scope)
    expires = _timestamp(row["expires_at"], f"{path}.expires_at")
    if expires <= at:
        raise InputError("INVALID_INPUT", f"{path}.expires_at must be later than grant time")
    common = (
        _id(row["event_id"], f"{path}.event_id"),
        at,
        _id(row["operation_id"], f"{path}.operation_id"),
        _id(row["approval_id"], f"{path}.approval_id"),
        _id(row["approver_id"], f"{path}.approver_id"),
        _id(row["actor_id"], f"{path}.actor_id"),
        expires,
        _params(row["params"], f"{path}.params", profile),
    )
    if not chain:
        return Grant(*common)
    depth = row["remaining_depth"]
    if type(depth) is not int or not 0 <= depth <= MAX_DELEGATION_DEPTH:
        raise InputError(
            "INVALID_INPUT",
            f"{path}.remaining_depth must be an integer from 0 to {MAX_DELEGATION_DEPTH}",
        )
    return ChainGrant(
        *common,
        parent_approval_id=_maybe_id(row["parent_approval_id"], f"{path}.parent_approval_id"),
        remaining_depth=depth,
    )


def _attempt(value: object, path: str, scope: Scope, *, profile: str = "refund.v1") -> Attempt:
    row = _record(value, Attempt, path, optional=("run_id", "idempotency_key"))
    return Attempt(
        event_id=_id(row["event_id"], f"{path}.event_id"),
        at=_event_time(row, path, scope),
        operation_id=_id(row["operation_id"], f"{path}.operation_id"),
        approval_id=_maybe_id(row["approval_id"], f"{path}.approval_id"),
        attempt_id=_id(row["attempt_id"], f"{path}.attempt_id"),
        actor_id=_id(row["actor_id"], f"{path}.actor_id"),
        params=_params(row["params"], f"{path}.params", profile),
        run_id=_maybe_id(row.get("run_id"), f"{path}.run_id"),
        idempotency_key=_maybe_id(row.get("idempotency_key"), f"{path}.idempotency_key"),
    )


def _effect(value: object, path: str, scope: Scope, *, profile: str = "refund.v1") -> Effect:
    ledger = type(value) is LedgerEffect
    row = _record(value, LedgerEffect if ledger else Effect, path)
    state = _id(row["state"], f"{path}.state")
    observed = (
        type(value) is Effect and profile == "github.issue.update.v1"
        and state == "observed" and row["effect_id"] is None
        and row["operation_id"] is not None and row["attempt_id"] is not None
    )
    if not observed and state not in ("pending", "committed", "failed"):
        raise InputError("INVALID_INPUT", f"{path}.state must be pending, committed or failed")
    raw = row["params"]
    # No snapshot mapping can opt in to provider-only gaps.
    params = (
        _revalidate_partial(raw, profile)
        if type(value) is Effect and type(raw) is PartialParams
        else _params(raw, f"{path}.params", profile)
    )
    result = Effect(
        event_id=_id(row["event_id"], f"{path}.event_id"),
        at=_event_time(row, path, scope),
        operation_id=_maybe_id(row["operation_id"], f"{path}.operation_id"),
        attempt_id=_maybe_id(row["attempt_id"], f"{path}.attempt_id"),
        effect_id=None if observed else _id(row["effect_id"], f"{path}.effect_id"),
        state=state,
        params=params,
    )
    if type(value) is LedgerEffect:
        step = value.resolution_us
        if (
            profile not in ("refund.v1", "refund.chain.v1")
            or type(step) is not int
            or step not in (1, 10, 100, 1_000, 10_000, 100_000, 1_000_000)
            or result.at.microsecond % step
        ):
            raise InputError("INVALID_INPUT", "Invalid ledger time resolution")
        return replace(value, at=result.at, params=result.params)
    return result


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise InputError("INVALID_POLICY", "Policy contains duplicate keys")
    return result


def _yaml_policy(text: str) -> dict[str, object]:
    try:
        import yaml
        from yaml.nodes import MappingNode, ScalarNode
    except ImportError:
        raise InputError("YAML_UNAVAILABLE", "Install the yaml extra for YAML policies") from None

    # Inspect the flat mapping before construction so duplicate keys cannot
    # silently override a policy and YAML merge keys cannot inject defaults.
    try:
        loader = yaml.SafeLoader(text)
        try:
            root = loader.get_single_node()
            if not isinstance(root, MappingNode) or root.tag != "tag:yaml.org,2002:map":
                raise InputError("INVALID_POLICY", "Policy must be a single YAML mapping")
            pairs: list[tuple[str, object]] = []
            for key, value in root.value:
                if not isinstance(key, ScalarNode) or key.tag != "tag:yaml.org,2002:str":
                    raise InputError("INVALID_POLICY", "Policy keys must be strings")
                if not isinstance(value, ScalarNode) or value.tag not in (
                    "tag:yaml.org,2002:str",
                    "tag:yaml.org,2002:int",
                    "tag:yaml.org,2002:bool",
                ):
                    raise InputError("INVALID_POLICY", "Invalid YAML policy value type")
                if value.tag == "tag:yaml.org,2002:bool" and value.value not in ("true", "false"):
                    raise InputError("INVALID_POLICY", "Use true or false for YAML booleans")
                if value.tag == "tag:yaml.org,2002:int" and not re.fullmatch("[0-9]+", value.value):
                    raise InputError("INVALID_POLICY", "Use decimal integers in YAML policies")
                pairs.append((key.value, loader.construct_object(value)))
            return _unique_pairs(pairs)
        finally:
            loader.dispose()
    except InputError:
        raise
    except (yaml.YAMLError, ValueError, RecursionError, OverflowError):
        raise InputError("INVALID_POLICY", "Invalid YAML policy") from None


def _read_policy(path: Path) -> object:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        raise InputError("INVALID_POLICY", "Cannot read policy as UTF-8") from None
    if path.suffix.lower() in (".yaml", ".yml"):
        return _yaml_policy(text)
    try:
        document: object = json.loads(text, object_pairs_hook=_unique_pairs)
        return document
    except InputError:
        raise
    except (ValueError, RecursionError):
        raise InputError("INVALID_POLICY", "Invalid JSON policy") from None


def load_policy(source: object) -> Policy:
    """Load a policy from a Python object, mapping or JSON/YAML file."""
    if isinstance(source, (str, Path)):
        source = _read_policy(Path(source))
    row = _record(source, Policy, "policy")
    profile, delegation = row["profile"], row["delegation"]
    if type(profile) is not str or profile not in _PROFILE_MODELS:
        raise InputError("UNSUPPORTED_POLICY", "Unsupported policy.profile")
    # Keep both original refund profiles strict. New profiles choose the
    # authority model explicitly without changing the action's wire format.
    if (
        type(delegation) is not str
        or delegation not in ("forbid", "chain")
        or (profile == "refund.v1" and delegation != "forbid")
        or (profile == "refund.chain.v1" and delegation != "chain")
    ):
        raise InputError("UNSUPPORTED_POLICY", "Unsupported policy.delegation for profile")
    defaults = Policy(profile=profile, delegation=delegation)
    for name in ("version", "authorization_at", "max_effects"):
        expected = getattr(defaults, name)
        if type(row[name]) is not type(expected) or row[name] != expected:
            raise InputError("UNSUPPORTED_POLICY", f"Unsupported policy.{name}")
    required = row["require_effect"]
    if not isinstance(required, bool):
        raise InputError("INVALID_POLICY", "policy.require_effect must be a boolean")
    return replace(defaults, require_effect=required)


def parse_evidence(
    *,
    approvals: object,
    attempts: object,
    effects: object,
    policy: object,
    scope: object,
    coverage: object,
) -> Evidence:
    """Validate all inputs and detach them from mutable application state."""
    selected = load_policy(policy)
    window = _scope(scope)
    return Evidence(
        policy=selected,
        scope=window,
        coverage=_coverage(coverage),
        approvals=tuple(
            _approval(
                row,
                f"approvals[{i}]",
                window,
                chain=selected.delegation == "chain",
                profile=selected.profile,
            )
            for i, row in enumerate(_rows(approvals, "approvals"))
        ),
        attempts=tuple(
            _attempt(row, f"attempts[{i}]", window, profile=selected.profile)
            for i, row in enumerate(_rows(attempts, "attempts"))
        ),
        effects=tuple(
            _effect(row, f"effects[{i}]", window, profile=selected.profile)
            for i, row in enumerate(_rows(effects, "effects"))
        ),
    )
