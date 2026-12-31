"""Bind a LangGraph interrupt to an independently reviewed direct grant."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from ._review import DEFAULT_POLICY, Record, _field, _review_scope, _ReviewedAction
from .inputs import _id, _params
from .models import ActionParams, Attempt, Grant, InputError, Policy, Scope


@dataclass(frozen=True, slots=True)
class InterruptBinding(_ReviewedAction):
    """Server-side association for a single interrupt in an authenticated thread."""

    thread_id: str
    interrupt_id: str

    def dispatch(
        self,
        *,
        thread_id: str,
        interrupt_id: str,
        event_id: str,
        attempt_id: str,
        at: datetime | str,
        actor_id: str,
        params: ActionParams | Record,
        run_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> Attempt:
        """Map one observed gateway dispatch after the graph resumes."""
        if (
            _id(thread_id, "thread_id") != self.thread_id
            or _id(interrupt_id, "interrupt_id") != self.interrupt_id
        ):
            raise InputError("INTERRUPT_MISMATCH", "Dispatch does not match the reviewed interrupt")
        return self._dispatch(
            event_id=event_id, attempt_id=attempt_id, at=at, actor_id=actor_id,
            params=params, run_id=run_id, idempotency_key=idempotency_key,
        )


def bind_interrupt(
    interruption: object,
    *,
    grant: Grant | Record,
    scope: Scope | Record,
    thread_id: str,
    policy: Policy | Record = DEFAULT_POLICY,
) -> InterruptBinding:
    """Compare the proposed interrupt value to an external decision before resume.

    Use the thread ID from the trusted runner configuration. The application
    controls checkpoint selection, review, persistence and actual dispatch.
    """
    window, decision, profile = _review_scope(scope, grant, policy)
    thread = _id(thread_id, "thread_id")
    interrupt_id = _id(_field(interruption, "id"), "interrupt.id")
    request = _field(interruption, "value")
    if not isinstance(request, Mapping):
        raise InputError("INVALID_INTERRUPT", "Expected an action in interrupt.value")
    if _params(request, "interrupt.value", profile=profile) != decision.params:
        raise InputError("SDK_GRANT_MISMATCH", "Proposed action differs from the grant")
    return InterruptBinding(window, decision, thread, interrupt_id, profile=profile)
