"""Verify SES envelope projection without AWS credentials, SDKs or network access."""

import unittest
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

from agent_reconcile import InputError
from agent_reconcile.ses import decode_ses, ses_event_id

ACCOUNT = "012345678901"
MESSAGE = "private-ses-message-42"
LINK = {"event_id": MESSAGE, "operation_id": "operation", "attempt_id": "request"}
SENDER = "Example Support <Sender+Support@example.org>"
RECIPIENT = "Customer+Ticket@example.net"


def _event(**fields: object) -> dict[str, Any]:
    return {
        "eventType": "Send",
        "send": {},
        "mail": {
            "messageId": MESSAGE,
            "timestamp": "2026-03-20T13:14:15.046Z",
            "sendingAccountId": ACCOUNT,
            "source": SENDER,
            "destination": [RECIPIENT],
            "commonHeaders": {
                "messageId": "private-header-id",
                "from": ["untrusted@example.org"],
                "to": ["untrusted@example.net"],
            },
            "tags": {"message_version_id": ["private-version"], "operation_id": ["wrong"]},
            **fields,
        },
    }


class SesEventTests(unittest.TestCase):
    def rejected(self, event: dict[str, Any], link: dict[str, Any] | None = None) -> None:
        with self.assertRaises(InputError) as caught:
            decode_ses(event, link if link is not None else LINK, ACCOUNT)
        for token in ("private", ACCOUNT, "example.org", "example.net"):
            self.assertNotIn(token, str(caught.exception))

    def test_exact_envelope_values_and_archive_version(self) -> None:
        event = _event()
        original = deepcopy(event)
        link = {**LINK, "message_version_id": "archive-v4"}
        observed = decode_ses(event, link, ACCOUNT)
        self.assertEqual(event, original)
        self.assertEqual(ses_event_id(event), MESSAGE)
        self.assertEqual((observed.event_id, observed.effect_id), (MESSAGE, MESSAGE))
        self.assertEqual(observed.at, datetime(2026, 3, 20, 13, 14, 15, 46000, UTC))
        self.assertEqual(
            observed.params,
            {
                "action": "email.send",
                "sender_id": SENDER,
                "recipient_id": RECIPIENT,
                "message_version_id": "archive-v4",
            },
        )

    def test_headers_and_tags_never_supply_missing_archive_evidence(self) -> None:
        event = _event(source="direct@example.org")
        del event["send"]
        event["mail"]["message_version_id"] = "private-injected-version"
        for link in ({}, LINK):
            with self.subTest(linked=bool(link)):
                observed = decode_ses(event, link, ACCOUNT)
                self.assertEqual(observed.effect_id, MESSAGE)
                self.assertEqual(observed.params["sender_id"], "direct@example.org")
                self.assertIsNone(observed.params["message_version_id"])

    def test_event_id_lookup_rejects_envelopes_mixed_arms_and_other_event_types(self) -> None:
        for event in (
            {"Type": "Notification", "Message": "private-sns-body"},
            {"notificationType": "Send", "mail": _event()["mail"]},
            {**_event(), "eventType": "Delivery"},
            {**_event(), "notificationType": "Bounce"},
            {**_event(), "delivery": {}},
            {**_event(), "send": []},
            {**_event(), "mail": None},
            {"eventType": "Send"},
        ):
            with self.subTest(event_type=event.get("eventType")):
                self.rejected(event)
                with self.assertRaises(InputError):
                    ses_event_id(event)

    def test_message_id_is_not_recovered_from_common_headers(self) -> None:
        for value in (None, "", " ", 7, "private id", "private\n"):
            with self.subTest(kind=type(value)):
                event = _event(messageId=value)
                self.rejected(event)
                with self.assertRaises(InputError):
                    ses_event_id(event)

    def test_receipt_must_match_the_selected_twelve_digit_account(self) -> None:
        with self.assertRaises(InputError) as caught:
            decode_ses(_event(), LINK, "999999999999")
        self.assertEqual(caught.exception.code, "PROVIDER_SCOPE_MISMATCH")
        self.assertNotIn(ACCOUNT, str(caught.exception))
        self.assertNotIn("999999999999", str(caught.exception))
        for account in (ACCOUNT[1:], ACCOUNT + "0", "０" + ACCOUNT[1:], "A" + ACCOUNT[1:]):
            with self.subTest(account=account), self.assertRaises(InputError):
                decode_ses(_event(sendingAccountId=account), LINK, account)
        self.rejected(_event(sendingAccountId=123456789012))

    def test_required_mail_fields_and_utc_timestamp(self) -> None:
        for field in ("messageId", "timestamp", "source", "sendingAccountId", "destination"):
            with self.subTest(field=field):
                event = _event()
                del event["mail"][field]
                self.rejected(event)
        for value in (None, 42, "private", "2026-03-20T13:14:15", "2026-03-20T13:14:15.1234567Z"):
            with self.subTest(kind=type(value)):
                self.rejected(_event(timestamp=value))

    def test_no_implicit_recipient_selection_or_address_lists(self) -> None:
        for destination in (
            None,
            [],
            RECIPIENT,
            [None],
            [" "],
            [RECIPIENT, RECIPIENT],
            [RECIPIENT, "another@example.org"],
            [f"{RECIPIENT},another@example.org"],
        ):
            with self.subTest(kind=type(destination)):
                self.rejected(_event(destination=destination))
        for value in (None, ["private"], "", "a@example.org,b@example.org", "a\n@example.org"):
            with self.subTest(kind=type(value)):
                self.rejected(_event(source=value))

    def test_foreign_or_invalid_version_link_is_never_used(self) -> None:
        self.rejected(_event(), {**LINK, "event_id": "private-other-message"})
        for version in (None, 42, " ", ["private-tag"]):
            with self.subTest(kind=type(version)):
                self.rejected(_event(), {**LINK, "message_version_id": version})
