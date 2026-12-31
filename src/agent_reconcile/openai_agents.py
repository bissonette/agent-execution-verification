"""Bind an SDK refund interruption to independently issued, server-side evidence.

The SDK is optional. Only public attributes on ToolApprovalItem and ToolContext
are read. Neither a proposed call nor a model's response is a dispatch record.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TypeAlias

from .inputs import _approval, _attempt, _id, _params, _scope
from .models import Attempt, Grant, InputError, Params, Scope

Record: TypeAlias = Mapping[str, object]


def _bad_call() -> InputError:
    return InputError("INVALID_SDK_CALL", "Expected an unnamespaced refund function call")


def _field(obj: object, key: str) -> object:
    if isinstance(obj, Mapping):
        return obj.get(key)
    return getattr(obj, key, None)


def _unique_args(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _bad_call()
    return result


def _reviewed_params(arguments: object) -> Params:
    if not isinstance(arguments, str):
        raise _bad_call()
    try:
        data = json.loads(arguments, object_pairs_hook=_unique_args)
    except (ValueError, RecursionError):
        raise _bad_call() from None
    if not isinstance(data, dict) or set(data) != {"payment_id", "amount_minor", "currency"}:
        raise _bad_call()
    return _params({"action": "refund", **data}, "interruption.arguments")


@dataclass(frozen=True, slots=True)
class RefundBinding:
    """One trusted association scoped to the application's stored checkpoint.

    Create this with bind_refund. A call ID is local to that checkpoint. The
    application must select the binding using its authenticated session and
    operation, never by looking up a model-supplied call ID globally.
    """

    scope: Scope
    grant: Grant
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
        params: Params | Record,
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
    window = _scope(scope)
    decision = _approval(grant, "grant", window)
    if not isinstance(decision, Grant) or decision.operation_id not in window.expected_operations:
        raise InputError("GRANT_SCOPE_MISMATCH", "Expected a grant within the selected scope")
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
    if _reviewed_params(arguments) != decision.params:
        raise InputError("SDK_GRANT_MISMATCH", "Proposed refund differs from the grant")
    return RefundBinding(window, decision, name, identifier)
