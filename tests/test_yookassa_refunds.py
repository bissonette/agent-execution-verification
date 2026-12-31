"""Synthetic, already collected YooKassa pages. No network or merchant credentials."""

import unittest
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

from agent_reconcile import InputError
from agent_reconcile._refund import Receipt
from agent_reconcile.yookassa import yookassa_page


def _refund(**changes: object) -> dict[str, Any]:
    return {
        "id": "private-refund-1",
        "payment_id": "private-payment",
        "status": "succeeded",
        "created_at": "2026-03-20T13:14:15.046Z",
        "amount": {"currency": "RUB", "value": "5000.00"},
        "metadata": {"operation_id": "private-untrusted", "attempt_id": "private-untrusted"},
        **changes,
    }


def _page(*rows: object) -> dict[str, Any]:
    return {"type": "list", "items": list(rows)}


class YooKassaPageTests(unittest.TestCase):
    def rejected(self, page: Any) -> None:
        with self.assertRaises(InputError) as caught:
            yookassa_page(page)
        self.assertNotIn("private", str(caught.exception))
        self.assertNotIn("5000.00", str(caught.exception))

    def test_refund_identity_status_and_creation_time_are_preserved(self) -> None:
        page = _page(
            _refund(refund_authorization_details={"rrn": "private-reference"}),
            _refund(
                id="private-refund-2",
                status="canceled",
                cancellation_details={"party": "yoo_money", "reason": "insufficient_funds"},
            ),
            _refund(
                id="private-refund-3", status="pending", created_at="2026-03-20T10:00:00+00:00"
            ),
        )
        page["next_cursor"] = "private-cursor_2+3="
        original = deepcopy(page)
        receipts, cursor = yookassa_page(page)
        self.assertEqual(page, original)
        self.assertEqual(cursor, page["next_cursor"])
        self.assertIsInstance(receipts, tuple)
        self.assertEqual(
            receipts[0],
            Receipt(
                refund_id="private-refund-1",
                at=datetime(2026, 3, 20, 13, 14, 15, 46000, UTC),
                payment_id="private-payment",
                amount_minor=500000,
                currency="RUB",
                state="committed",
                resolution_us=1000,
            ),
        )
        self.assertEqual([r.state for r in receipts], ["committed", "failed", "pending"])
        self.assertEqual(receipts[2].at, datetime(2026, 3, 20, 10, tzinfo=UTC))
        self.assertNotIn("private-untrusted", repr(receipts))

    def test_last_page_empty_result_and_redelivery(self) -> None:
        self.assertEqual(yookassa_page(_page()), ((), None))
        receipts, cursor = yookassa_page(_page(_refund(), _refund()))
        self.assertIsNone(cursor)
        self.assertEqual(len(receipts), 2)
        self.assertEqual(receipts[0], receipts[1])
        self.assertEqual(len(yookassa_page(_page(*[_refund()] * 100))[0]), 100)

    def test_page_shape_and_pagination_are_unambiguous(self) -> None:
        for page in (
            None, [], {}, {"type": "list"}, {"items": []},
            {"type": "error", "description": "private"},
            {"type": "list", "items": ()}, {"type": "list", "items": {}},
            {"type": "list", "items": None}, {"type": "list", "items": "private"},
            {**_page(), "next_cursor": "private"},
            {**_page(_refund()), "cursor": "private"},
            _page(*[_refund()] * 101), _page(_refund(), None), _page("private"),
        ):
            with self.subTest(page_type=type(page)):
                self.rejected(page)
        for cursor in (None, "", " ", "private value", "private\n", 9, True, [], {}):
            with self.subTest(cursor_type=type(cursor)):
                self.rejected({**_page(_refund()), "next_cursor": cursor})

    def test_required_fields_cannot_be_substituted_by_metadata(self) -> None:
        for field in ("id", "payment_id", "amount", "created_at", "status"):
            with self.subTest(field=field):
                row = _refund()
                row["metadata"][field] = row.pop(field)
                self.rejected(_page(row))
        for field in ("id", "payment_id"):
            for bad in (None, "", " ", 3, True, [], "private id", "private\n", "a\x7f", "а"):
                with self.subTest(field=field, kind=type(bad)):
                    self.rejected(_page(_refund(**{field: bad})))

    def test_no_inferred_status_or_timestamp(self) -> None:
        for status in ("success", "cancelled", "SUCCEEDED", "private", None, {}, [], True):
            with self.subTest(kind=type(status)):
                self.rejected(_page(_refund(status=status)))
        for created in (
            None, 1, datetime(2026, 1, 1, tzinfo=UTC), "private",
            "2026-03-20T10:00:00", "2026-03-20T10:00:00+03:00",
            "2026-02-29T10:00:00Z", "2026-03-20T10:00:00.1234567Z",
        ):
            with self.subTest(kind=type(created)):
                self.rejected(_page(_refund(created_at=created)))

    def test_integer_conversion_is_exact_even_beyond_float_precision(self) -> None:
        cases = (("0.01", 1), ("1.10", 110), ("90071992547409.93", 9007199254740993))
        for value, expected in cases:
            with self.subTest(value=value):
                row = _refund(amount={"currency": "RUB", "value": value})
                receipts, _ = yookassa_page(_page(row))
                self.assertIs(type(receipts[0].amount_minor), int)
                self.assertEqual(receipts[0].amount_minor, expected)

    def test_exact_rub_amount_without_rounding_or_coercion(self) -> None:
        for amount in (
            None, {}, [], "private", {"currency": "RUB"}, {"value": "1.00"},
            {"value": "1.00", "currency": "USD"}, {"value": "1.00", "currency": "rub"},
        ):
            with self.subTest(kind=type(amount)):
                self.rejected(_page(_refund(amount=amount)))
        for value in (
            None, True, 1, 1.0, {}, [], "", ".01", "1", "1.", "1.0", "1.001", "0.00",
            "-1.00", "+1.00", "1,00", "1e9", "NaN", "1_0.00", "١.٠٠", " 1.00", "1.00\n",
        ):
            with self.subTest(value=value):
                self.rejected(_page(_refund(amount={"currency": "RUB", "value": value})))
