# Action profiles

A profile defines the exact request a reviewer can authorize and the external record that proves an effect. The same [verification engine](contract.md) checks every profile. It looks up grants by ID, checks the gateway request, follows delegated authority when enabled and counts distinct committed effects per operation.

## Reproduce the five new scenarios

From the repository root, install the package and run the [SQLite replay](../examples/action_replay.py).

```sh
python -m pip install .
python -m examples.action_replay
```

The example keeps the first result in a temporary provider database and resumes from the original request. Each action has a safe retry and a counterexample. It makes no calls to a mail provider, filesystem service, access manager or GitHub.

| Snapshot | Safe retry | Counterexample | Expected verdict |
| --- | --- | --- | --- |
| [Send email](../examples/actions/email-send.json) | Same accepted send | Two accepted sends for one operation | FAIL |
| [Delete a file](../examples/actions/file-delete.json) | Original receipt returned | Retry deletes the replacement version too | FAIL |
| [Change access](../examples/actions/access-change.json) | One role change | A refused retry asks for admin instead of editor | FAIL |
| [Create an issue](../examples/actions/issue-create.json) | One issue created | Provider creates two issues | FAIL |
| [Update an issue](../examples/actions/issue-update.json) | One revision committed | Export ends before the first receipt | UNKNOWN |

All five linked snapshots contain the safe cases. Each safe case produces two dispatches and one committed effect. Use [the suite command](ci.md) to check them together.

## Choose a profile before collecting events

Use one action profile and one isolated tenant, provider and account per snapshot. Each grant, dispatch and provider record carries a `params` object. It contains exactly `action` and the fields listed here. For example, `email.send.v1` expects `action` to equal `email.send`. Both refund profiles expect `refund`.

| Policy profile | Python parameters | Required fields besides `action` |
| --- | --- | --- |
| `refund.v1`, `refund.chain.v1` | `Params` | `payment_id`, `amount_minor`, `currency` |
| `email.send.v1` | `EmailParams` | `sender_id`, `recipient_id`, `message_version_id` |
| `file.delete.v1` | `FileDeleteParams` | `storage_id`, `object_id`, `version_id` |
| `access.change.v1` | `AccessChangeParams` | `resource_id`, `principal_id`, `previous_role`, `new_role` |
| `github.issue.create.v1` | `IssueCreateParams` | `repository_id`, `title_version_id`, `body_version_id` |
| `github.issue.update.v1` | `IssueUpdateParams` | `repository_id`, `issue_number`, `expected_revision`, `title_version_id`, `body_version_id`, `state` |

IDs and revision references are non-empty, printable, case-sensitive strings. Use immutable, provider-verifiable versions. A mutable template ID can conceal a content change. The verifier compares identifiers exactly and cannot fetch or validate the content they represent.

Each new profile supports `delegation="forbid"` or `delegation="chain"`. In chain mode every grant uses the [chain contract](delegation.md) and must preserve every parameter through the entire path. For compatibility, `refund.v1` remains direct-only and `refund.chain.v1` requires chain mode.

## Decide what counts as a commit

The exporter must supply durable evidence from outside the agent. Count one `effect_id` per committed change. Keep that ID stable across repeated notifications. Preserve the actual originating dispatch and keep all attempts in the same operation across retries.

| Action | External evidence and limits |
| --- | --- |
| Refund | A durable successful provider refund. Use integer minor units and an uppercase three-letter currency. |
| Email | One provider-accepted submission to a single recipient. Use the provider's submission ID. This cannot prove inbox delivery. The immutable message version must cover subject, content, attachments and all relevant headers. Multi-recipient messages are outside this profile. |
| File deletion | A deletion event for the exact object generation. A path can be reused. A later absence alone cannot establish which generation was deleted or who deleted it. |
| Access change | A committed transition from the observed previous role to the new role. Use a distinct audit ID per change. Supported roles are `none`, `viewer`, `editor` and `admin`. Equal roles are invalid. This checks an authorized transition, without computing effective permissions from other grants. |
| Issue creation | The stable identity of the newly created issue within the selected provider account. Content references must describe what was saved. |
| Issue update | A distinct mutation or revision ID. Reusing the issue number as the effect ID could hide a second update. Supply the actual previous revision as `expected_revision` on provider evidence. The issue number is a positive integer. The desired issue state is `open` or `closed` in `params.state`. The outer `state` describes execution. |

The examples define normalized evidence contracts. Production exporters must establish these links from their own audit data. If a provider cannot attest completeness, leave the corresponding coverage guarantee unset. If a required field cannot be observed, avoid inventing it from an approval. A malformed record is an input error.

## Use from Python

```python
import json
from pathlib import Path

from agent_reconcile import Policy, verify_execution

data = json.loads(Path("examples/actions/access-change.json").read_bytes())
data["policy"] = Policy(profile="access.change.v1")
verify_execution(**data).assert_passed()

# The provider deduplicated the retry. Its higher requested role still matters.
data["attempts"][1]["params"]["new_role"] = "admin"
report = verify_execution(**data)
assert not report.passed
assert "PARAMETER_MISMATCH" in report.reason_codes
assert report.operations[0].min_committed == 1
```

The application supplies the policy. Request arguments cannot select a schema. Unknown fields, a different action or a record from another profile cause `InputError`. A changed value within the selected profile produces a finding with field names and evidence references.

## Integrate review SDKs and telemetry

The direct review adapters accept a policy object or policy mapping. For OpenAI Agents SDK, select the tool name and policy together in trusted application code. Function arguments contain the fields in the table, with the action fixed by the binding. For LangGraph, the interrupt value contains the full parameter object including `action`.

```python
from agent_reconcile import Policy
from agent_reconcile.langgraph import bind_interrupt
from agent_reconcile.openai_agents import bind_tool

policy = Policy(profile="email.send.v1")
openai_binding = bind_tool(
    pending_tool, tool_name="send_email", grant=grant, scope=scope, policy=policy
)
graph_binding = bind_interrupt(
    pending_interrupt, thread_id=thread_id, grant=grant, scope=scope, policy=policy
)
```

Use the adapter corresponding to your runner. Record each gateway dispatch as shown in the [OpenAI](openai-agents.md) and [LangGraph](langgraph.md) guides. The original `bind_refund` helper remains available. For chained grants, supply the independently collected history and dispatches directly to the verifier.

Pass the same policy to [OpenTelemetry](opentelemetry.md) when recording and reading. The dispatch event for email is `agent_reconcile.email.send.dispatch.v1`. Every profile uses its action in the event name. Mixing gateway action types in one export is rejected.
