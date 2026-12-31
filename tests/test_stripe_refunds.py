"""Synthetic Stripe list responses. No Stripe SDK, account or network is needed."""

import unittest
from datetime import UTC, datetime
from typing import Any

from agent_reconcile.models import InputError
from agent_reconcile.stripe import stripe_page


def _refund(**changes: object) -> dict[str, Any]:
    return {
        "object": "refund",
        "id": "re_Refund-17",
        "charge": "ch_Order_42",
        "payment_intent": "pi_Other42",
        "amount": 1250,
        "currency": "usd",
        "created": 1_767_225_600,
        "status": "succeeded",
        "metadata": {"private": "do-not-export"},
        **changes,
    }


def _page(*rows: object, more: bool = False) -> dict[str, Any]:
    return {"object": "list", "url": "/v1/refunds", "has_more": more, "data": list(rows)}


class StripeRefundTests(unittest.TestCase):
    def test_cursor_uses_last_refund_even_with_matching_timestamps(self) -> None:
        newest = _refund(id="re_A", currency="jpy", amount=37)
        other = _refund(id="re_Z")
        rows, cursor = stripe_page(_page(newest, other, more=True))
        self.assertEqual(tuple(row.refund_id for row in rows), ("re_A", "re_Z"))
        self.assertEqual(cursor, "re_Z")
        self.assertEqual(rows[0].at, datetime(2026, 1, 1, tzinfo=UTC))
        self.assertEqual(rows[0].payment_id, "ch_Order_42")
        self.assertEqual((rows[0].currency, rows[0].amount_minor), ("JPY", 37))
        self.assertEqual((rows[1].currency, rows[1].amount_minor), ("USD", 1250))
        self.assertNotIn("do-not-export", repr(rows))
        self.assertEqual(stripe_page(_page(newest, other)), (rows, None))
        self.assertEqual(stripe_page(_page()), ((), None))

    def test_documented_statuses_include_explicit_null(self) -> None:
        for status, expected in (
            ("succeeded", "committed"),
            ("canceled", "failed"),
            ("failed", "failed"),
            ("requires_action", "pending"),
            ("pending", "pending"),
            (None, "pending"),
        ):
            with self.subTest(status=status):
                rows, _ = stripe_page(_page(_refund(status=status)))
                self.assertEqual(rows[0].state, expected)

    def test_page_size_and_pagination_marker(self) -> None:
        page = _page(*(_refund(id=f"re_{n}") for n in range(100)), more=True)
        self.assertEqual(stripe_page(page)[1], "re_99")
        page["data"].append(_refund(id="re_100"))
        with self.assertRaises(InputError):
            stripe_page(page)
        for changes in (
            {"object": "refund"},
            {"url": "/v1/charges/ch_Private/refunds"},
            {"data": ()},
            {"data": None},
            {"has_more": True},
            {"has_more": 0},
            {"has_more": "false"},
        ):
            with self.subTest(changes=changes), self.assertRaises(InputError):
                stripe_page({**_page(), **changes})

    def test_missing_fields_never_silently_disappear(self) -> None:
        for field in ("object", "url", "has_more", "data"):
            page = _page()
            del page[field]
            with self.subTest(page=field), self.assertRaises(InputError):
                stripe_page(page)
        for field in ("object", "id", "amount", "created", "charge", "currency", "status"):
            bad = _refund()
            del bad[field]
            with self.subTest(refund=field), self.assertRaises(InputError):
                stripe_page(_page(_refund(id="re_first"), bad))

    def test_invalid_refunds_do_not_fall_back_to_payment_intent_or_echo_secrets(self) -> None:
        for field, invalid in (
            ("object", ["charge"]),
            ("id", ["re_", "ch_123", "re_abc/private", "re_x\n", None]),
            ("charge", ["ch_", "pi_Other42", None, {"id": "ch_private"}]),
            ("amount", [True, 0, -1, 2.5, "12"]),
            ("created", [False, -1, 1.0, "0", 10**30]),
            ("currency", ["USD", "uSd", "us", "euro", "u\u015bd", 3]),
            ("status", ["unknown-private", "cancelled", [], False]),
        ):
            for value in invalid:
                with self.subTest(field=field, value=value):
                    with self.assertRaises(InputError) as caught:
                        stripe_page(_page(_refund(**{field: value})))
                    self.assertNotIn("private", str(caught.exception))
        with self.assertRaises(InputError):
            stripe_page(_page(None))
