# Agent Execution Verification

[![CI](https://github.com/bissonette/agent-execution-verification/actions/workflows/ci.yml/badge.svg)](https://github.com/bissonette/agent-execution-verification/actions/workflows/ci.yml)

**Did a retry issue a second refund?** `agent_reconcile` checks an approval log, the requests a tool gateway actually sent and the refund records a provider committed. It runs offline as a Python library or a CLI.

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

## OpenAI Agents SDK

The [SDK example](docs/openai-agents.md) pauses a scripted refund for approval, stores the approved `RunState` and restores it twice. It also checks rejection and a retry that changes the amount by one minor unit. All payments use a local SQLite test ledger.

```sh
python -m pip install ".[openai]"
python -m examples.openai_refund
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
| `effects` | Provider ledger | Refund status history, identified by provider refund ID |
| `scope` | Test harness | One tenant, provider and account, UTC window and expected operations |
| `coverage` | Exporters and test harness | How far each log is complete, processing finality and clock comparability |
| `policy` | Application owner | Direct or delegated authority at dispatch, one refund maximum, optional completion |

Start with the [input contract](docs/contract.md) and [33 acceptance cases](refund-cases.json). The original [architecture proposal in Russian](Agent-Execution-Verification.md) explains the design and OWASP AISVS mapping.

The library checks authorization, parameter integrity, duplicate effects, revocation, delegation, expiration, execution consistency and audit completeness. Completion is separate. A test can require a refund, or check only whether attempted actions were safe.

## Trust boundary and scope

Both profiles cover full refunds to the original payment. The default `refund.v1` accepts direct grants only. Opt into `refund.chain.v1` to check up to eight delegation steps with independently recorded parent links. Your approval service must authenticate issuers and establish which grants are roots. Split refunds, reversals, multiple provider accounts per operation and one-time tokens are outside both profiles.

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
