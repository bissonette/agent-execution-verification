"""Join provider receipts to an independent inventory of expected events."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace

from ._provider import Observation
from ._review import Record, _adapter_policy
from .github import decode_github
from .inputs import _coverage, _id, _rows, _scope, provider_params
from .models import Coverage, Effect, InputError, Policy, Scope
from .ses import decode_ses, ses_event_id

_PROVIDERS = {
    "email.send.v1": "aws.ses",
    "github.issue.create.v1": "github",
    "github.issue.update.v1": "github",
}
_EXTRA_LINK_FIELDS: dict[str, set[str]] = {
    "email.send.v1": {"message_version_id"},
    "github.issue.create.v1": set(),
    "github.issue.update.v1": {"mutation_id", "previous_revision"},
}


@dataclass(frozen=True, slots=True)
class ProviderExport:
    """Pass effects and coverage together to verify_execution. Keep IDs private."""

    effects: tuple[Effect, ...]
    coverage: Coverage
    missing_event_ids: tuple[str, ...]
    unexpected_event_ids: tuple[str, ...]
    gaps: tuple[str, ...]


def _invalid_context() -> InputError:
    return InputError("INVALID_PROVIDER_CONTEXT", "Invalid evidence inventory or version registry")


def _version_map(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise _invalid_context()
    versions: dict[str, str] = {}
    seen: set[str] = set()
    for content, version in value.items():
        name = _id(version, "version_id")
        if not isinstance(content, str) or name in seen:
            raise _invalid_context()
        seen.add(name)
        versions[content] = name
    return versions


def _inventory(context: Record, profile: str) -> dict[str, dict[str, str]]:
    if not isinstance(context, Mapping):
        raise _invalid_context()
    allowed = {"links"} if profile == "email.send.v1" else {"links", "titles", "bodies"}
    if set(context) - allowed:
        raise _invalid_context()
    required = {"event_id", "operation_id", "attempt_id"}
    fields = required | _EXTRA_LINK_FIELDS[profile]
    links: dict[str, dict[str, str]] = {}
    for entry in _rows(context.get("links", ()), "links"):
        if not isinstance(entry, Mapping) or not required <= set(entry) <= fields:
            raise _invalid_context()
        link = {key: _id(value, "link field") for key, value in entry.items()}
        if link["event_id"] in links:
            raise _invalid_context()
        links[link["event_id"]] = link
    return links


def read_provider_events(
    events: Iterable[Record],
    *,
    scope: Scope | Record,
    policy: Policy | Record,
    coverage: Coverage | Record,
    context: Record,
) -> ProviderExport:
    """Import authenticated, account-partitioned SES or GitHub events offline.

    The caller owns transport verification and the independent receipt inventory.
    Missing links can only reduce the supplied coverage. Missing content versions
    do not erase evidence of a separate committed effect.
    """
    window, guarantees = _scope(scope), _coverage(coverage)
    profile = _adapter_policy(policy).profile
    if profile not in _PROVIDERS:
        raise InputError("UNSUPPORTED_POLICY", "No provider adapter for this profile")
    if _PROVIDERS[profile] != window.provider:
        raise InputError("PROVIDER_SCOPE_MISMATCH", "Profile and provider do not match")
    links = _inventory(context, profile)
    registry = {name: _version_map(context.get(name, {})) for name in ("titles", "bodies")}
    seen: dict[str, Observation] = {}
    receipts: dict[str, tuple[object, ...]] = {}
    effects: list[Effect] = []
    gaps: set[str] = set()
    for event in _rows(events, "events"):
        if not isinstance(event, Mapping):
            raise InputError("INVALID_PROVIDER_EVENT", "Expected an event object")
        if window.provider == "aws.ses":
            link = links.get(ses_event_id(event), {})
            row = decode_ses(event, link, window.account_id)
        else:
            link = links.get(_id(event.get("delivery_id"), "delivery_id"), {})
            row = decode_github(event, link, registry, window.account_id, profile)
        if not window.start <= row.at < window.end:
            raise InputError("INVALID_PROVIDER_EVENT", "Event falls outside the scope")
        if row.event_id in seen:
            if row != seen[row.event_id]:
                raise InputError("CONFLICTING_EVENT", "Inconsistent provider redelivery")
            continue
        seen[row.event_id] = row
        params = provider_params(row.params, profile)
        if row.effect_id is None:
            # Delivery IDs identify notifications. One mutation may emit several.
            gaps.add("MISSING_MUTATION_ID")
            if not link:
                continue
        else:
            # Compare raw issue identity even when a title or body has no version.
            # The reconciler combines complementary versions and validates links.
            identity = (row.at, *row.identity)
            if receipts.setdefault(row.effect_id, identity) != identity:
                raise InputError("CONFLICTING_EFFECT", "Conflicting provider receipts")
        effects.append(Effect(
            event_id=row.event_id,
            at=row.at,
            operation_id=link.get("operation_id"),
            attempt_id=link.get("attempt_id"),
            effect_id=row.effect_id,
            state="observed" if row.effect_id is None else "committed",
            params=params,
        ))

    missing = tuple(sorted(links.keys() - seen.keys()))
    unexpected = tuple(sorted(seen.keys() - links.keys()))
    if "links" not in context:
        gaps.add("MISSING_PROVIDER_INVENTORY")
    if missing:
        gaps.add("MISSING_PROVIDER_EVENTS")
    if unexpected:
        gaps.add("UNEXPECTED_PROVIDER_EVENTS")
    if gaps:
        guarantees = replace(guarantees, effects_until=None, effects_final=False)
    effects.sort(key=lambda effect: (effect.at, effect.event_id))
    return ProviderExport(tuple(effects), guarantees, missing, unexpected, tuple(sorted(gaps)))
