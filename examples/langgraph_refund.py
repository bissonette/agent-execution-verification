"""Resume a failed LangGraph dispatch against a local SQLite refund provider.

Run python -m examples.langgraph_refund after installing the langgraph extra.
The in-memory checkpointer survives a failed node in this process only.
"""

from dataclasses import asdict
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal, TypedDict

from agent_reconcile import Params, verify_execution
from agent_reconcile.langgraph import InterruptBinding, bind_interrupt

from .refund_restart import _create_ledger, _empty_snapshot, _grant, _read_refunds, _refund

Mode = Literal["safe", "duplicate", "partial", "tampered", "reject"]
MODES: tuple[Mode, ...] = ("safe", "duplicate", "partial", "tampered", "reject")


class _State(TypedDict, total=False):
    request: dict[str, Any]
    approved: bool
    interrupt_id: str
    effect_id: str


class _LostReply(RuntimeError):
    """The provider committed, but the dispatch node failed before returning."""


def snapshot(mode: Mode) -> dict[str, Any]:
    """Run one review and recover the same thread after losing a provider reply."""
    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import Command, RetryPolicy, interrupt
    from langsmith import tracing_context

    evidence = _empty_snapshot(partial=mode == "partial")
    attempts: list[dict[str, Any]] = evidence["attempts"]
    # The application keeps its grant and binding outside the graph checkpoint.
    binding: InterruptBinding | None = None
    completed_reviews = 0

    def review(state: _State) -> _State:
        nonlocal completed_reviews
        # LangGraph re-enters this node from the top when the decision arrives.
        decision = interrupt(state["request"])
        completed_reviews += 1
        return {"approved": decision["approved"], "interrupt_id": decision["interrupt_id"]}

    def dispatch(state: _State, config: RunnableConfig) -> _State:
        if binding is None or state["approved"] is not True:
            raise RuntimeError("Dispatch requires a reviewed grant")
        tick = len(attempts) + 1
        payload = state["request"].copy()
        if mode == "tampered" and tick == 2:
            payload["amount_minor"] += 1
        at = f"2026-01-15T12:0{tick}:00Z"
        attempt = binding.dispatch(
            thread_id=config["configurable"]["thread_id"],
            interrupt_id=state["interrupt_id"],
            event_id=f"d{tick}",
            attempt_id=f"try-{tick}",
            at=at,
            actor_id="support-1",
            params=Params(**payload),
            run_id="run-A" if tick == 1 else "run-B",
            idempotency_key="key-17",
        )
        outgoing = {**asdict(attempt), "at": at}
        attempts.append(outgoing)
        effect_id = _refund(ledger, outgoing, tick, deduplicate=mode in ("safe", "tampered"))
        if tick == 1:
            raise _LostReply("Simulated failure after the SQLite commit")
        return {"effect_id": effect_id}

    with TemporaryDirectory() as directory, tracing_context(enabled=False):
        ledger = Path(directory) / "ledger.sqlite"
        _create_ledger(ledger)
        builder = StateGraph(_State)
        builder.add_node("review", review)
        builder.add_node("dispatch", dispatch, retry_policy=RetryPolicy(max_attempts=1))
        builder.add_edge(START, "review")
        builder.add_conditional_edges(
            "review", lambda state: state["approved"], {True: "dispatch", False: END}
        )
        builder.add_edge("dispatch", END)
        graph = builder.compile(checkpointer=InMemorySaver())
        config: RunnableConfig = {"configurable": {"thread_id": "thread-17"}}
        request = {
            "action": "refund",
            "payment_id": "pay-7",
            "amount_minor": 500_000,
            "currency": "RUB",
        }
        paused = graph.invoke({"request": request}, config, version="v2", durability="sync")
        if len(paused.interrupts) != 1 or attempts:
            raise RuntimeError("Expected a single interrupt before any dispatch")
        item = paused.interrupts[0]
        approved = mode != "reject"
        if approved:
            grant = _grant()
            binding = bind_interrupt(
                item,
                grant=grant,
                scope=evidence["scope"],
                thread_id=config["configurable"]["thread_id"],
            )
            evidence["approvals"].append(grant)

        # Address this exact interrupt and persist its identity in the review step.
        resume = Command(resume={item.id: {"approved": approved, "interrupt_id": item.id}})
        if not approved:
            result = graph.invoke(resume, config, version="v2", durability="sync")
            if result.value["approved"] is not False or attempts:
                raise RuntimeError("A rejected review must end without dispatch")
        else:
            try:
                graph.invoke(resume, config, version="v2", durability="sync")
            except _LostReply:
                saved = graph.get_state(config).values
                if saved.get("interrupt_id") != item.id or "effect_id" in saved:
                    raise RuntimeError("Expected the reviewed checkpoint before dispatch") from None
            else:
                raise RuntimeError("The simulated failure did not reach the caller")
            # Resume the failed node only. A second review decision is never sent.
            result = graph.invoke(None, config, version="v2", durability="sync")
            if len(attempts) != 2 or not result.value.get("effect_id"):
                raise RuntimeError("Expected one retry of the interrupted dispatch")
        if result.interrupts or result.value["interrupt_id"] != item.id or completed_reviews != 1:
            raise RuntimeError("Expected exactly one completed review for this interrupt")
        evidence["effects"] = _read_refunds(ledger, evidence["coverage"]["effects_until"])
    return evidence


def main() -> None:
    for mode in MODES:
        evidence = snapshot(mode)
        if mode == "reject":
            print("reject     Graph review declined, no dispatch or grant")
            continue
        report = verify_execution(**evidence)
        count = report.operations[0].min_committed
        reasons = ", ".join(report.reason_codes) or "none"
        print(f"{mode:9}  {report.verdict:7}  min_committed={count}  reasons={reasons}")


if __name__ == "__main__":
    if find_spec("langgraph") is None:
        raise SystemExit('Install LangGraph with python -m pip install -e ".[langgraph]"')
    main()
