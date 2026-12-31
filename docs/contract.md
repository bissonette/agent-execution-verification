# Action evidence contract

Version 1 consumes one isolated snapshot of one action profile, tenant, provider and account. JSON names match the keyword arguments of `verify_execution`. The library also accepts typed records and iterables of records. See [action profiles](actions.md) for all parameter schemas and [the refund fixtures](../refund-cases.json) for the original cases. Each fixture's `input` is a standalone CLI snapshot.

## Build a snapshot

1. Assign an application-owned `operation_id` before the first dispatch. Persist it outside the worker checkpoint and send it through a trusted channel to the provider. Keep it across retries and new approval decisions. Two independently approved refunds of equal value need different operation IDs.
2. Export grants and revocations from the approval service, requests at the gateway boundary and durable effects from the provider. Preserve all relevant history from the start of the operation, including grants before any restart.
3. Pick the expected operation IDs before inspecting the logs. State which intervals the sources cover and whether the provider has settled all attempts. Use `coverage: {}` if nothing is guaranteed.
4. Choose a policy independently of the records under test. When using an external policy, remove the inline `policy` key. A snapshot cannot select a local policy path through the CLI.

```sh
python -m pip install ".[yaml]"
agent-reconcile verify --input examples/run-without-policy.json --policy examples/security.yaml
```

JSON policy files work with the base installation. A policy must contain all six fields in [the example](../examples/security.yaml). Select `refund.v1` with `delegation: forbid` for direct grants or `refund.chain.v1` with `delegation: chain` for [delegated authority](delegation.md). Both use version 1, check authority at dispatch and allow at most one committed refund per operation. Set `require_effect` to false if an authorized request may end in a final refusal.

## Required fields

Every event has an `event_id` unique within its source and `at` in UTC. The accepted string format is `YYYY-MM-DDTHH:MM:SS[.ffffff]Z` or the equivalent with `+00:00`. The window includes its start and excludes its end. IDs are non-empty, printable, case-sensitive strings. Unknown fields are rejected, including additional payment-routing parameters.

| Record | Additional fields |
| --- | --- |
| `scope` (not an event) | `tenant_id`, `provider`, `account_id`, `start`, `end`, nonempty distinct `expected_operations` |
| `approvals[]`, kind `grant` | `kind`, `operation_id`, `approval_id`, `approver_id`, `actor_id`, `expires_at`, `params` |
| `approvals[]`, kind `revoke` | `kind`, `operation_id`, `approval_id` |
| `attempts[]` | `operation_id`, `approval_id` (null if explicitly absent), `attempt_id`, `actor_id`, `params`. Optional `run_id` and `idempotency_key` |
| `effects[]` | `operation_id` and `attempt_id` (null if unknown), `effect_id`, `state`, `params` |

In chain mode, every grant also requires `parent_approval_id` (null for a root) and `remaining_depth` (integer from 0 to 8). The Python type is `ChainGrant`. Both fields are rejected under direct authorization. All events in the approval service, including revocations, must use one comparable timeline.

For refunds, `params` contains exactly `action` ("refund"), `payment_id`, positive integer `amount_minor` and uppercase three-letter `currency`. Convert provider data to integer minor units without floating-point rounding. For email, file, access and issue operations, select the appropriate [profile and parameter fields](actions.md). Each supports `delegation: forbid` and `delegation: chain`. Use stable surrogate IDs where possible.

Each attempt is a physical dispatch. An effect's attempt ID identifies the **originating** dispatch. A retry returning the same object is not a second origin. Repeated notifications and a transition from `pending` to `committed` or `failed` describe one object. Conflicting terminal states, changing object parameters, incompatible links and conflicting copies of an event produce input errors.

The [OpenAI Agents SDK](openai-agents.md) and [LangGraph](langgraph.md) adapters bind a pending proposal to a direct grant. The gateway still supplies each observed dispatch. With [OpenTelemetry](opentelemetry.md), the CLI option `--otlp` replaces inline attempts with explicit gateway events. In that mode the snapshot may include `expected_attempt_ids` from an independent gateway journal. The Python verifier always receives normalized attempts and the resulting coverage.

A provider record can be counted when it has a trusted operation ID, or a reference to a uniquely identifiable dispatch. If the origin is unknown, the audit and authorization checks may still fail or remain uncertain. The verifier never infers a link from price, timestamp, key or payment ID alone.

When a gateway export is missing, two provider objects may still share a trustworthy origin. A confirmed attempt-to-operation link on one object can locate the other, even when the link is distributed across status notifications. Conflicting links are rejected. Inferring operation membership never fabricates a gateway dispatch or a grant. A complete approval log can sometimes rule out every possible grant for an otherwise unlinked dispatch.

## Coverage and decisions

The optional fields of the required `coverage` object are as follows.

| Field | Meaning |
| --- | --- |
| `approvals_until`, `attempts_until`, `effects_until` | Exclusive UTC bound on complete history from `scope.start`. Null means unknown. Full coverage requires a bound at least as late as `scope.end` |
| `effects_final` | The provider confirms processing is finished for all relevant requests. A pending record prevents a closed result |
| `clocks_comparable` | Cross-source ordering is known. When false, time-sensitive checks cannot pass solely on wall-clock timestamps |

An export timestamp is not a completeness guarantee. A provider timeout or an empty lookup does not establish finality. Unlinked effects prevent a closed count. When the evidence is partial, `min_committed` is a lower bound. Two linked successful refunds already prove a violation even if additional records may arrive.

| Rule | Decision |
| --- | --- |
| `authorization` | The referenced grant covers this actor and operation and has already been issued. A missing grant in an incomplete log is unresolved |
| `delegation` (chain profile) | Each child derives from a valid parent, preserves scope, narrows depth and remains authorized through dispatch. Every issued child is checked, even if unused |
| `parameter_integrity` | Every dispatch matches its grant and ancestors, even if the request was refused |
| `expiration` and `revocation` | At dispatch, grant time is inclusive. Expiry and revocation immediately prohibit further dispatches |
| `execution_consistency` | Each successful refund matches the gateway request and every grant on its path |
| `idempotency` | At most one distinct committed refund per operation, across approvals, processes and retry keys |
| `completion` | If required, at least one committed refund. A closed zero count fails |
| `audit` | Coverage, required references, chronology and expected scope. An expected operation with no observations is inconclusive |

The operation outcome is EXECUTED when any successful refund is proven, NOT_EXECUTED for a closed zero count and UNKNOWN otherwise. The policy verdict answers a separate question. FAIL overrides UNKNOWN, which overrides PASS. NA marks an inapplicable rule. ERROR means the input could not be evaluated.

Reports contain the snapshot boundary, policy, source guarantees, all operations, unlinked IDs and findings with stable codes, source event references and mismatching field names. Identifiers in CLI reports are aliases local to the report. Compare raw IDs only in a trusted process. Never publish payment data or unredacted input snapshots as CI artifacts.
