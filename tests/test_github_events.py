"""Use synthetic issues deliveries with independent update IDs and text versions."""

import unittest
from datetime import UTC, datetime
from typing import Any

from agent_reconcile import InputError
from agent_reconcile.github import decode_github

CREATE = "github.issue.create.v1"
UPDATE = "github.issue.update.v1"
CONTEXT = {
    "titles": {"Fix retry": "title-1"},
    "bodies": {"First line\nSecond line": "body-1", "": "body-empty"},
}
LINK = {"event_id": "delivery-1", "attempt_id": "try-1", "operation_id": "op-17"}


def _event(action: str = "opened", **issue_fields: object) -> dict[str, Any]:
    issue = {
        "id": 913,
        "number": 17,
        "title": "Fix retry",
        "body": "First line\nSecond line",
        "state": "closed" if action == "closed" else "open",
        "created_at": "2026-04-04T11:00:00Z",
        "updated_at": "2026-04-04T11:25:00Z",
        **issue_fields,
    }
    return {
        "event": "issues",
        "delivery_id": "delivery-1",
        "payload": {
            "action": action,
            "issue": issue,
            "repository": {"id": 308, "owner": {"id": 72}},
            "sender": {"id": 54},
        },
    }


class GitHubEventTests(unittest.TestCase):
    def test_creation_uses_global_issue_id_and_creation_time(self) -> None:
        row = decode_github(_event(), {}, CONTEXT, "72", CREATE)
        self.assertEqual(row.event_id, "delivery-1")
        self.assertEqual(row.effect_id, "913")
        self.assertEqual(row.at, datetime(2026, 4, 4, 11, tzinfo=UTC))
        self.assertEqual(
            row.params,
            {
                "action": "github.issue.create",
                "repository_id": "308",
                "title_version_id": "title-1",
                "body_version_id": "body-1",
            },
        )

    def test_update_uses_trusted_mutation_and_previous_revision(self) -> None:
        link = {**LINK, "mutation_id": "change-1", "previous_revision": "rev-2"}
        for action, state in (
            ("edited", "open"), ("edited", "closed"), ("closed", "closed"), ("reopened", "open")
        ):
            with self.subTest(action=action, state=state):
                event = _event(action, state=state)
                row = decode_github(event, link, CONTEXT, "72", UPDATE)
                self.assertEqual(row.at, datetime(2026, 4, 4, 11, 25, tzinfo=UTC))
                self.assertEqual(row.effect_id, "change-1")
                self.assertEqual(row.params["action"], "github.issue.update")
                self.assertEqual(row.params["issue_number"], 17)
                self.assertEqual(row.params["expected_revision"], "rev-2")
                self.assertEqual(row.params["state"], state)

    def test_delivery_and_payload_cannot_supply_missing_mutation_metadata(self) -> None:
        event = _event("edited", mutation_id="not-trusted", previous_revision="not-trusted")
        for link in (
            {}, LINK, {**LINK, "mutation_id": "mut-2"}, {**LINK, "previous_revision": "v1"}
        ):
            with self.subTest(link=link):
                row = decode_github(event, link, CONTEXT, "72", UPDATE)
                self.assertEqual(row.effect_id, link.get("mutation_id"))
                self.assertEqual(row.params["expected_revision"], link.get("previous_revision"))

    def test_same_mutation_on_another_issue_retains_the_conflict(self) -> None:
        link = {**LINK, "mutation_id": "mut-9"}
        first = decode_github(_event("edited"), link, CONTEXT, "72", UPDATE)
        second = decode_github(_event("edited", id=914), link, CONTEXT, "72", UPDATE)
        self.assertEqual(first.effect_id, second.effect_id)
        self.assertEqual(first.params, second.params)
        self.assertNotEqual(first.identity, second.identity)

    def test_unknown_text_preserves_identity_for_conflict_detection(self) -> None:
        event = _event(title="Fix retry ", body="First line\r\nSecond line")
        row = decode_github(event, LINK, CONTEXT, "72", CREATE)
        self.assertIsNone(row.params["title_version_id"])
        self.assertIsNone(row.params["body_version_id"])
        self.assertEqual(row.identity, (913, 17, "Fix retry ", "First line\r\nSecond line"))
        event["payload"]["issue"]["body"] = "Unregistered content"
        changed = decode_github(event, LINK, CONTEXT, "72", CREATE)
        self.assertEqual(row.params, changed.params)
        self.assertNotEqual(row, changed)
        self.assertNotIn("Unregistered content", str(changed.params))

    def test_null_body_is_never_matched_as_an_empty_string(self) -> None:
        missing = decode_github(_event(body=None), LINK, CONTEXT, "72", CREATE)
        empty = decode_github(_event(body=""), LINK, CONTEXT, "72", CREATE)
        self.assertIsNone(missing.params["body_version_id"])
        self.assertEqual(empty.params["body_version_id"], "body-empty")
        self.assertNotEqual(missing.identity, empty.identity)

    def test_reject_other_accounts_pull_requests_and_contradictions(self) -> None:
        for event, profile in (
            ({**_event(), "event": "issue_comment"}, CREATE),
            ({**_event(), "delivery_id": ""}, CREATE),
            (_event(pull_request={}), CREATE),
            (_event("opened", state="closed"), CREATE),
            (_event("closed", state="open"), UPDATE),
            (_event("reopened", state="closed"), UPDATE),
            (_event("edited", state="draft"), UPDATE),
            (_event("labeled"), UPDATE),
            (_event("edited"), CREATE),
            (_event("opened"), UPDATE),
            (_event("opened"), "refund.v1"),
        ):
            with self.subTest(event=event, profile=profile), self.assertRaises(InputError):
                decode_github(event, LINK, CONTEXT, "72", profile)
        with self.assertRaises(InputError):
            decode_github(_event(), LINK, CONTEXT, "54", CREATE)
        with self.assertRaises(InputError):
            decode_github(_event("edited"), {**LINK, "event_id": "other"}, CONTEXT, "72", UPDATE)

    def test_reject_invalid_ids_timestamps_and_text_without_echoing_values(self) -> None:
        for path, invalid in (
            ("repository.owner.id", False),
            ("repository.id", "308"),
            ("issue.id", 0),
            ("issue.number", True),
            ("issue.number", -1),
            ("issue.title", None),
            ("issue.body", ["private-content"]),
            ("issue.created_at", "2026-04-04T11:00:00"),
            ("issue.updated_at", "2026-04-04T13:25:00+02:00"),
            ("issue.updated_at", "2026-04-04T10:59:59Z"),
            ("issue.updated_at", "private-content"),
        ):
            with self.subTest(field=path, invalid=invalid):
                event = _event()
                row = event["payload"]
                *parents, field = path.split(".")
                for parent in parents:
                    row = row[parent]
                row[field] = invalid
                with self.assertRaises(InputError) as caught:
                    decode_github(event, LINK, CONTEXT, "72", CREATE)
                self.assertNotIn("private-content", str(caught.exception))
