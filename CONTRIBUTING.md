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

The [fixture set](refund-cases.json) is a specification. Do not regenerate expected results from the code being tested. Assert exact verdicts, operation IDs, outcomes and counts. Rule and reason assertions in each case are required subsets so additional diagnostics can be added independently. Use synthetic data only.

For the [SDK tests](docs/openai-agents.md), install `python -m pip install -e ".[dev,openai]" pytest-socket`. The Linux integration job disables network sockets during testing. The core library must still work without the SDK.

The [synthetic benchmark](docs/benchmark.md) uses separate simulation and observation steps. CI compares the CPython 3.12 output against the checked-in JSON. If the experiment changes, explain the reason for each metric change before updating that file.
