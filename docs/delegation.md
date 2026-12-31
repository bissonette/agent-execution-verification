# Delegated refunds

A reviewer authorizes a refund of 5,000 RUB. A team lead assigns the work to one
worker, then another worker retries after a restart. Can the second worker issue
the request? Did the provider commit more than one refund?

Run the [complete example](../examples/delegated-refund.json) from the repository
root after installing the package.

```sh
agent-reconcile verify --input examples/delegated-refund.json
```

Expect exit code `0`, verdict `PASS` and `min_committed` of `1`. The two requests
reference different grants. The provider reports a single committed refund for
operation `op-17`, originating from the first request.

| Time (UTC) | Grant | Issuer | Authorized actor | Parent grant | Remaining depth |
| --- | --- | --- | --- | --- | --- |
| 12:00:10 | `ap-root` | `staff-3` | `support-1` | `null` | 2 |
| 12:00:20 | `ap-lead` | `support-1` | `refund-lead` | `ap-root` | 1 |
| 12:00:30 | `ap-worker-1` | `refund-lead` | `worker-1` | `ap-lead` | 0 |
| 12:01:30 | `ap-worker-2` | `refund-lead` | `worker-2` | `ap-lead` | 0 |

Worker 1 sends at 12:01:00 UTC. The provider commits at 12:01:02.
Worker 2 retries at 12:02:00 with the original idempotency key.

## Export the chain

Select policy version `1` with `profile: refund.chain.v1` and `delegation: chain`.
Keep `refund.v1` with `delegation: forbid` for direct approvals. The other fields
follow the [refund contract](contract.md).

Every grant in the chain profile has `kind: grant` and two required fields.
Use `ChainGrant` for typed Python records.

* `parent_approval_id` references the parent grant's `approval_id`. Set it to
  `null` only for an independently authorized root. If the parent row is missing,
  preserve its ID so the verifier can detect the gap.
* `remaining_depth` is an integer from 0 to 8. A child must receive a strictly
  smaller value. Zero allows execution and forbids further delegation. Siblings
  may have the same depth.

The approval service authenticates issuers, authorizes roots and supplies trusted
links. The application must export these decisions, revocations and coverage
guarantees. An SDK handoff alone does not establish delegation. The OpenAI Agents
SDK example covers direct approvals.

## Check issuance and execution separately

**At issuance**, every child is checked against its ancestry, even if nobody uses
it. The parent's actor must issue the child. No actor may repeat on a path.
Cycles and paths beyond the depth limit fail. Each branch must retain the same
operation, action, payment, amount and currency. Even a smaller amount changes the
approved request. Each validity interval must fit inside the parent's interval,
with equal boundaries allowed. A revoked ancestor cannot authorize a new grant.
These checks use the approval log's own timeline.

**At dispatch**, the gateway records the actual actor, grant ID and outgoing
parameters. Using a grant with a proven issuance violation fails `authorization`.
The grant and all ancestors must still be valid. A dispatch exactly at expiry or
revocation is too late. Uncertain cross-source timing can make this check
`UNKNOWN` while a violation within the approval log still produces `FAIL`.

**When comparing amounts**, `parameter_integrity` checks each request against
the entire chain, even if the request produced no refund. For each committed
refund, `execution_consistency` compares the provider's record with the originating
request and every grant on that path. The same rules apply to the other payment
parameters.

## Try changing one fact

Each row starts from a fresh copy of the example.

| Change | Expected result |
| --- | --- |
| Raise the second worker's grant and request to 700,000 minor units | `delegation`, `authorization` and `parameter_integrity` fail. The first worker's refund still passes `execution_consistency` |
| Raise the first worker's grant, request and committed refund to 700,000 minor units | `execution_consistency` also fails because the lead and root grants authorize 500,000 |
| Revoke `ap-root` at 12:01:45 UTC, after the second grant but before its dispatch | Both `revocation` and `delegation` fail on the retry |
| Remove the root record while retaining the link from `ap-lead` | `delegation` fails with complete history. Set `approvals_until` to `null` and it becomes `UNKNOWN` |
| Add a second committed refund for `try-2` with a distinct event and effect ID | `delegation` passes and `idempotency` fails. Both branches share the same operation limit |

The [example tests](../tests/test_delegation_example.py) include an unused grant
that outlives its parent by one second. A timing test moves a revocation through
all 600 seconds of this window for each of the four grants, with and without
comparable clocks. It checks all 4,800 outcomes against the timeline above.
Run the tests with
`python -m unittest discover -s tests -p test_delegation_example.py`.
