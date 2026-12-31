# Run independent scenarios in CI

Use `suite` for a directory of self-contained JSON snapshots. Each file represents a complete independent test. Put all retries of the same operation in one snapshot. Splitting one history across files prevents duplicate detection across those files.

```sh
python -m pip install .
agent-reconcile suite --input examples/actions --junit actions.xml
```

The command reads immediate JSON files in filename order, writes a JSON summary to stdout and optionally saves a JUnit XML report. The output uses `case-0001`, `case-0002` and so on. The class name identifies the profile of a valid case. Find the corresponding input locally by sorting the filenames. Filenames, request parameters, raw IDs and exception messages stay out of both outputs.

| Suite status | Exit | JUnit representation |
| --- | ---: | --- |
| ERROR | 3 | Invalid evidence or an empty directory produces an error |
| FAIL | 1 | A proven violation produces a failure |
| UNKNOWN | 2 | Insufficient evidence also produces a failure |
| PASS | 0 | All cases have passed |

The first applicable row determines the suite exit code. The verifier continues after a bad snapshot and reports every case. A directory without JSON files generates a synthetic `EMPTY_SUITE` error so an empty run cannot clear the gate.

## Use in a build

In a checked-out project with Python available, add a step like this to a GitHub Actions job.

```yaml
- name: Verify agent actions
  run: |
    python -m pip install .
    agent-reconcile suite --input examples/actions --junit "$RUNNER_TEMP/agent-actions.xml"
```

Point the command at your own trusted scenario directory. Keep generated reports outside it. Check the command's exit code even if your CI also displays the XML. An inaccessible directory, a symlink among the JSON inputs or an unsafe report destination aborts the run. In that case the command cannot safely refresh the report. Never reuse an earlier run's output.

Each input needs an inline policy and normalized dispatches. Select these policies in the test harness and keep the fixtures separate from agent-controlled data. Use the single-snapshot command for a separately managed policy or an OTLP trace file.

```sh
agent-reconcile verify --input examples/actions/file-delete.json --report result.json
agent-reconcile verify --input examples/otel/snapshot.json --otlp examples/otel/traces.json
```

For an intentional violation, use Python to assert the specific finding. See the [replay tests](../tests/test_action_replay.py). Adding an expected violation to a passing suite would correctly fail the build.
