"""Decode one already collected YooKassa GET /v3/refunds page, offline."""

import re
from collections.abc import Mapping
from typing import Literal

from ._refund import Receipt
from .inputs import _timestamp
from .models import InputError

_STATES: dict[str, Literal["committed", "failed", "pending"]] = {
    "succeeded": "committed",
    "canceled": "failed",
    "pending": "pending",
}


def _invalid(field: str) -> InputError:
    return InputError("INVALID_YOOKASSA_PAGE", f"Invalid YooKassa refund {field}")


def _identifier(value: object, field: str) -> str:
    if type(value) is not str or not re.fullmatch(r"[!-~]+", value):
        raise _invalid(field)
    return value


def _kopecks(amount: object) -> int:
    if not isinstance(amount, Mapping):
        raise _invalid("amount")
    currency, value = amount.get("currency"), amount.get("value")
    if type(currency) is not str or currency != "RUB":
        raise _invalid("amount.currency")
    if type(value) is not str or not re.fullmatch(r"[0-9]+\.[0-9]{2}", value):
        raise _invalid("amount.value")
    # Removing a validated decimal separator converts directly to kopecks.
    try:
        minor = int(value.replace(".", ""))
    except ValueError:  # Python can limit the length of decimal integer inputs.
        raise _invalid("amount.value") from None
    if minor <= 0:
        raise _invalid("amount.value")
    return minor


def _receipt(item: object) -> Receipt:
    if not isinstance(item, Mapping):
        raise _invalid("item")
    status = item.get("status")
    if type(status) is not str or status not in _STATES:
        raise _invalid("status")
    created = item.get("created_at")
    if type(created) is not str:
        raise _invalid("created_at")
    at = _timestamp(created, "YooKassa created_at")
    fraction = created.removesuffix("Z").removesuffix("+00:00").partition(".")[2]
    return Receipt(
        refund_id=_identifier(item.get("id"), "id"),
        at=at,
        payment_id=_identifier(item.get("payment_id"), "payment_id"),
        amount_minor=_kopecks(item.get("amount")),
        currency="RUB",
        state=_STATES[status],
        resolution_us=10 ** (6 - len(fraction)),
    )


def yookassa_page(response: Mapping[str, object]) -> tuple[tuple[Receipt, ...], str | None]:
    """Preserve each refund and the opaque continuation token in provider order.

    The timestamp records creation, not the time the refund settled. Pagination
    and dispatch links belong to the caller, never to the refund's metadata.
    """
    if not isinstance(response, Mapping) or set(response) - {"type", "items", "next_cursor"}:
        raise _invalid("page")
    kind, items = response.get("type"), response.get("items")
    if type(kind) is not str or kind != "list":
        raise _invalid("page type")
    if type(items) is not list or len(items) > 100:
        raise _invalid("items")
    cursor = None
    if "next_cursor" in response:
        if not items:
            raise _invalid("empty continuation page")
        cursor = _identifier(response["next_cursor"], "next_cursor")
    return tuple(_receipt(item) for item in items), cursor
