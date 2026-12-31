# Security and evidence handling

The verifier processes local evidence and has no payment credentials or network clients. Run it in an isolated CI job with read-only inputs. Treat the policy, scope and completeness metadata as trusted configuration. Limit input sizes at the exporter. Snapshots are materialized in memory.

Use synthetic data in issues, pull requests and test fixtures. Reports omit raw parameters, but timestamps, counts and identifiers can still be sensitive. The CLI aliases identifiers. Python callers should use `report.to_dict(redact=True)` before sharing a report.

OpenTelemetry events contain full gateway requests and account identifiers. Use stable surrogate IDs and a trusted, isolated telemetry pipeline. Never send live retry keys, secrets or customer data to a shared collector. Authenticate the source of the gateway manifest separately. Scope names and matching IDs alone cannot prove provenance or payload integrity.

For a suspected vulnerability, use GitHub's private vulnerability reporting option if enabled. Otherwise contact the repository owner privately or open a minimal issue requesting a private channel. Do not include private logs, credentials or sensitive reproduction details in a public issue.

Please provide the affected commit, Python version, expected behavior and a minimal synthetic example through the private channel.
