# Can identical agent traces hide different refund outcomes?

A support agent receives approval for one refund. The gateway may send once, retry with the same key or retry after restart with a new key. For **each** of these histories we keep the approval and dispatch evidence identical and vary only the external outcome. This tests what can be inferred from each source.

[Experiment](../benchmarks/paired_refunds.py) · [Expected output](../benchmarks/paired_reference.json) · [Tests](../tests/test_paired_refunds.py) · [Ledger import](refunds.md)

## Design

The six groups combine two synthetic provider formats (Stripe and YooKassa) and three gateway histories. Each group has three outcomes specified in advance. The independent journal lists the same two refund IDs in all three. Two objects can correspond to a single dispatch in this stress test.

| True outcome | Newest page, visible first | Second page, initially absent | First decision | Full decision |
| --- | --- | --- | --- | --- |
| Correct refund | Approved amount succeeded | Failed or canceled | UNKNOWN | PASS |
| Duplicate | Approved amount succeeded | Approved amount succeeded | UNKNOWN | FAIL |
| Changed amount | One cent or kopeck too much succeeded | Failed or canceled | FAIL | FAIL |

For the first two outcomes even the first provider response and inventory are identical. A method that must decide immediately on those inputs has to give the same answer to both. The visible amount in the third case already disproves consistency. Waiting for the next page would add no information to that violation.

## Results across 18 cases

Run from the repository root with the package installed.

```sh
python -m benchmarks.paired_refunds
```

| Decision rule | PASS | FAIL | UNKNOWN | False PASS | False FAIL |
| --- | ---: | ---: | ---: | ---: | ---: |
| Fail on multiple dispatches | 6 | 12 | 0 | 4 | 4 |
| Require one visible successful ID on page one | 18 | 0 | 0 | 12 | 0 |
| Also compare the visible parameters with the grant | 12 | 6 | 0 | 6 | 0 |
| Reconcile the first page with inventory and coverage | 0 | 6 | 12 | 0 | 0 |
| Reconcile both pages | 6 | 12 | 0 | 0 | 0 |

A false PASS clears a known violation. A false FAIL blocks a known safe operation as a violation. UNKNOWN is an abstention and still blocks CI. The first-page verifier makes **6 definite decisions out of 18**. The other 12 require a fuller export. Of those, six subsequently pass and six fail. The extra step is a read of existing evidence. It never requests a new refund.

The third and fourth rows isolate the value of acknowledging incomplete evidence. Both methods have access to the first successful refund and can detect its changed amount. The third accepts six hidden duplicates, while the fourth delays all 12 ambiguous decisions, including six safe ones.

## Limits

These are constructed counterexamples with labels assigned before the verifier runs. They measure the overall verdict on a tiny balanced set. The example uses real parsers and invented inputs. It does not establish real-world error rates, provider behavior after retries, or independent external validation. In particular, the journal and final coverage guarantees are assumed honest. The [1,000-case randomized experiment](benchmark.md) separately evaluates just the idempotency rule under more varied loss patterns.
