# Verify refund history

A provider may still be processing a refund when a CI job reads its ledger. Repeated reads can supply the missing evidence. They can also lose rows. This verifier checks every prefix of a saved sequence against a fixed approval log, gateway history, policy and observation window. It does not poll a provider or initiate a refund.

[Runnable examples](../examples/history) · [Python implementation](../src/agent_reconcile/history.py) · [Experiment](../benchmarks/history_refunds.py) · [Reference counts](../benchmarks/history_reference.json)

## Replay the example

Install the base package from a checkout. All example files are synthetic.

```sh
python -m pip install .
python -m examples.history_replay
```

The example prints a Markdown table. Use the CLI to enforce a decision on an individual history.

```sh
agent-reconcile verify --input examples/history/snapshot.json --refund-history examples/history/cleared.json
agent-reconcile verify --input examples/history/snapshot.json --refund-history examples/history/duplicate.json --report result.json
agent-reconcile verify --input examples/history/snapshot.json --refund-history examples/history/masked.json --refund-totals examples/history/totals.json
```

| Input | Expected decisions | Exit code |
| --- | --- | ---: |
| [Retry canceled](../examples/history/cleared.json) | UNKNOWN → PASS | 0 |
| [Duplicate later disappears](../examples/history/duplicate.json) | UNKNOWN → FAIL → FAIL | 1 |
| [Hidden throughout](../examples/history/masked.json) with [independent totals](../examples/history/totals.json) | PASS → UNKNOWN | 2 |
| Invalid input or an unsupported transition | ERROR | 3 |

The last two example commands deliberately return nonzero exit codes. A real gate should stop on any nonzero code. The example workflow checks specific codes to test each path.

## Inputs and trust boundary

Keep the original records and pass the entire sequence on every run. No state persists across invocations. Do not mix tenants, accounts, provider environments, policies or windows. Apply the same filters to every read and authenticate the inputs outside the verifier.

1. The [fixed snapshot](../examples/history/snapshot.json) contains `scope`, `policy`, `approvals`, `attempts` and `coverage`. Only `approvals_until`, `attempts_until` and `clocks_comparable` belong in this coverage object. Use [OTLP](opentelemetry.md) and its independent gateway manifest in place of inline attempts if needed. The history supports both direct and [delegated](delegation.md) refunds.
2. The history contains `mode` (`test` or `live`) and a nonempty `reads` array. Use the same [Stripe or YooKassa list format](refunds.md) as the single-snapshot importer. The CLI accepts exactly one source of external effects. Paths cannot be embedded in the history.
3. An optional, separately collected control statement covers the same scope as of the final read. If this check is part of your CI policy, always pass `--refund-totals` from trusted workflow configuration. An absent option leaves the history-only check in effect.

Each read has the following fields.

| Field | Contract |
| --- | --- |
| `observed_at` | Collection instant in UTC, at or after the window end and strictly after the previous observation |
| `coverage` | Object with optional `effects_until` and `effects_final`. The time cannot exceed `observed_at`. An empty object makes no guarantees |
| `links` | Optional independent journal of `refund_id`, `operation_id`, `attempt_id` bindings. Omitting the journal leaves coverage incomplete. A null attempt can be resolved later |
| `ledger` | Account, provider, mode and the pages for this one read. Keep each page's request cursor |

The window selects refunds by their creation timestamps. Collection time orders changes in visibility and status. A later observation may confirm a previously pending refund created within the same window. Choose a window that also covers the entire recovery period. A new refund created outside that window requires another verification run with a wider scope.

## How decisions accumulate

- A refund ID counts once. Repeating an earlier page or reading an unchanged refund again cannot increase the success count.
- New journal evidence can identify an earlier receipt. A different operation or non-null attempt for an established ID is a conflict, even if the corresponding receipt is absent.
- Amount, payment, currency, creation time and timestamp precision must stay consistent for a given ID. Pending receipts may remain pending, succeed or fail. The adapter treats canceled and failed as the same unsuccessful outcome. A change away from a terminal state produces an input error. [Later bank returns and reversals](https://docs.stripe.com/refunds#handle-failed-refunds) require a separate accounting model.
- A missing row or link reduces the current coverage. Previously observed objects are retained. Even two partial reads can prove a duplicate. Combining incomplete pages from different reads cannot establish completeness.
- A previously complete and final account export is contradicted if a later read reveals another refund created inside the fixed window. The account-wide audit fails with `FINAL_EXPORT_CONTRADICTED`. This can happen even when the new object represents a refusal.
- A missing required refund confirmed at finality remains a failure if a later export loses pages. If the independent totals undermine that absence, the result stays uncertain unless there is separate evidence of a violation.

The top-level decision is the latest cumulative result. The `history` array preserves the earlier decisions without retroactively using later evidence.

| Step field | Meaning |
| --- | --- |
| `visible_count` | Distinct objects in this export, across all statuses |
| `retained_count` | Objects seen previously and absent now |
| `committed_count`, `pending_count` | Distinct cumulative successful and pending objects across the whole scope, including unlinked ones |
| `control_totals` | Null before the final read or when no control was supplied, otherwise MATCH or MISMATCH |
| `reason_codes`, `gaps` | Policy findings and source-specific gaps |

Use an operation's `min_committed` for the number of successes attributed to that operation. Account-wide counts alone cannot prove two refunds belong to one request.

## Independent accounting totals

Collect gross successful refund counts and amounts from an independent accounting source. Compute them over the same creation window, account and time of observation. Do not calculate them from the export under test. Exclude refusals and pending records. Keep each currency separate.

```json
{
  "provider": "yookassa",
  "account_id": "123456",
  "tenant_id": "shop-A",
  "mode": "test",
  "start": "2026-01-15T12:00:00Z",
  "end": "2026-01-15T12:10:00Z",
  "as_of": "2026-01-15T12:13:00Z",
  "totals": [{"currency": "RUB", "count": 2, "amount_minor": 1000000}]
}
```

Every scope field must match. `as_of` must equal the last observation instant. Use one uppercase three-letter currency code per row, positive integer counts and integer amounts in minor units. Every successful refund has at least one minor unit, so the amount must be at least the count. Use an empty array for zero successes.

A mismatch adds `CONTROL_TOTALS_MISMATCH`, removes the settlement guarantees and blocks the gate. A proven duplicate or changed amount still fails. A match cannot raise coverage. Matching totals do not authenticate the rows, correct a false ID association or detect every pair of offsetting errors. If the statement shares the export's omissions, a false PASS remains possible.

## Python API

```python
import json
from pathlib import Path

from agent_reconcile import verify_refund_history

root = Path("examples/history")
snapshot = json.loads((root / "snapshot.json").read_bytes())
reads = json.loads((root / "masked.json").read_bytes())
totals = json.loads((root / "totals.json").read_bytes())

result = verify_refund_history(reads, **snapshot, control_totals=totals)
assert result.verdict == "UNKNOWN"
assert "CONTROL_TOTALS_MISMATCH" in result.reason_codes
assert result.steps[-1].committed_count == 1
assert result.to_dict()["redacted"] is True
```

Use `result.assert_passed()` in a test that should clear. The nested `result.report` provides the standard [execution report](contract.md). Keep the original data and raw Python objects private. The history wrapper redacts identifiers by default, while the underlying report needs `to_dict(redact=True)`. The CLI also rejects duplicate JSON keys. Python callers should apply strict decoding when loading external input.

## Controlled experiment

```sh
python -m benchmarks.history_refunds
```

The experiment uses six gateway histories from the [paired experiment](paired-refunds.md) and six visibility scenarios, giving 36 two-read histories. The generator assigns ground truth before applying visibility changes. Each history has the same policy and gateway evidence across all methods. Only the third method receives an extra accounting statement. The experiment simulates that separate channel by summing the full, successful source rows before removing any evidence.

| Evidence available | PASS | FAIL | UNKNOWN | False PASS | False FAIL |
| --- | ---: | ---: | ---: | ---: | ---: |
| Last export | 24 | 0 | 12 | 12 | 0 |
| Both exports | 18 | 12 | 6 | 6 | 0 |
| Both exports and accounting totals | 12 | 12 | 12 | 0 | 0 |

UNKNOWN is an abstention and blocks CI. The 12 failures in the second row cover six duplicates split across incomplete reads and six cases where the second read dropped a previously visible duplicate and its link. In the latter group the second export falsely asserts completeness.

For six further cases, **both** exports hide the duplicate, drop its link and make the same false claim. Their inputs are identical to the safe redelivery cases. Additional totals change those six false passes into UNKNOWN. The six other abstentions come from genuinely incomplete observations of safe operations. The tests deliberately include bad attestations. These counts do not estimate how often payment services lose data or how the verifier will perform on production traffic.
