"""Decode an already verified GitHub issues delivery and its trusted linkage."""

from collections.abc import Mapping

from ._provider import Observation
from .inputs import _id, _maybe_id, _positive_integer, _timestamp
from .models import InputError


def _invalid() -> InputError:
    return InputError("INVALID_GITHUB_EVENT", "Invalid GitHub issues delivery or link")


def _object(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise _invalid()
    return value


def _version(catalog: object, text: str | None) -> str | None:
    # Missing text, an empty body and a previously unseen body are distinct inputs.
    versions = _object(catalog)
    if text is None or text not in versions:
        return None
    return _id(versions[text], "GitHub content version")


def decode_github(
    event: Mapping[str, object],
    link: Mapping[str, object],
    context: Mapping[str, object],
    account_id: str,
    profile: str,
) -> Observation:
    """Keep delivery identity, issue identity and update identity separate.

    The application supplies exact text-to-version maps and durable mutation
    references. Neither delivery IDs nor timestamps identify a unique edit.
    """
    if profile not in ("github.issue.create.v1", "github.issue.update.v1"):
        raise InputError("UNSUPPORTED_POLICY", "Expected a GitHub issues profile")
    create = profile == "github.issue.create.v1"
    if not isinstance(event, Mapping) or event.get("event") != "issues":
        raise _invalid()
    if not isinstance(context, Mapping) or not isinstance(link, Mapping):
        raise _invalid()
    delivery = _id(event.get("delivery_id"), "GitHub delivery_id")
    if link and link.get("event_id") != delivery:
        raise _invalid()
    if create and ("mutation_id" in link or "previous_revision" in link):
        raise _invalid()

    payload = _object(event.get("payload"))
    issue = _object(payload.get("issue"))
    if "pull_request" in issue or "pull_request" in payload:
        raise _invalid()
    action = payload.get("action")
    allowed = ("opened",) if create else ("edited", "closed", "reopened")
    if not isinstance(action, str) or action not in allowed:
        raise _invalid()
    state = issue.get("state")
    if state not in ("open", "closed"):
        raise _invalid()
    if action != "edited" and state != ("closed" if action == "closed" else "open"):
        raise _invalid()

    repo = _object(payload.get("repository"))
    owner = _object(repo.get("owner"))
    owner_id = _positive_integer(owner.get("id"), "repository.owner.id")
    repo_id = _positive_integer(repo.get("id"), "repository.id")
    issue_id = _positive_integer(issue.get("id"), "issue.id")
    number = _positive_integer(issue.get("number"), "issue.number")
    try:
        owner_key, repo_key, issue_key = str(owner_id), str(repo_id), str(issue_id)
    except ValueError:
        raise _invalid() from None
    if account_id != owner_key:
        raise InputError("PROVIDER_SCOPE_MISMATCH", "Repository owner is outside the account")

    title = issue.get("title")
    body = issue.get("body")
    if not isinstance(title, str) or not title.strip() or "body" not in issue:
        raise _invalid()
    if body is not None and not isinstance(body, str):
        raise _invalid()
    created, updated = issue.get("created_at"), issue.get("updated_at")
    if not isinstance(created, str) or not isinstance(updated, str):
        raise _invalid()
    opened_at = _timestamp(created, "issue.created_at")
    updated_at = _timestamp(updated, "issue.updated_at")
    if updated_at < opened_at:
        raise _invalid()

    params: dict[str, object] = {
        "action": profile.removesuffix(".v1"),
        "repository_id": repo_key,
        "title_version_id": _version(context.get("titles"), title),
        "body_version_id": _version(context.get("bodies"), body),
    }
    identity = (issue_id, number, title, body)
    if create:
        return Observation(delivery, opened_at, issue_key, params, identity, action)
    params.update(
        issue_number=number,
        expected_revision=_maybe_id(link.get("previous_revision"), "link.previous_revision"),
        state=state,
    )
    mutation = _maybe_id(link.get("mutation_id"), "link.mutation_id")
    return Observation(delivery, updated_at, mutation, params, identity, action)
