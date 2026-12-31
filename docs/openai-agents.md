# OpenAI Agents SDK integration

The example uses a real SDK runner with scripted model output, explicit approval and a serialized checkpoint. It writes synthetic refunds to a separate SQLite ledger. Start in a checkout using Python 3.12.

```sh
python -m pip install ".[openai]"
python -m examples.openai_refund
```

No API key or payment service is needed. The SDK extra pins `openai-agents==0.30.0`. Base installations can still read the exported evidence without importing the SDK.

## What the test exercises

1. A scripted model requests `issue_refund(payment_id, amount_minor, currency)`. The SDK suspends execution before the function runs.
2. The test application supplies an independent decision for a specific payment and amount. The adapter checks the pending call against this grant. Only the application calls `state.approve` or `state.reject`.
3. On approval, the application stores the authorized state. The first run reaches the provider and loses the updated checkpoint. The test restores the older snapshot again to reproduce the retry window described in [Recovering after a crash](https://openai.github.io/openai-agents-python/human_in_the_loop/#recovering-after-a-crash).
4. The same SDK call can now appear in two dispatches with different attempt IDs. The verifier counts distinct committed refund objects, using a fresh read of the provider ledger.

| Scenario | Expected observation |
| --- | --- |
| Safe recovery | Two attempts, one committed refund, PASS |
| Duplicate | Two attempts, two committed refunds, FAIL |
| Partial ledger | Two attempts, one visible refund, UNKNOWN |
| Altered outgoing amount | The gateway records the altered amount. Parameter integrity fails |
| Rejection | No grant, dispatch or provider effect. A rejection is not a successful refund |

This is a deterministic integration test of the SDK and the gateway boundary. [ScriptedModel](https://openai.github.io/openai-agents-python/testing/#test-tool-approval-and-rejection) fixes the model's response, so the test cannot measure how a live model would choose to act. For a separate demonstration that actually terminates a worker process, run `python examples/refund_restart.py`.

## Integrate a gateway

The following fragments show the two integration points. The [runnable example](../examples/openai_refund.py) includes the complete harness.

```python
from agent_reconcile.openai_agents import bind_refund

binding = bind_refund(
    interruption,
    grant=review_service_grant,
    scope=application_scope,
    tool_name="issue_refund",
)
```

Use a grant issued by your own authorization service. Constructing a grant by copying arguments out of the model's request would make the comparison meaningless. The adapter accepts only an unnamespaced function call with exactly three fields. Grant parameters also carry the fixed action `refund`. A changed proposed amount, ambiguous JSON or inconsistent call reference raises `InputError`.

At the gateway, supply the observed outbound parameters and authenticated actor. Each physical dispatch needs a fresh attempt ID. The business operation belongs to the stored grant.

```python
attempt = binding.dispatch(
    ctx,
    event_id=gateway_event_id,
    attempt_id=dispatch_id,
    at=dispatch_time_utc,
    actor_id=authenticated_actor_id,
    params=outgoing_params,
    run_id=worker_run_id,
    idempotency_key=provider_retry_key,
)
```

The method returns an immutable `Attempt`. It performs no I/O. It deliberately keeps changed outbound parameters and actors so that the verifier can detect mismatches. It does not authorize or block a payment. Your gateway must durably record actual dispatches, including those whose replies were lost. A tool-start hook alone cannot attest that a request left the application.

## Trust assumptions

- Select the binding from application-controlled storage for the authenticated operation and checkpoint. A model-provided call ID is not a global lookup key or a credential.
- Only restore server-owned state whose integrity and ownership have been checked. The adapter checks the shape of the supplied records. It does not authenticate their provenance.
- Keep provider results, completeness guarantees and the approval history independent of the model. Include revocations when calling `verify_execution`.
- Pass the same provider retry key on recovery. Use destination-enforced idempotency in the application. This test verifier only detects recorded violations.
- Unsupported tools, MCP approvals, namespaced calls and delegated authority require explicit integrations outside this profile.

See [the evidence contract](contract.md) for time boundaries, coverage and reporting.
