"""Decode an unwrapped Amazon SES Send event for the single-recipient profile.

Send records acceptance by SES. It does not establish delivery to the mailbox.
"""

import re
from collections.abc import Mapping

from ._provider import Observation
from .inputs import _id, _timestamp
from .models import InputError

_OTHER_EVENTS = frozenset(
    {
        "notificationType", "Type", "Message", "Records",
        "bounce", "complaint", "delivery", "reject", "open", "click", "failure",
        "deliveryDelay", "subscription",
    }
)
_MAILBOX = re.compile(r"[^@,;<>\s]+@[^@,;<>\s]+")


def _invalid() -> InputError:
    return InputError("INVALID_SES_EVENT", "Expected one unwrapped SES Send event")


def _mail(event: Mapping[str, object]) -> tuple[str, Mapping[str, object]]:
    if not isinstance(event, Mapping) or event.get("eventType") != "Send":
        raise _invalid()
    if not _OTHER_EVENTS.isdisjoint(event) or not isinstance(event.get("send", {}), Mapping):
        raise _invalid()
    mail = event.get("mail")
    if not isinstance(mail, Mapping):
        raise _invalid()
    message = _id(mail.get("messageId"), "mail.messageId")
    if any(char.isspace() for char in message):
        raise _invalid()
    return message, mail


def ses_event_id(event: Mapping[str, object]) -> str:
    """Use the SES-assigned identifier, never the message's own headers."""
    return _mail(event)[0]


def _address(value: object) -> str:
    # Accept a single simple mailbox, optionally with a display name. Preserve
    # the exact observed string for comparison, including case and spelling.
    address = _id(value, "SES address")
    display = re.fullmatch(r"[^<>@]*<([^<>]+)>", address)
    if not _MAILBOX.fullmatch(display.group(1) if display else address):
        raise _invalid()
    return address


def decode_ses(
    event: Mapping[str, object], link: Mapping[str, object], account_id: str
) -> Observation:
    """Combine observed envelope addresses with an independent archive version."""
    message, mail = _mail(event)
    account = mail.get("sendingAccountId")
    if not isinstance(account, str) or not re.fullmatch(r"[0-9]{12}", account):
        raise _invalid()
    if account != account_id:
        raise InputError("PROVIDER_SCOPE_MISMATCH", "SES event belongs to another account")
    timestamp = mail.get("timestamp")
    destination = mail.get("destination")
    if not isinstance(timestamp, str) or not isinstance(destination, list) or len(destination) != 1:
        raise _invalid()
    if not isinstance(link, Mapping) or (link and link.get("event_id") != message):
        raise InputError("INVALID_SES_LINK", "Expected the archive link for this SES event")
    version = None
    if "message_version_id" in link:
        version = _id(link["message_version_id"], "message_version_id")
    return Observation(
        event_id=message,
        at=_timestamp(timestamp, "mail.timestamp"),
        effect_id=message,
        params={
            "action": "email.send",
            "sender_id": _address(mail.get("source")),
            "recipient_id": _address(destination[0]),
            "message_version_id": version,
        },
    )
