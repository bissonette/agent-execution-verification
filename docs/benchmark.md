# What changes when the provider log is incomplete?

The question is whether **a single approved operation produced more than one successful refund**. In the first read, a verifier may only see part of the ledger. A second read supplies a complete snapshot of the same ledger. No new refund is requested.

Run the experiment from a checkout with the library installed.

```sh
python -m benchmarks.refund_benchmark --seed 42 --cases 1000
python -m benchmarks.refund_benchmark --seed 42 --cases 1000 --json
```

[Generator and evaluator](../benchmarks/refund_benchmark.py) · [Reference counts](../benchmarks/reference.json) · [Hand-built counterexamples](../tests/test_benchmark.py)

## First read

The reference run contains 512 operations with duplicate refunds and 488 without. The latter include terminal refusals. Only the idempotency rule is scored, independently of whether a refund was required.

| Decision method | PASS | FAIL | UNKNOWN | Duplicates passed | Safe cases failed |
| --- | ---: | ---: | ---: | ---: | ---: |
| More than one gateway dispatch | 234 | 766 | 0 | 14 | 268 |
| More than one visible committed refund ID | 577 | 423 | 0 | 89 | 0 |
| Reconcile committed IDs with coverage and finality | 250 | 423 | 327 | 0 | 0 |

All three methods receive the same snapshot. The third method makes 673 definite decisions on the first read. Its 327 abstentions matter. **89 of those operations actually had duplicates**, and 238 were safe. The visible-ID baseline detects exactly the same 423 duplicates up front. It incorrectly clears the hidden 89 because it treats an absence of evidence as a negative result.

| Evidence | Trials | Actual duplicates | Detected immediately | Unresolved |
| --- | ---: | ---: | ---: | ---: |
| Complete and final | 504 | 254 | 254 | 0 |
| Delayed, sampled or unconfirmed | 496 | 258 | 169 | 327 |

## Second read

The test harness re-exports each unresolved ledger with all provider objects and confirmed finality. The **same** idempotency check now returns 89 FAIL, 238 PASS and 0 UNKNOWN. This assumes a complete export eventually becomes available. The library never initiates retries or polls a live provider.

The experiment also counts a PASS as *unjustified* when the snapshot has partial coverage or missing finality and fewer than two visible committed IDs. This measures a gap in evidence even if the decision happens to be correct. It overlaps with false PASS and should not be added to it.

## Experimental design

1. A separate provider simulator creates 1–4 dispatches per operation, retries across runs, occasional key changes, refusals, destination deduplication and accidental double postings on a single dispatch. Each successful provider object gets a distinct ID.
2. The simulator records the true outcome before generating notifications. It does not import the 33 acceptance cases or call the verifier to create labels.
3. An exporter generates a complete snapshot, a delayed prefix, a sample of provider rows, or a full list without confirmed finality. Exact redeliveries and additional notifications for existing objects are interleaved. The gateway log remains complete.
4. The evaluator alone sees the full ledger. Independent random streams control provider behavior, observation mode, delivery noise and follow-up exports. The reference run used CPython 3.12, seed 42, with 504 complete, 169 delayed, 159 sampled and 168 unconfirmed exports.

The rates in this synthetic stress test are deliberately chosen to exercise edge cases. They are not estimates of real payment incidents or of live model behavior. This is a separate generator within this repository, not an external validation dataset.

## Where the guarantee ends

The ledger IDs, operation links and completeness attestations are assumed trustworthy. The negative control in `test_falsely_attested_completeness_can_hide_a_duplicate` starts with two real refunds and an export showing only one. Honest coverage yields UNKNOWN. Marking that same prefix complete and final incorrectly yields PASS. This negative control is excluded from the table above. A production integration must establish coverage outside the agent.
