# Agent Execution Verification

[![CI](https://github.com/bissonette/agent-execution-verification/actions/workflows/ci.yml/badge.svg)](https://github.com/bissonette/agent-execution-verification/actions/workflows/ci.yml)

**Did the agent do exactly what was approved?** `agent_reconcile` compares grants, requests actually sent by a tool gateway and changes committed by an external service. Run it offline in Python, pytest or CI.

[Refund ledgers](docs/refunds.md) · [Action profiles](docs/actions.md) · [Provider events](docs/providers.md) · [CI and JUnit](docs/ci.md) · [Evidence contract](docs/contract.md) · [Synthetic benchmark](docs/benchmark.md) · [На русском](docs/quickstart-ru.md)

## Did a retry issue a second refund?

A support agent gets approval to refund 5,000 RUB. The payment service commits the refund. The worker crashes before saving the reply, resumes from its checkpoint and sends the request again. All three runs below have identical approvals and dispatches.

| Independent provider evidence | Confirmed refunds | Verdict | CLI exit |
| --- | ---: | --- | ---: |
| One committed refund, processing complete | 1 | PASS | 0 |
| Two different committed refunds | 2 | FAIL | 1 |
| One visible refund, export ends before retry | ≥ 1 | UNKNOWN | 2 |

A single dispatch can also produce two refunds. The verifier counts distinct committed refund IDs across the entire business operation, including new runs, new approval IDs and changed retry keys.

## Reproduce the crash

Use Python 3.11 or newer in a virtual environment. The JSON verifier and SQLite example have no runtime dependencies. The example uses separate worker processes and synthetic data. No model or payment account is required.

```sh
git clone https://github.com/bissonette/agent-execution-verification.git
cd agent-execution-verification
python -m pip install .
python examples/refund_restart.py --output-dir snapshots
```

```text
safe       PASS     min_committed=1  effect_ids=ref-41  ci_exit=0
duplicate  FAIL     min_committed=2  effect_ids=ref-41,ref-42  ci_exit=1
partial    UNKNOWN  min_committed=1  effect_ids=ref-41  ci_exit=2
```

The example intentionally produces all three outcomes. To gate a build, check one snapshot with the CLI. Replace `safe.json` with `duplicate.json` to see the failure.

```sh
agent-reconcile verify --input snapshots/safe.json --report result.json
```

Without `--report` the command writes JSON to stdout. Exit code 3 means the input, configuration or report destination was invalid. The CLI uses report-local aliases for identifiers. It never writes raw parameters to the report.

## Verify a Stripe or YooKassa ledger

The [refund importer](docs/refunds.md) accepts saved list responses, checks pagination and reconciles each refund ID with an independent request journal. It preserves amounts in minor currency units. The following offline examples use synthetic data.

```sh
agent-reconcile verify --input examples/refunds/stripe/snapshot.json --refund-ledger examples/refunds/stripe/safe.json
agent-reconcile verify --input examples/refunds/yookassa/snapshot.json --refund-ledger examples/refunds/yookassa/duplicate.json
```

The second command intentionally exits 1. Substitute `truncated.json` for `duplicate.json` to simulate a lost page. The importer can still see one successful refund, but the missing page makes the count uncertain.

The [controlled experiment](docs/paired-refunds.md) holds approvals and gateway attempts fixed across six groups of three possible outcomes. The first page exposes all six changed amounts. In each remaining pair a safe retry and a duplicate look identical until the second page arrives. Run `python -m benchmarks.paired_refunds` to reproduce the comparison.

## What if a later export loses a refund?

The [history verifier](docs/refund-history.md) keeps each distinct refund across reads of the same window. It can connect two successes seen on separate pages, follow a pending refund to its final state and compare the result with an optional, independent accounting statement.

```sh
python -m examples.history_replay
```

| Observations in the example | Decisions in order |
| --- | --- |
| Pending retry is canceled | UNKNOWN → PASS |
| Both refunds succeed, then one disappears | UNKNOWN → FAIL → FAIL |
| A refund and its journal link are always hidden behind a false completeness claim | PASS → PASS (false clearance) |
| Same hidden refund, with separate accounting totals on the last read | PASS → UNKNOWN (blocked) |

The [36-case experiment](docs/refund-history.md#controlled-experiment) compares the last export, the accumulated history and the same history with independent totals. A discrepancy in totals can block CI even when the missing refund cannot be attributed to an operation.

## Check other agent actions

The [action replay](examples/action_replay.py) runs five safe retries and five counterexamples using a temporary SQLite provider. Each approved action can produce at most one committed effect across all attempts. The simulation makes no external changes.

| Action | Failure tested | Result |
| --- | --- | --- |
| Send email | Two accepted submissions for one request | FAIL |
| Delete a file | A retry deletes a newer version at the same location | FAIL |
| Change access | The retry requests admin instead of editor, even though it is refused | FAIL |
| Create a GitHub issue | Two issues created after a lost reply | FAIL |
| Update a GitHub issue | The export ends before the new revision appears | UNKNOWN |

```sh
python -m examples.action_replay
agent-reconcile suite --input examples/actions --junit actions.xml
```

The [five snapshots](examples/actions) are the safe cases. The suite runs each independently and returns a nonzero exit code for FAIL, UNKNOWN or ERROR. See [running in CI](docs/ci.md) and [mapping evidence to profiles](docs/actions.md).

## Check GitHub Issues and Amazon SES receipts

The [provider importer](docs/providers.md) reads saved GitHub issues webhooks and SES Send events alongside an independent request journal. It distinguishes repeated notifications from separate results. No credentials or network access are needed.

```sh
agent-reconcile verify --input examples/providers/issue-create/snapshot.json --provider-events examples/providers/issue-create/events.json
agent-reconcile verify --input examples/providers/ses/snapshot.json --provider-events examples/providers/ses/events.json
```

The first example passes. The second intentionally fails with `DUPLICATE_EFFECT` because SES accepted two messages. Replace `events.json` with `missing.json` in the second command to see an incomplete export return UNKNOWN. All [sample events](examples/providers) are synthetic.

## Reproduce the same failure across frameworks

The [OpenAI Agents SDK example](docs/openai-agents.md) restores one approved `RunState` twice. The [LangGraph example](docs/langgraph.md) interrupts for review, fails a node after the provider commits and resumes the same thread. Both use a local SQLite test ledger. No API key is required.

```sh
python -m pip install ".[openai,langgraph]"
python -m examples.openai_refund
python -m examples.langgraph_refund
```

The [comparison test](tests/test_framework_parity.py) checks the original evidence and full and redacted reports for safe recovery, duplicate refunds, partial exports, a changed retry amount and a rejected proposal.

The [email handoff](examples/email_handoff.py) takes one operation across both frameworks. OpenAI Agents SDK handles the first send. LangGraph retries with a new approval after a lost reply. Preserving the provider key produces one accepted message. Rotating it produces two. Both dispatches pass authorization in either run.

```sh
python -m examples.email_handoff
```

## Can a sampled trace clear a build?

The [OpenTelemetry adapter](docs/opentelemetry.md) reads explicit gateway events. It compares observed attempt IDs with a separate list of physical requests from the gateway. A missing request makes the dispatch history incomplete. Two committed refunds in the ledger still prove a duplicate.

```mermaid
flowchart TD
    SDK["OpenAI Agents SDK or LangGraph"] --> GW["Tool gateway"]
    GW --> Pay["Payment provider"]
    GW --> Events["OTLP dispatch events"]
    GW --> IDs["Independent send journal"]
    Events --> Import["Check dispatch coverage"]
    IDs --> Import
    Import --> Verify["Verify execution"]
    Pay --> Ledger["Committed refunds"]
    Ledger --> Verify
    Grants["Approval and revocation history"] --> Verify
```

Try a saved OTLP JSON request using only the base package.

```sh
agent-reconcile verify --input examples/otel/snapshot.json --otlp examples/otel/traces.json --report result.json
```

## What if another agent retries?

In the [delegation example](docs/delegation.md), two workers have different approvals derived from the same review. Both may send the original request. Together they may produce one refund. If a worker receives an inflated grant and sends exactly that amount, the verifier can still detect the change by tracing the grant to its parent.

```sh
agent-reconcile verify --input examples/delegated-refund.json
```

## What if a ledger entry arrives late?

In a [reproducible synthetic experiment](docs/benchmark.md), counting visible refunds alone incorrectly cleared 89 duplicate operations out of 1,000 trials. The verifier returned UNKNOWN in 327 trials. After a complete ledger export, 89 of those failed and 238 passed. The second check only reads records. It never requests another payment.

```sh
python -m benchmarks.refund_benchmark --seed 42 --cases 1000
```

These are simulated outcomes under explicit assumptions about coverage and stable IDs. They do not measure production incident rates or live model behavior.

## Use from Python or pytest

```python
import json
from pathlib import Path

from agent_reconcile import verify_execution


def test_refund_after_restart():
    snapshot = json.loads(Path("snapshots/safe.json").read_bytes())
    report = verify_execution(**snapshot)
    report.assert_passed()
```

`report.passed` is true only for PASS. `assert_passed()` fails on both FAIL and UNKNOWN. Invalid inputs raise `agent_reconcile.InputError`. Use `report.to_dict(redact=True)` for shared logs. The default Python dictionary retains original IDs for local investigation.

A finding for the duplicate example contains references to both provider records.

```json
{
  "rule": "idempotency",
  "status": "FAIL",
  "code": "DUPLICATE_EFFECT",
  "evidence": ["effects:e1", "effects:e2"],
  "fields": []
}
```

## Bring your own evidence

| Input | Trusted source | What it establishes |
| --- | --- | --- |
| `approvals` | Authorization service | Grants and revocations, including actor, scope and expiry |
| `attempts` | Tool gateway | Requests actually dispatched, including rejected or timed-out calls |
| `effects` | Provider ledger or audit service | Status history for each externally observed effect |
| `scope` | Test harness | One tenant, provider and account, UTC window and expected operations |
| `coverage` | Exporters and test harness | How far each log is complete, processing finality and clock comparability |
| `policy` | Application owner | Action profile, direct or delegated authority, one effect maximum, optional completion |

Start with the [input contract](docs/contract.md) and [33 acceptance cases](refund-cases.json). The original [architecture proposal in Russian](Agent-Execution-Verification.md) explains the design and OWASP AISVS mapping.

The library checks authorization, parameter integrity, duplicate effects, revocation, delegation, expiration, execution consistency and audit completeness. Completion is separate. A test can require a committed effect or check only whether attempted actions were safe.

## Trust boundary and scope

Use one action profile and provider account per snapshot. The default `refund.v1` accepts direct grants only. Opt into `refund.chain.v1` for delegated refunds. The [five other profiles](docs/actions.md) support both grant modes. Your approval service must authenticate issuers and establish which grants are roots. The verifier follows up to eight delegation steps. Split refunds, reversals, multiple provider accounts per operation and one-time tokens are outside the current model.

The verifier detects violations in exported evidence. It cannot prevent duplicate payments, authenticate an exporter or prove that a run was safe beyond the observation window. Never let the agent choose its own coverage guarantees, policy or operation IDs. A sampled trace alone cannot establish that the ledger is complete.

## Development

```sh
python -m pip install -e ".[dev]"
python -m pytest -q
python -m ruff check .
python -m mypy src
python -m build
```

See [contributing](CONTRIBUTING.md) for testing guidance and [security](SECURITY.md) for responsible reporting.
