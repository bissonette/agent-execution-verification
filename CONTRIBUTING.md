# Contributing

Start with the [input contract](docs/contract.md). Use Python 3.11 or newer, create a virtual environment and install the development extras from the repository root.

```sh
python -m pip install -e ".[dev]"
python -m pytest -q
python -m ruff check .
python -m mypy src
python -m build
```

For changes to verdicts, include a minimal failing example, a neighboring safe case and an incomplete-evidence case. Explain the fact that justifies each PASS or FAIL. Avoid introducing a framework-specific dependency into the verifier.

- `inputs.py` validates evidence and policy before reconstruction.
- `reconcile.py` indexes identifiers and merges status histories.
- `delegation.py` follows bounded parent links and validates grants at issuance.
- `checks.py` evaluates each reconstructed operation independently.
- `report.py` aggregates results and controls serialization.
- `cli.py` handles local file boundaries and exit codes.
- `_suite.py` summarizes independent snapshots for CI and generates JUnit XML.

When adding an [action profile](docs/actions.md), define the trusted effect identity and finality rule first. Specify every approved field in a frozen model, validate it on grants, attempts and effects, and test changes to each field individually. Include a safe replay and an adversarial or incomplete case. Run `python -m examples.action_replay` and `agent-reconcile suite --input examples/actions --junit actions.xml` from the checkout.

The [fixture set](refund-cases.json) is a specification. Do not regenerate expected results from the code being tested. Assert exact verdicts, operation IDs, outcomes and counts. Rule and reason assertions in each case are required subsets so additional diagnostics can be added independently. Use synthetic data only.

Run all integrations in a Python 3.12 environment. The Linux jobs disable network sockets during these tests and fail on any skip. The core library and the OTLP JSON reader must still work without optional SDKs.

```sh
python -m pip install -e ".[dev,openai,langgraph,otel]" pytest-socket
python -m pytest -q --disable-socket --allow-unix-socket tests/test_openai_live_sdk.py tests/test_langgraph_live.py tests/test_otel_live.py tests/test_framework_parity.py
```

The [framework comparison](tests/test_framework_parity.py) requires identical evidence from two independently executed recovery scenarios. It also checks that the [telemetry transport](docs/opentelemetry.md) preserves the report. When adding an adapter, exercise real control flow, a rejected decision and a failure after the external commit.

The [synthetic benchmark](docs/benchmark.md) uses separate simulation and observation steps. CI compares the CPython 3.12 output against the checked-in JSON. If the experiment changes, explain the reason for each metric change before updating that file.
