"""Replay one approved email across OpenAI Agents and LangGraph, entirely offline.

Run python -m examples.email_handoff with both framework extras installed.
The synthetic mail provider writes receipts only to a temporary SQLite database.
"""

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, TypedDict

from agent_reconcile import Attempt, EmailParams, verify_execution
from agent_reconcile.langgraph import InterruptBinding, bind_interrupt
from agent_reconcile.openai_agents import ToolBinding, bind_tool

from .action_replay import TARGETS, _send
from .refund_restart import _empty_snapshot, _grant

OPERATION = "op-email.send-17"
ORIGINAL_KEY = "key-17"


def _decision(*, retry: bool) -> dict[str, Any]:
    """The application approves a fixed message independently of either proposal."""
    message = EmailParams("email.send", "mailbox-3", "contact-8", "message-v2")
    grant = {**_grant(), "operation_id": OPERATION, "params": asdict(message)}
    if retry:
        grant.update(
            event_id="g2", at="2026-01-15T12:01:30Z", approval_id="ap-2",
            approver_id="staff-4", actor_id="recovery-2",
        )
    return grant


def _deliver(db: Path, evidence: dict[str, Any], attempt: Attempt) -> str:
    """Both workers use the same gateway and the same deduplicating provider."""
    outgoing = {**asdict(attempt), "at": attempt.at.isoformat().replace("+00:00", "Z")}
    evidence["attempts"].append(outgoing)
    return _send(db, outgoing, len(evidence["attempts"]), deduplicate=True)


async def _first_send(db: Path, evidence: dict[str, Any]) -> None:
    from agents import Agent, RunConfig, Runner, function_tool
    from agents.testing import ScriptedModel, function_call
    from agents.tool_context import ToolContext

    binding: ToolBinding | None = None

    @function_tool(needs_approval=True, failure_error_function=None)
    async def send_email(
        ctx: ToolContext[None], sender_id: str, recipient_id: str, message_version_id: str
    ) -> str:
        """Send a specific version of a message to the selected recipient."""
        if binding is None:
            raise RuntimeError("The initial worker requires a reviewed grant")
        attempt = binding.dispatch(
            ctx, event_id="d1", attempt_id="try-1", at="2026-01-15T12:01:00Z",
            actor_id="support-1", run_id="run-A", idempotency_key=ORIGINAL_KEY,
            params=EmailParams("email.send", sender_id, recipient_id, message_version_id),
        )
        return _deliver(db, evidence, attempt)

    call = function_call("send_email", TARGETS["email.send"].copy(), call_id="call_mail_17")
    agent = Agent(
        name="Support", model=ScriptedModel([[call]]), tools=[send_email],
        tool_use_behavior="stop_on_first_tool",
    )
    config = RunConfig(tracing_disabled=True)
    paused = await Runner.run(agent, "Send the reviewed message.", run_config=config)
    (item,) = paused.interruptions
    grant = _decision(retry=False)
    binding = bind_tool(
        item, tool_name="send_email", grant=grant,
        scope=evidence["scope"], policy=evidence["policy"],
    )
    evidence["approvals"].append(grant)
    state = paused.to_state()
    state.approve(item)
    # The worker finishes, but the coordinator loses its reply before saving the receipt.
    await Runner.run(agent, state, run_config=config)
    if len(evidence["attempts"]) != 1:
        raise RuntimeError("Expected one completed SDK dispatch before recovery")


class _MailState(TypedDict, total=False):
    request: dict[str, Any]
    receipt: str


def _retry(db: Path, evidence: dict[str, Any], key: str) -> None:
    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import Command, interrupt
    from langsmith import tracing_context

    binding: InterruptBinding | None = None

    def resend(state: _MailState, config: RunnableConfig) -> _MailState:
        # All side effects come after the interrupt, which re-enters this node.
        decision = interrupt(state["request"])
        if binding is None or decision["approved"] is not True:
            raise RuntimeError("The recovery worker requires a fresh approval")
        attempt = binding.dispatch(
            thread_id=config["configurable"]["thread_id"], interrupt_id=decision["interrupt_id"],
            event_id="d2", attempt_id="try-2", at="2026-01-15T12:02:00Z",
            actor_id="recovery-2", run_id="run-B", idempotency_key=key,
            params=state["request"],
        )
        return {"receipt": _deliver(db, evidence, attempt)}

    with tracing_context(enabled=False):
        builder = StateGraph(_MailState)
        builder.add_node("resend", resend)
        builder.add_edge(START, "resend")
        builder.add_edge("resend", END)
        graph = builder.compile(checkpointer=InMemorySaver())
        config: RunnableConfig = {"configurable": {"thread_id": "mail-recovery-17"}}
        request = {"action": "email.send", **TARGETS["email.send"]}
        paused = graph.invoke({"request": request}, config, version="v2")
        (item,) = paused.interrupts
        grant = _decision(retry=True)
        binding = bind_interrupt(
            item, thread_id=config["configurable"]["thread_id"], grant=grant,
            scope=evidence["scope"], policy=evidence["policy"],
        )
        evidence["approvals"].append(grant)
        resume = Command(resume={item.id: {"approved": True, "interrupt_id": item.id}})
        result = graph.invoke(resume, config, version="v2")
        if result.interrupts or not result.value.get("receipt") or len(evidence["attempts"]) != 2:
            raise RuntimeError("Expected one completed LangGraph retry")


async def snapshot(*, rotate_key: bool) -> dict[str, Any]:
    """Change only the retry key. Count sends using the provider's committed receipts."""
    evidence = _empty_snapshot(partial=False)
    evidence["scope"].update(
        provider="demo-email", account_id="workspace-9", expected_operations=[OPERATION]
    )
    evidence["policy"]["profile"] = "email.send.v1"
    with TemporaryDirectory() as directory:
        db = Path(directory) / "provider.sqlite"
        with closing(sqlite3.connect(db)) as provider, provider:
            provider.execute("CREATE TABLE receipts (token TEXT UNIQUE, at TEXT, event TEXT)")
        await _first_send(db, evidence)
        key = "key-18" if rotate_key else ORIGINAL_KEY
        await asyncio.to_thread(_retry, db, evidence, key)
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as reader:
            rows = reader.execute("SELECT event FROM receipts ORDER BY at")
            evidence["effects"] = [json.loads(row[0]) for row in rows]
    return evidence


async def main() -> None:
    for rotate in (False, True):
        evidence = await snapshot(rotate_key=rotate)
        report = verify_execution(**evidence)
        receipts = report.operations[0].min_committed
        reasons = ", ".join(report.reason_codes) or "none"
        label = "rotated" if rotate else "reused"
        print(f"Key {label:7}  {report.verdict:4}  receipts={receipts}  findings={reasons}")


if __name__ == "__main__":
    if not all(find_spec(name) for name in ("agents", "langgraph")):
        raise SystemExit('Install both SDKs with python -m pip install -e ".[openai,langgraph]"')
    asyncio.run(main())
