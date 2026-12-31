# Verify provider events offline

Use the provider import when your test harness has a copy of the external events and an independent journal linking them to actual requests. All [examples](../examples/providers) contain invented data. The importer reads local JSON, makes no network requests and needs no SDK.

## Reproduce the decisions

Run these commands after installing the base package. The first command should exit 0. The next two intentionally block a build.

```sh
agent-reconcile verify --input examples/providers/issue-create/snapshot.json --provider-events examples/providers/issue-create/events.json
agent-reconcile verify --input examples/providers/ses/snapshot.json --provider-events examples/providers/ses/events.json
agent-reconcile verify --input examples/providers/ses/snapshot.json --provider-events examples/providers/ses/missing.json
```

| Evidence | Decision | Explanation |
| --- | --- | --- |
| [GitHub creation](../examples/providers/issue-create) | PASS · 0 | Two attempts, one distinct issue |
| [GitHub update](../examples/providers/issue-update) | PASS · 0 | A mutation journal identifies one change and its prior revision |
| [SES Send events](../examples/providers/ses/events.json) | FAIL · 1 | The same request produced two distinct accepted messages |
| [Truncated SES export](../examples/providers/ses/missing.json) | UNKNOWN · 2 | The journal lists a second message. Its event is absent |
| Wrong account, conflicting redelivery or unsupported event | ERROR · 3 | The input cannot be reconciled safely |

## Prepare the inputs

1. Choose one tenant, provider account, time window and [action profile](actions.md). Authenticate events at ingestion and select the correct event family there. Do not mix regions, installations or unrelated applications in one export.
2. Keep the [execution snapshot](contract.md) with its approvals, attempts, scope, coverage and policy. Replace `effects` with `provider_context`. The latter contains a trusted inventory and, for GitHub, optional content catalogs. The CLI rejects both effect sources together.
3. Put the external events in a separate UTF-8 JSON object with one field, `{"events": [...]}`. Every item has the provider-specific shape below. The CLI rejects duplicate JSON keys. Python callers should apply the same check when decoding.
4. Collect `provider_context.links` independently of the event file. Each entry binds one `event_id` to an `operation_id` and an `attempt_id`. Use a durable request journal and provider receipts or verified delivery metadata. Never infer links from a subject, title, recipient, time, agent tag or retry key.

The inventory must cover the whole partition. Do not derive it from a possibly truncated export. If the gateway crashed before recording a response, recover the link independently or leave it absent. Missing `links` means the inventory is unavailable. An explicit empty list asserts that zero events are expected.

Use `coverage.effects_until` and `effects_final` only with independent evidence of completeness and settlement. Matching the inventory cannot raise either guarantee. Missing or unexpected events clear both. Missing body versions affect content checks while preserving counts. Every confirmed duplicate still fails.

### Amazon SES

Use `email.send.v1`, provider `aws.ses` and the twelve-digit sending account ID as a string. Supply the unwrapped [SES event publishing Send object](https://docs.aws.amazon.com/ses/latest/dg/event-publishing-retrieving-sns-examples.html#event-publishing-retrieving-sns-examples-send). Strip the transport envelope only after authenticating the delivery. Other event types and SNS wrappers are rejected.

| Input | Meaning |
| --- | --- |
| `mail.messageId` | SES message identity and inventory key. Repeated copies count once |
| `mail.sendingAccountId`, `mail.timestamp` | Account check and UTC event time |
| `mail.source`, `mail.destination[0]` | Exact sender and sole recipient. Preserve case and display name |
| `links[].message_version_id` | Optional version of the actual outgoing content from a trusted archive |

The effect being counted is acceptance of a send request. Inbox delivery, bounces and later suppression are outside this profile. Use single, simple mailbox addresses or a display name with an angle-bracketed mailbox. Multi-recipient messages require a different contract.

SES event metadata alone cannot verify the body. An absent archive version leaves content consistency and audit completeness unknown. Never fill this field with the approved version solely because a send was expected.

### GitHub Issues

Use provider `github`. The account ID is the decimal string for `repository.owner.id`. The repository ID is the decimal string for `repository.id`. Capture each authenticated [issues webhook](https://docs.github.com/en/webhooks/webhook-events-and-payloads#issues) with its headers in the following envelope.

```json
{
  "event": "issues",
  "delivery_id": "delivery-100",
  "payload": {
    "action": "opened",
    "repository": {"id": 8001, "owner": {"id": 31001}},
    "issue": {
      "id": 74008, "number": 52, "state": "open",
      "title": "Check refund status",
      "body": "The support team confirmed receipt.",
      "created_at": "2026-01-15T12:01:02Z",
      "updated_at": "2026-01-15T12:01:02Z"
    }
  }
}
```

The example shows the consumed fields. Copy `event` from `X-GitHub-Event` and `delivery_id` from `X-GitHub-Delivery`. The latter identifies a [delivery and its redeliveries](https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks). Keep headers and payload together. Pull request objects are rejected.

| Profile | Action and time | Identity of the result |
| --- | --- | --- |
| `github.issue.create.v1` | `opened` at `issue.created_at` | `issue.id` |
| `github.issue.update.v1` | `edited`, `closed` or `reopened` at `issue.updated_at` | `links[].mutation_id` from an independent audit journal |

The update journal must identify the actual mutation across all notifications, including edits in the same second. Supply `previous_revision` only if the journal establishes the revision that was changed. A delivery ID, issue number or timestamp cannot establish mutation identity. Without a mutation ID a linked observation can still prove a wrong target or state. It contributes no confirmed ID and leaves the count uncertain.

Catalogs `titles` and `bodies` map exact observed strings to immutable version IDs. Each ID must identify a single string within its catalog. Use the same version namespace across approvals, attempts and effects. A null body or an uncataloged string produces a missing version. To prove that an edit changed a title, register both strings under different IDs. Do not alias unfamiliar text to the expected version.

## Python API

```python
import json
from pathlib import Path

from agent_reconcile import verify_execution
from agent_reconcile.providers import read_provider_events

directory = Path("examples/providers/issue-update")
snapshot = json.loads((directory / "snapshot.json").read_bytes())
document = json.loads((directory / "events.json").read_bytes())

batch = read_provider_events(
    document["events"],
    scope=snapshot["scope"],
    policy=snapshot["policy"],
    coverage=snapshot["coverage"],
    context=snapshot.pop("provider_context"),
)
snapshot.update(effects=batch.effects, coverage=batch.coverage)
report = verify_execution(**snapshot)
report.assert_passed()
```

Always pass the returned coverage together with the typed effects. Raw snapshot JSON keeps its strict parameter contract. A provider adapter can represent a missing version explicitly in a typed effect. Full receipts for the same effect may supply missing data. Conflicting values are input errors.

You can also combine `--provider-events` with [`--otlp`](opentelemetry.md). The two imports independently reduce coverage for their respective sources. The CLI report includes gap codes and counts in `provider` and `telemetry`. Keep raw files and Python objects private. They can contain addresses, issue content, account IDs and correlation keys.
