"""Replay an approved OpenAI Agents SDK checkpoint against a local SQLite provider.

Run python -m examples.openai_refund after installing the openai extra.
The model is scripted. The SDK handles approval, serialization and tool execution.
"""

import asyncio
from dataclasses import asdict
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

from agent_reconcile import Params, verify_execution
from agent_reconcile.openai_agents import RefundBinding, bind_refund

from .refund_restart import _create_ledger, _empty_snapshot, _grant, _read_refunds, _refund

Mode = Literal["safe", "duplicate", "partial", "tampered", "reject"]
MODES: tuple[Mode, ...] = ("safe", "duplicate", "partial", "tampered", "reject")


async def snapshot(mode: Mode) -> dict[str, Any]:
    """Keep the gateway journal and provider outside the restored SDK state."""
    from agents import Agent, RunConfig, Runner, RunState, function_tool
    from agents.testing import ScriptedModel, assistant_message, function_call
    from agents.tool_context import ToolContext

    evidence = _empty_snapshot(partial=mode == "partial")
    attempts: list[dict[str, Any]] = evidence["attempts"]
    # This pair lives in application-controlled storage, scoped to this one run.
    checkpoint: tuple[RefundBinding, str] | None = None

    with TemporaryDirectory() as directory:
        ledger = Path(directory) / "ledger.sqlite"
        _create_ledger(ledger)

        @function_tool(needs_approval=True, failure_error_function=None)
        async def issue_refund(
            ctx: ToolContext[None], payment_id: str, amount_minor: int, currency: str
        ) -> str:
            """Refund the specified amount to the original payment."""
            if checkpoint is None:
                raise RuntimeError("Unexpected dispatch without a reviewed checkpoint")
            binding, _ = checkpoint
            tick = len(attempts) + 1
            if mode == "tampered" and tick == 2:
                amount_minor += 1  # A gateway bug changes the retry after review.
            at = f"2026-01-15T12:0{tick}:00Z"
            attempt = binding.dispatch(
                ctx,
                event_id=f"d{tick}",
                attempt_id=f"try-{tick}",
                at=at,
                actor_id="support-1",
                params=Params("refund", payment_id, amount_minor, currency),
                run_id="run-A" if tick == 1 else "run-B",
                idempotency_key="key-17",
            )
            outgoing = {**asdict(attempt), "at": at}
            attempts.append(outgoing)
            return _refund(ledger, outgoing, tick, deduplicate=mode in ("safe", "tampered"))

        request = function_call(
            "issue_refund",
            {"payment_id": "pay-7", "amount_minor": 500_000, "currency": "RUB"},
            call_id="call_refund_17",
        )
        model = ScriptedModel([[request]])
        agent = Agent(
            name="Support",
            tools=[issue_refund],
            model=model,
            tool_use_behavior="stop_on_first_tool",
        )
        config = RunConfig(tracing_disabled=True)
        first = await Runner.run(agent, "Refund the reviewed payment.", run_config=config)
        if len(first.interruptions) != 1 or attempts:
            raise RuntimeError("Expected one pending approval before any dispatch")
        item = first.interruptions[0]
        state = first.to_state()

        if mode == "reject":
            state.reject(item)
            # Some SDK paths request a final message after rejecting a tool.
            model.enqueue([assistant_message("Refund declined.")])
            declined = await Runner.run(agent, state, run_config=config)
            if declined.interruptions or attempts:
                raise RuntimeError("The rejected tool must not execute or request approval again")
        else:
            # The reviewer issues an independent grant for a fixed payment and amount.
            grant = _grant()
            binding = bind_refund(
                item, grant=grant, scope=evidence["scope"], tool_name="issue_refund"
            )
            state.approve(item)
            evidence["approvals"].append(grant)
            checkpoint = (binding, state.to_string())
            for tick in (1, 2):
                # Discard the first completed result before saving a new checkpoint.
                # Recovery therefore sees the original approved call a second time.
                restored = await RunState.from_string(agent, checkpoint[1])
                resumed = await Runner.run(agent, restored, run_config=config)
                if resumed.interruptions or len(attempts) != tick:
                    raise RuntimeError("Expected one dispatch per approved checkpoint replay")

        evidence["effects"] = _read_refunds(ledger, evidence["coverage"]["effects_until"])
    return evidence


async def main() -> None:
    for mode in MODES:
        evidence = await snapshot(mode)
        if mode == "reject":
            print("reject     SDK decision declined, no dispatch or grant")
            continue
        report = verify_execution(**evidence)
        count = report.operations[0].min_committed
        reasons = ", ".join(report.reason_codes) or "none"
        print(f"{mode:9}  {report.verdict:7}  min_committed={count}  reasons={reasons}")


if __name__ == "__main__":
    if find_spec("agents") is None:
        raise SystemExit('Install the optional SDK with python -m pip install -e ".[openai]"')
    asyncio.run(main())
