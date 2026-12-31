# LangGraph refund verification

One approved interrupt can lead to two outbound requests. The [example graph](../examples/langgraph_refund.py) reproduces a failure after SQLite commits a refund and before LangGraph records the successful completion of the dispatch node. It then verifies the retry against the provider ledger.

From a checkout, use a fresh Python 3.12 environment.

```sh
python -m pip install ".[langgraph]"
python -m examples.langgraph_refund
```

The example runs locally with synthetic data. No model or payment account is required. The optional dependency runs the graph. The adapter and verifier can read exported data without importing LangGraph.

## What the checkpoint preserves

1. A review node calls `interrupt()` with the proposed refund. The application reads the pending [Interrupt](https://reference.langchain.com/python/langgraph/types/Interrupt) from a server-controlled thread.
2. The application obtains an independent decision and resumes the same thread with `Command(resume=...)`. The example pairs the decision with the interrupt ID. [LangGraph restarts the interrupted node](https://docs.langchain.com/oss/python/langgraph/interrupts) from the beginning. Keep writes out of this node. A rejection ends the path before dispatch.
3. A separate dispatch node records a request. The provider commits the refund. The example raises a controlled exception before the node returns, leaving the graph without a completed dispatch checkpoint.
4. The harness calls `graph.invoke(None, config)` with the same thread configuration. The dispatch node runs again. The gateway records a new attempt under the original operation. A fresh read of SQLite supplies the evidence of what actually happened.

[InMemorySaver](https://reference.langchain.com/python/langgraph.checkpoint/memory/InMemorySaver) keeps the checkpoints in this Python process. The example demonstrates a failed node and retry. For an actual worker process exit, run [the separate restart test](../examples/refund_restart.py). Use a durable, access-controlled checkpointer for recovery across process restarts.

| Mode | Observed result |
| --- | --- |
| `safe` | Two dispatches, one committed refund, processing complete. `PASS` |
| `duplicate` | Two dispatches, two different committed refunds for the same operation. `FAIL` |
| `partial` | One refund visible, ledger coverage ends before the retry. `UNKNOWN` |
| `tampered` | Two attempts, one committed refund. The second request changes 500,000 to 500,001 minor units. Parameter integrity gives `FAIL` |
| `reject` | The reviewer declined. The graph stops without a grant, dispatch or effect. The example reports the rejection separately |

Rejection is a workflow decision. The verifier cannot infer rejection from empty logs. An expected operation with no observations gets `UNKNOWN`.

## Bind one reviewed proposal

The following fragments show the boundary between the application and the adapter. The graph supplies a pending interrupt with an `id` and a `value`. The adapter expects a mapping with exactly four fields in `value`.

```json
{
  "action": "refund",
  "payment_id": "pay-7",
  "amount_minor": 500000,
  "currency": "RUB"
}
```

For an approved proposal, look up the direct grant and expected scope independently. Never create a grant by copying the proposal. Select the thread using the authenticated session and the application-owned operation.

```python
from agent_reconcile.langgraph import bind_interrupt

binding = bind_interrupt(
    pending_interrupt,
    grant=review_service_grant,
    scope=application_scope,
    thread_id=server_thread_id,
)
```

The binding stores the reviewed interrupt ID, thread ID, grant and scope. A different payment, amount, currency or action fails at binding time. Missing or extra payload fields, a revocation in place of a grant, an out-of-scope operation or a delegated grant raise `InputError`. The adapter accepts direct grants only.

## Record the observed dispatch

At the gateway, verify that the active thread and review match the binding retrieved for this operation. Supply the actual outbound parameters and authenticated actor. Read the current thread ID from the trusted runner configuration and the review ID from the stored decision. Passing the binding's own IDs back to itself would skip the comparison with the active execution.

```python
attempt = binding.dispatch(
    thread_id=current_thread_id,
    interrupt_id=current_review_id,
    event_id=gateway_event_id,
    attempt_id=physical_dispatch_id,
    at=dispatch_time_utc,
    actor_id=authenticated_actor_id,
    params=outgoing_refund,
    run_id=worker_run_id,
    idempotency_key=provider_retry_key,
)
```

A thread or interrupt mismatch raises `InputError`. A valid outgoing request for an unexpected amount or actor remains visible in the returned `Attempt`. The verifier needs those actual values to explain a violation. Each physical dispatch needs a fresh attempt ID and event ID, even when the thread, review, operation and provider retry key stay the same.

Neither adapter call authorizes, sends or persists a refund. Keep the reviewer decision, current permissions and revocation checks in your application. Authenticate the owner of the saved checkpoint and enforce authorization before every dispatch. A thread or interrupt ID is a correlation key, never a credential.

Persist gateway evidence independently of the checkpoint, including requests whose replies were lost. Enforce idempotency at the provider or reconcile uncertain outcomes before retrying. Pass the decision history, actual dispatches, external effects and trustworthy coverage guarantees to [`verify_execution`](contract.md). A graph result alone cannot establish that a payment succeeded exactly once.
