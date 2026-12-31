"""Independent account totals constrain the last read, never the earlier observations."""

import json
import unittest
from copy import deepcopy
from pathlib import Path
from typing import Any

from agent_reconcile import InputError
from agent_reconcile.history import verify_refund_history

DATA = Path(__file__).resolve().parents[1] / "examples" / "refunds"
AMOUNTS = {"stripe": ("USD", 5000), "yookassa": ("RUB", 500000)}
Record = dict[str, Any]


def _total(currency: str, amount: int, count: int = 1) -> Record:
    return {"currency": currency, "count": count, "amount_minor": amount}


def _case(provider: str, *names: str) -> tuple[Record, Record, Record]:
    directory = DATA / provider
    base = json.loads((directory / "snapshot.json").read_bytes())
    context = base.pop("provider_context")
    coverage = {k: base["coverage"].pop(k) for k in ("effects_until", "effects_final")}
    reads = [
        {
            "ledger": json.loads((directory / f"{name}.json").read_bytes()),
            "links": deepcopy(context["links"]),
            "observed_at": f"2026-01-15T12:{minute:02d}:00Z",
            "coverage": coverage.copy(),
        }
        for minute, name in enumerate(names, 11)
    ]
    history = {"mode": context["mode"], "reads": reads}
    control = {
        **{k: base["scope"][k] for k in ("tenant_id", "account_id", "provider", "start", "end")},
        "mode": context["mode"],
        "as_of": reads[-1]["observed_at"],
        "totals": [_total(*AMOUNTS[provider])],
    }
    return history, base, control


class HistoryControlTotals(unittest.TestCase):
    def rejected(self, history: Record, base: Record, control: Any) -> None:
        with self.assertRaises(InputError) as caught:
            verify_refund_history(history, **base, control_totals=control)
        for token in ("private", "acct_ExampleShop", "re_First", "ch_Invoice42", "op-17"):
            self.assertNotIn(token, str(caught.exception))

    def test_match_ignores_declines_and_does_not_count_redelivery(self) -> None:
        for provider in AMOUNTS:
            with self.subTest(provider=provider):
                history, base, control = _case(provider, "safe", "safe")
                pages = history["reads"][1]["ledger"]["pages"]
                pages.extend(deepcopy(pages))
                original = deepcopy((history, base, control))
                default = verify_refund_history(history, **base)
                explicit = verify_refund_history(history, **base, control_totals=None)
                self.assertEqual(explicit, default)
                self.assertTrue(all(step.control_totals is None for step in default.steps))
                checked = verify_refund_history(history, **base, control_totals=control)
                self.assertEqual(checked.verdict, "PASS")
                self.assertEqual(checked.steps[:-1], default.steps[:-1])
                self.assertEqual(checked.steps[-1].control_totals, "MATCH")
                self.assertEqual((history, base, control), original)

    def test_hidden_retry_and_missing_journal_entry_in_every_read(self) -> None:
        for provider, (currency, amount) in AMOUNTS.items():
            with self.subTest(provider=provider):
                history, base, control = _case(provider, "duplicate", "duplicate")
                for read in history["reads"]:
                    # Hide the newer refund and its journal entry. The remaining page
                    # looks complete and the gateway still shows two dispatches.
                    pages = read["ledger"]["pages"]
                    del pages[0]
                    pages[0]["cursor"] = None
                    read["links"].pop()
                baseline = verify_refund_history(history, **base)
                baseline.assert_passed()
                control["totals"] = [_total(currency, 2 * amount, 2)]
                result = verify_refund_history(history, **base, control_totals=control)
                self.assertEqual(result.steps[:-1], baseline.steps[:-1])
                last = result.steps[-1]
                self.assertEqual(last.control_totals, "MISMATCH")
                self.assertEqual(last.verdict, "UNKNOWN")
                self.assertEqual(result.report.verdict, "UNKNOWN")
                self.assertEqual(result.report.operations[0].min_committed, 1)
                self.assertIn("CONTROL_TOTALS_MISMATCH", last.reason_codes)
                self.assertIn("CONTROL_TOTALS_MISMATCH", result.reason_codes)
                self.assertNotIn("DUPLICATE_EFFECT", result.reason_codes)

    def test_all_currencies_counts_and_amounts_must_match_individually(self) -> None:
        history, base, control = _case("stripe", "safe")
        for totals in (
            [], [_total("EUR", 5000)], [_total("USD", 5000, 2)], [_total("USD", 5001)],
            [_total("USD", 5000), _total("EUR", 1)],
        ):
            with self.subTest(totals=totals):
                doc = {**control, "totals": totals}
                result = verify_refund_history(history, **base, control_totals=doc)
                self.assertEqual(result.verdict, "UNKNOWN")
                self.assertEqual(result.steps[-1].control_totals, "MISMATCH")

    def test_balancing_across_currencies_cannot_mask_an_error(self) -> None:
        history, base, control = _case("stripe", "duplicate")
        # Give the second successful refund its own independently approved operation.
        read = history["reads"][0]
        read["ledger"]["pages"][0]["response"]["data"][0].update(currency="eur", amount=1700)
        read["links"][1]["operation_id"] = "op-euro"
        base["scope"]["expected_operations"].append("op-euro")
        grant = deepcopy(base["approvals"][0])
        grant.update(event_id="grant-euro", operation_id="op-euro", approval_id="approval-euro")
        grant["params"].update(currency="EUR", amount_minor=1700)
        base["approvals"].append(grant)
        base["attempts"][1].update(
            operation_id="op-euro", approval_id="approval-euro", params=deepcopy(grant["params"])
        )
        totals = [_total("EUR", 1700), _total("USD", 5000)]
        for order in (totals, totals[::-1]):
            control["totals"] = order
            result = verify_refund_history(history, **base, control_totals=control)
            self.assertEqual(result.steps[-1].control_totals, "MATCH")
            result.assert_passed()
        control["totals"] = [_total("EUR", 1701), _total("USD", 4999)]
        mismatch = verify_refund_history(history, **base, control_totals=control)
        self.assertEqual(mismatch.steps[-1].control_totals, "MISMATCH")
        self.assertEqual(mismatch.verdict, "UNKNOWN")

    def test_no_rounding_above_the_exact_float_range(self) -> None:
        history, base, control = _case("stripe", "safe")
        amount = 2**53 + 1
        for event in base["approvals"] + base["attempts"]:
            event["params"]["amount_minor"] = amount
        for page in history["reads"][0]["ledger"]["pages"]:
            page["response"]["data"][0]["amount"] = amount
        control["totals"] = [_total("USD", amount)]
        verify_refund_history(history, **base, control_totals=control).assert_passed()
        control["totals"] = [_total("USD", amount - 1)]
        result = verify_refund_history(history, **base, control_totals=control)
        self.assertEqual(result.verdict, "UNKNOWN")

    def test_sums_include_retained_successes_and_cannot_erase_a_proven_duplicate(self) -> None:
        for provider, (currency, amount) in AMOUNTS.items():
            history, base, control = _case(provider, "duplicate", "truncated")
            for count, comparison in ((2, "MATCH"), (1, "MISMATCH")):
                with self.subTest(provider=provider, count=count):
                    control["totals"] = [_total(currency, count * amount, count)]
                    result = verify_refund_history(history, **base, control_totals=control)
                    self.assertEqual(result.steps[-1].control_totals, comparison)
                    self.assertEqual(result.verdict, "FAIL")
                    self.assertIn("DUPLICATE_EFFECT", result.reason_codes)
                    self.assertEqual(result.report.operations[0].min_committed, 2)
                    if count == 1:
                        self.assertIn("CONTROL_TOTALS_MISMATCH", result.reason_codes)

    def test_match_never_supplies_missing_coverage_links_or_finality(self) -> None:
        for gap in ("truncated", "journal", "coverage", "pending"):
            with self.subTest(gap=gap):
                name = "truncated" if gap == "truncated" else "safe"
                history, base, control = _case("stripe", name)
                read = history["reads"][0]
                if gap == "journal":
                    del read["links"]
                elif gap == "coverage":
                    read["coverage"] = {}
                elif gap == "pending":
                    read["ledger"]["pages"][0]["response"]["data"][0]["status"] = "pending"
                baseline = verify_refund_history(history, **base)
                result = verify_refund_history(history, **base, control_totals=control)
                self.assertEqual(result.steps[-1].control_totals, "MATCH")
                self.assertEqual(result.verdict, "UNKNOWN")
                self.assertEqual(result.report.coverage, baseline.report.coverage)

    def test_control_totals_cannot_override_a_visible_amount_change(self) -> None:
        history, base, control = _case("stripe", "safe")
        history["reads"][0]["ledger"]["pages"][1]["response"]["data"][0]["amount"] = 5001
        for amount, comparison in ((5000, "MISMATCH"), (5001, "MATCH")):
            with self.subTest(amount=amount):
                control["totals"] = [_total("USD", amount)]
                result = verify_refund_history(history, **base, control_totals=control)
                self.assertEqual(result.steps[-1].control_totals, comparison)
                self.assertEqual(result.verdict, "FAIL")
                self.assertIn("EFFECT_MISMATCH", result.reason_codes)

    def test_empty_totals_match_no_successful_refunds(self) -> None:
        history, base, control = _case("stripe", "safe")
        base["policy"]["require_effect"] = False
        history["reads"][0]["ledger"]["pages"][1]["response"]["data"][0]["status"] = "failed"
        control["totals"] = []
        result = verify_refund_history(history, **base, control_totals=control)
        self.assertEqual(result.steps[-1].control_totals, "MATCH")
        result.assert_passed()

    def test_contradicted_empty_ledger_cannot_prove_absence_of_a_required_effect(self) -> None:
        history, base, control = _case("stripe", "safe")
        read = history["reads"][0]
        read["links"] = []
        pages = read["ledger"]["pages"]
        del pages[1:]
        pages[0]["response"].update(data=[], has_more=False)
        baseline = verify_refund_history(history, **base)
        self.assertIn("EFFECT_REQUIRED", baseline.reason_codes)
        checked = verify_refund_history(history, **base, control_totals=control)
        self.assertEqual(checked.verdict, "UNKNOWN")
        self.assertEqual(checked.report.operations[0].min_committed, 0)
        self.assertNotIn("EFFECT_REQUIRED", checked.reason_codes)
        self.assertIn("CONTROL_TOTALS_MISMATCH", checked.reason_codes)

    def test_control_header_is_exact_and_bound_to_the_last_read(self) -> None:
        history, base, control = _case("stripe", "safe", "safe")
        for field in control:
            with self.subTest(missing=field):
                self.rejected(history, base, {k: v for k, v in control.items() if k != field})
        for key, value in (
            ("provider", "yookassa"), ("account_id", "private-account"), ("mode", "live"),
            ("tenant_id", "private-tenant"), ("start", "2026-01-15T12:00:00.000001Z"),
            ("end", "2026-01-15T12:09:59.999999Z"), ("as_of", history["reads"][0]["observed_at"]),
            ("as_of", "2026-01-15T12:12:00.000001Z"), ("as_of", "2026-01-15T12:12:00"),
            ("as_of", None), ("private-extra", "private-value"),
        ):
            with self.subTest(field=key):
                self.rejected(history, base, {**control, key: value})
        for malformed in (True, [], "private.json", 7):
            self.rejected(history, base, malformed)

    def test_totals_are_an_exact_list_of_unique_positive_integer_rows(self) -> None:
        history, base, control = _case("stripe", "safe")
        row = control["totals"][0]
        for totals in (
            None, {}, (), "private", [None], [False], [row, row.copy()], [{**row, "private": 1}],
            [_total("USD", 1, 2)],  # Two positive refunds cannot add up to one cent.
        ):
            with self.subTest(kind=type(totals)):
                self.rejected(history, base, {**control, "totals": totals})
        for field in row:
            incomplete = {k: v for k, v in row.items() if k != field}
            self.rejected(history, base, {**control, "totals": [incomplete]})
            values = (
                ("usd", "Usd", "EU", "USDD", "USD\n", "АВС", "A1B", None, [], 7)
                if field == "currency" else (None, 0, -1, True, False, 1.0, "1", [], {})
            )
            for invalid in values:
                with self.subTest(field=field, kind=type(invalid)):
                    malformed = {**row, field: invalid}
                    self.rejected(history, base, {**control, "totals": [malformed]})

    def test_private_totals_do_not_appear_in_diagnostics_or_step_summaries(self) -> None:
        history, base, control = _case("stripe", "safe")
        control["totals"] = [_total("XYZ", 9135792468, 7654321)]
        result = verify_refund_history(history, **base, control_totals=control)
        with self.assertRaises(AssertionError) as caught:
            result.assert_passed()
        text = json.dumps(result.to_dict()) + repr(result.steps) + str(caught.exception)
        for secret in ("9135792468", "7654321", "XYZ", "ch_Invoice42", "acct_ExampleShop", "op-17"):
            self.assertNotIn(secret, text)
