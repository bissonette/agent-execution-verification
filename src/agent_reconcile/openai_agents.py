"""Bind an SDK tool interruption to independently issued, server-side evidence.

The SDK is optional. Only public attributes on ToolApprovalItem and ToolContext
are read. Neither a proposed call nor a model's response is a dispatch record.
"""

import json
from dataclasses import dataclass
from datetime import datetime

from ._review import Record, _field, _review_scope, _ReviewedAction
from .inputs import _id, _params
from .models import ActionParams, Attempt, Grant, InputError, Policy, Scope


def _bad_call() -> InputError:
    return InputError("INVALID_SDK_CALL", "Expected an unnamespaced function call")


def _unique_args(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _bad_call()
    return result


def _reviewed_params(arguments: object, decision: Grant, profile: str) -> ActionParams:
    if not isinstance(arguments, str):
        raise _bad_call()
    try:
        data = json.loads(arguments, object_pairs_hook=_unique_args)
    except (ValueError, RecursionError):
        raise _bad_call() from None
    if not isinstance(data, dict) or "action" in data:
        raise _bad_call()
    return _params(
        {"action": decision.params.action, **data}, "interruption.arguments", profile=profile
    )


@dataclass(frozen=True, slots=True)
class ToolBinding(_ReviewedAction):
    """One trusted association scoped to the application's stored checkpoint.

    Create this with bind_tool. A call ID is local to that checkpoint. The
    application must select the binding using its authenticated session and
    operation, never by looking up a model-supplied call ID globally.
    """

    tool_name: str
    call_id: str

    def dispatch(
        self,
        context: object,
        *,
        event_id: str,
        attempt_id: str,
        at: datetime | str,
        actor_id: str,
        params: ActionParams | Record,
        run_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> Attempt:
        """Map a gateway dispatch inside a function tool to an Attempt.

        The gateway supplies the actual outgoing parameters and actor. Keep a
        mismatch visible for verification. The caller owns durable logging.
        """
        if (
            _field(context, "tool_call_id") != self.call_id
            or _field(context, "tool_name") != self.tool_name
            or _field(context, "tool_namespace") is not None
        ):
            raise InputError("SDK_CALL_MISMATCH", "Tool context does not match the reviewed call")
        return self._dispatch(
            event_id=event_id, attempt_id=attempt_id, at=at, actor_id=actor_id,
            params=params, run_id=run_id, idempotency_key=idempotency_key,
        )


RefundBinding = ToolBinding


def bind_refund(
    interruption: object,
    *,
    grant: Grant | Record,
    scope: Scope | Record,
    tool_name: str = "issue_refund",
) -> RefundBinding:
    """Validate a ToolApprovalItem against an independent authorization record.

    This does not grant permission, mutate a RunState or dispatch any request.
    Only a local function tool with exactly three reviewed fields is supported.
    """
    return bind_tool(
        interruption, grant=grant, scope=scope, tool_name=tool_name, policy=Policy()
    )


def bind_tool(
    interruption: object,
    *,
    grant: Grant | Record,
    scope: Scope | Record,
    tool_name: str,
    policy: Policy | Record,
) -> ToolBinding:
    """Use a server-selected mapping from a tool name to a direct action profile."""
    window, decision, profile = _review_scope(scope, grant, policy)
    name = _id(tool_name, "tool_name")
    raw = _field(interruption, "raw_item")
    call_id = _field(interruption, "call_id")
    arguments = _field(interruption, "arguments")
    if (
        _field(interruption, "type") != "tool_approval_item"
        or _field(interruption, "tool_name") != name
        or _field(interruption, "tool_namespace") is not None
        or _field(raw, "type") != "function_call"
        or _field(raw, "name") != name
        or _field(raw, "namespace") is not None
        or _field(raw, "call_id") != call_id
        or _field(raw, "arguments") != arguments
    ):
        raise _bad_call()
    identifier = _id(call_id, "interruption.call_id")
    if _reviewed_params(arguments, decision, profile) != decision.params:
        raise InputError("SDK_GRANT_MISMATCH", "Proposed action differs from the grant")
    return ToolBinding(window, decision, name, identifier, profile=profile)
