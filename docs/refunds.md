# Verify refund exports from Stripe and YooKassa

A refund worker can crash between a provider accepting the request and a local checkpoint. The gateway records a retry, but only the external ledger can distinguish a second successful refund from a rejected request. This adapter imports one point-in-time list of refund objects per verification run.

[Stripe fixtures](../examples/refunds/stripe) · [YooKassa fixtures](../examples/refunds/yookassa) · [Controlled experiment](paired-refunds.md)

## Try a saved export

For repeated reads of the same window, use [refund history](refund-history.md). It retains past observations, detects contradictory evidence and accepts a separate control statement.

Use Python 3.11+ with the base package installed. All examples use invented accounts and refund records. No API credentials, network calls or live transactions are involved.

```sh
agent-reconcile verify --input examples/refunds/yookassa/snapshot.json --refund-ledger examples/refunds/yookassa/safe.json
agent-reconcile verify --input examples/refunds/yookassa/snapshot.json --refund-ledger examples/refunds/yookassa/duplicate.json
agent-reconcile verify --input examples/refunds/yookassa/snapshot.json --refund-ledger examples/refunds/yookassa/truncated.json
```

The same filenames work under `examples/refunds/stripe`. All three examples share the same approval, two dispatches and two expected refund IDs. The second and third commands intentionally return nonzero exit codes.

| Ledger | Evidence | Verdict | Exit |
| --- | --- | --- | ---: |
| `safe.json` | One succeeded, one canceled or failed | PASS | 0 |
| `duplicate.json` | Two distinct successes for one operation | FAIL | 1 |
| `truncated.json` | One visible success, next page absent | UNKNOWN | 2 |
| Invalid structure or conflicting records | Evidence cannot be interpreted safely | ERROR | 3 |

## Collect two independent inputs

Use one account, mode, action and UTC window per snapshot. This is a read-only importer. The application is responsible for authenticating the collector and selecting the correct account, environment and provider filters.

### 1. Application snapshot

Use the [snapshot contract](contract.md) with `refund.v1` or `refund.chain.v1`. Replace `effects` with `provider_context`. Choose `scope.provider` as `stripe` or `yookassa`. An example of the extra object follows.

```json
{
  "mode": "test",
  "links": [
    {"refund_id": "re_First", "operation_id": "op-17", "attempt_id": "try-1"},
    {"refund_id": "re_Retry", "operation_id": "op-17", "attempt_id": "try-2"}
  ]
}
```

Keep one link per expected refund object, including rejected and pending objects. The journal must be maintained independently of the page export. A single physical dispatch can have several refund objects. Only link them when you have trusted evidence. Do not assign requests by matching amounts, timestamps, free-form metadata or retry keys.

* If a trusted journal establishes only the operation, use `"attempt_id": null`. A duplicate can still be established at the operation level. The missing origin prevents an all-clear.
* Missing `links` means the inventory is unavailable. An empty array asserts that zero refund objects are expected. Both differ from a failed or incomplete read.
* If an object has no link, it remains unassigned. Resolve missing evidence outside the agent before re-running the check. Never fill gaps by repeating a payment action.

### 2. Page export

Store the original list responses alongside the **request** cursor used for each one. The outer envelope is an application export format. Account and mode come from the trusted collector. The importer compares them with the snapshot before accepting any page.

```json
{
  "provider": "stripe",
  "account_id": "acct_ExampleShop",
  "mode": "test",
  "pages": [
    {
      "cursor": null,
      "response": {
        "object": "list",
        "url": "/v1/refunds",
        "has_more": false,
        "data": []
      }
    }
  ]
}
```

An explicit empty terminal response differs from an empty `pages` array. Use the same query filters on every page. Do not combine different export times in one document. To observe a later settlement, run the verifier again on the updated inventory and a new export.

| Field | Stripe | YooKassa |
| --- | --- | --- |
| List endpoint | [GET /v1/refunds](https://docs.stripe.com/api/refunds/list) | [GET /v3/refunds](https://yookassa.ru/developers/api#get_refunds_list) |
| Response | `object=list`, `url=/v1/refunds`, `data`, `has_more` | `type=list`, `items`, optional `next_cursor` |
| Next request | `starting_after` with the last refund ID if `has_more` | `cursor` with the returned `next_cursor` |
| Refund ID | `id` starting with `re_` | `id` |
| Target payment | Unexpanded `charge` ID starting with `ch_` | `payment_id` |
| Amount | Integer `amount` in the provider's smallest unit | Exact two-decimal RUB string in `amount.value`, converted to kopecks |
| Time | `created` in integer Unix seconds | UTC `created_at` |
| Successful | `succeeded` | `succeeded` |
| Failed | `failed`, `canceled` | `canceled` |
| Unsettled | `pending`, `requires_action`, explicit null | `pending` |

Stripe currency is uppercased without multiplying or dividing the integer amount. YooKassa accepts only RUB in this implementation. Other currencies, unknown statuses and malformed amounts are rejected. The adapter uses the provider's creation timestamp for the window check. It cannot determine when money reached a bank account. When an attempt falls inside the same timestamp interval as an apparently earlier refund, the ordering is ambiguous. For example, a Stripe creation time of `12:01:02Z` cannot establish that the object predates a dispatch at `12:01:02.123Z`. The audit check returns UNKNOWN in this case. Set `clocks_comparable` only for aligned clocks.

Each page can hold up to 100 rows. The importer reconstructs the chain from the initial null cursor in any file order. Replayed pages and identical objects count once. Repeating an object under different cursors or returning an empty continuation page reduces coverage, even when the inventory matches. Conflicting records for a cursor or refund ID and loops in the traversed chain are input errors. A missing page, disconnected page or mismatch with the inventory reduces coverage. Evidence of proven violations remains usable.

Even an intact chain and an exact inventory match cannot establish completeness alone. The collector must attest `effects_until` and `effects_final` for the whole window. A changing dataset, incorrect filters, unobserved refunds or false attestations can lead to incorrect results. A pending refund also prevents assuming final settlement.

## Python API

```python
import json
from pathlib import Path

from agent_reconcile import verify_execution
from agent_reconcile.refunds import read_refund_ledger

directory = Path("examples/refunds/yookassa")
snapshot = json.loads((directory / "snapshot.json").read_bytes())
document = json.loads((directory / "duplicate.json").read_bytes())
batch = read_refund_ledger(
    document,
    scope=snapshot["scope"],
    coverage=snapshot["coverage"],
    policy=snapshot["policy"],
    context=snapshot.pop("provider_context"),
)
snapshot.update(effects=batch.effects, coverage=batch.coverage)
report = verify_execution(**snapshot)
assert "DUPLICATE_EFFECT" in report.reason_codes
assert report.operations[0].min_committed == 2
```

Always pass the returned **effects and coverage together**. Use strict JSON decoding for external data. The CLI rejects duplicate JSON keys, protects input files against output collisions and reports only aliases and counts. Keep raw exports, inventories and Python objects private. You can combine `--refund-ledger` with [`--otlp`](opentelemetry.md) to import gateway attempts in the same run.

See the [Stripe refund object](https://docs.stripe.com/api/refunds/object), [YooKassa refunds](https://yookassa.ru/developers/payment-acceptance/after-the-payment/refunds) and [list pagination](https://yookassa.ru/developers/using-api/lists) for the provider formats.
