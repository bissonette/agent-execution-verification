"""Decode one trusted Stripe GET /v1/refunds response without network access."""

import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Literal

from ._refund import Receipt
from .models import InputError

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_STATES: dict[str | None, Literal["committed", "failed", "pending"]] = {
    "succeeded": "committed",
    "failed": "failed",
    "canceled": "failed",
    "pending": "pending",
    "requires_action": "pending",
    None: "pending",
}


def _invalid() -> InputError:
    return InputError("INVALID_STRIPE_REFUND", "Expected a Stripe refund with a charge ID")


def _identifier(value: object, prefix: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(prefix + r"[A-Za-z0-9][A-Za-z0-9_-]*", value):
        raise _invalid()
    return value


def _receipt(row: object) -> Receipt:
    if not isinstance(row, Mapping) or row.get("object") != "refund":
        raise _invalid()
    amount, created, currency = row.get("amount"), row.get("created"), row.get("currency")
    if type(amount) is not int or amount <= 0 or type(created) is not int or created < 0:
        raise _invalid()
    if not isinstance(currency, str) or not re.fullmatch("[a-z]{3}", currency):
        raise _invalid()

    # A missing property is a malformed export. Stripe permits an explicit null.
    if "status" not in row:
        raise _invalid()
    status = row["status"]
    if status is not None and not isinstance(status, str):
        raise _invalid()
    state = _STATES.get(status)
    if state is None:
        raise _invalid()
    try:
        at = _EPOCH + timedelta(seconds=created)
    except OverflowError:
        raise _invalid() from None
    return Receipt(
        refund_id=_identifier(row.get("id"), "re_"),
        at=at,
        payment_id=_identifier(row.get("charge"), "ch_"),
        amount_minor=amount,
        currency=currency.upper(),
        state=state,
    )


def stripe_page(response: Mapping[str, object]) -> tuple[tuple[Receipt, ...], str | None]:
    """Preserve provider order and return the next starting_after cursor, if any."""
    if (
        not isinstance(response, Mapping)
        or response.get("object") != "list"
        or response.get("url") != "/v1/refunds"
    ):
        raise InputError("INVALID_STRIPE_PAGE", "Expected a Stripe refunds list")
    more, data = response.get("has_more"), response.get("data")
    if (
        type(more) is not bool
        or not isinstance(data, list)
        or len(data) > 100
        or (more and not data)
    ):
        raise InputError("INVALID_STRIPE_PAGE", "Invalid Stripe refund page or pagination marker")
    receipts = tuple(_receipt(row) for row in data)
    return receipts, receipts[-1].refund_id if more else None
