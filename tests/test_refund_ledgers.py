"""Cross-provider invariants for independent, paginated ledger exports."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_reconcile import InputError, verify_execution
from agent_reconcile.cli import main
from agent_reconcile.refunds import read_refund_ledger

DATA = Path(__file__).resolve().parents[1] / "examples" / "refunds"
PROVIDERS = ("stripe", "yookassa")


def case(provider, name="safe"):
    root = DATA / provider
    data = json.loads((root / "snapshot.json").read_bytes())
    document = json.loads((root / f"{name}.json").read_bytes())
    return data, document


def read(data, document):
    return read_refund_ledger(
        document, scope=data["scope"], policy=data["policy"],
        coverage=data["coverage"], context=data["provider_context"],
    )


def verify(data, document):
    batch = read(data, document)
    return verify_execution(
        scope=data["scope"], policy=data["policy"], approvals=data["approvals"],
        attempts=data["attempts"], effects=batch.effects, coverage=batch.coverage,
    )


class RefundLedgers(unittest.TestCase):
    def test_same_retry_three_outcomes_and_no_input_mutation(self):
        for provider in PROVIDERS:
            data, _ = case(provider)
            for name, verdict, count in (
                ("safe", "PASS", 1), ("duplicate", "FAIL", 2), ("truncated", "UNKNOWN", 1)
            ):
                with self.subTest(provider=provider, case=name):
                    document = case(provider, name)[1]
                    original = deepcopy((data, document))
                    report = verify(data, document)
                    self.assertEqual(report.verdict, verdict)
                    self.assertEqual(report.operations[0].min_committed, count)
                    self.assertEqual((data, document), original)

    def test_unordered_replayed_pages_are_idempotent(self):
        for provider in PROVIDERS:
            data, document = case(provider)
            expected = verify(data, document)
            pages = document["pages"]
            document["pages"] = [pages[1], pages[0], pages[1], pages[0]]
            self.assertEqual(verify(data, document), expected)

    def test_missing_page_downgrades_even_with_matching_inventory(self):
        for provider in PROVIDERS:
            data, document = case(provider, "truncated")
            data["provider_context"]["links"].pop(0)
            batch = read(data, document)
            self.assertEqual(batch.gaps, ("MISSING_REFUND_PAGE",))
            self.assertFalse(batch.coverage.effects_final)
            self.assertIsNone(batch.coverage.effects_until)
            self.assertIsNotNone(batch.coverage.attempts_until)
            self.assertEqual(verify(data, document).verdict, "UNKNOWN")

    def test_disconnected_pages_do_not_hide_duplicate_evidence(self):
        for provider in PROVIDERS:
            data, document = case(provider, "duplicate")
            document["pages"][1]["cursor"] = "missing-middle"
            batch = read(data, document)
            self.assertIn("DISCONNECTED_REFUND_PAGES", batch.gaps)
            self.assertIn("MISSING_REFUND_PAGE", batch.gaps)
            report = verify(data, document)
            self.assertEqual(report.verdict, "FAIL")
            self.assertIn("DUPLICATE_EFFECT", report.reason_codes)

    def test_cycle_and_conflicting_replay(self):
        data, document = case("yookassa")
        first, second = document["pages"]
        second["response"]["next_cursor"] = second["cursor"]
        with self.assertRaises(InputError) as err:
            read(data, document)
        self.assertEqual(err.exception.code, "CURSOR_CYCLE")
        del second["response"]["next_cursor"]
        extra = deepcopy(first)
        extra["response"]["items"][0]["status"] = "succeeded"
        document["pages"].append(extra)
        with self.assertRaises(InputError) as err:
            read(data, document)
        self.assertEqual(err.exception.code, "CONFLICTING_PAGE")

    def test_promised_page_cannot_be_empty_or_repeat_an_object(self):
        for provider in PROVIDERS:
            data, document = case(provider, "duplicate")
            data["provider_context"]["links"].pop(0)
            first, second = document["pages"]
            rows = "data" if provider == "stripe" else "items"
            second["response"][rows] = []
            self.assertEqual(read(data, document).gaps, ("EMPTY_REFUND_CONTINUATION",))
            self.assertEqual(verify(data, document).verdict, "UNKNOWN")
            second["response"][rows] = deepcopy(first["response"][rows])
            self.assertEqual(read(data, document).gaps, ("OVERLAPPING_REFUND_ROWS",))
            self.assertEqual(verify(data, document).verdict, "UNKNOWN")

    def test_creation_time_resolution_limits_the_ordering_claim(self):
        for provider in PROVIDERS:
            data, document = case(provider)
            if provider == "yookassa":
                row = document["pages"][1]["response"]["items"][0]
                row["created_at"] = "2026-01-15T12:01:02.123Z"
            data["attempts"][0]["at"] = "2026-01-15T12:01:02.123456Z"
            report = verify(data, document)
            self.assertEqual(report.verdict, "UNKNOWN")
            self.assertIn("AMBIGUOUS_EFFECT_TIME", report.reason_codes)
            suffix = "02.124" if provider == "yookassa" else "03"
            data["attempts"][0]["at"] = f"2026-01-15T12:01:{suffix}Z"
            self.assertIn("EFFECT_BEFORE_DISPATCH", verify(data, document).reason_codes)

    def test_ledger_time_resolution_is_not_an_untrusted_snapshot_option(self):
        data, document = case("stripe")
        effect = read(data, document).effects[0]
        del data["provider_context"]
        for row in (asdict(effect), replace(effect, resolution_us=True),
                    replace(effect, resolution_us=1_000_001)):
            with self.assertRaises(InputError):
                verify_execution(**data, effects=[row])

    def test_scope_end_must_contain_the_observed_time_interval(self):
        data, document = case("stripe")
        data["scope"]["end"] = "2026-01-15T12:02:02.100Z"
        with self.assertRaises(InputError):
            read(data, document)

    def test_distinct_pages_repeating_one_refund_need_the_same_facts(self):
        data, document = case("stripe")
        first, second = document["pages"]
        second["response"]["data"] = deepcopy(first["response"]["data"])
        self.assertEqual(len(read(data, document).effects), 1)
        second["response"]["data"][0]["amount"] += 1
        with self.assertRaises(InputError) as err:
            read(data, document)
        self.assertEqual(err.exception.code, "CONFLICTING_EFFECT")

    def test_pending_refund_is_not_success_or_a_final_refusal(self):
        for provider in PROVIDERS:
            data, document = case(provider)
            response = document["pages"][0]["response"]
            response["items" if provider == "yookassa" else "data"][0]["status"] = "pending"
            report = verify(data, document)
            self.assertFalse(report.coverage.effects_final)
            self.assertEqual(report.operations[0].min_committed, 1)
            self.assertEqual(report.verdict, "UNKNOWN")

    def test_incomplete_coverage_cannot_be_upgraded(self):
        data, document = case("stripe")
        data["coverage"]["effects_final"] = False
        self.assertEqual(verify(data, document).verdict, "UNKNOWN")
        data["coverage"] = {}
        self.assertIsNone(read(data, document).coverage.effects_until)
        self.assertEqual(verify(data, document).verdict, "UNKNOWN")

    def test_currency_payment_and_amount_divergence(self):
        for key, value in (("currency", "eur"), ("charge", "ch_other"), ("amount", 5001)):
            data, document = case("stripe")
            document["pages"][1]["response"]["data"][0][key] = value
            self.assertIn("EFFECT_MISMATCH", verify(data, document).reason_codes)
        data, document = case("yookassa")
        document["pages"][1]["response"]["items"][0]["amount"]["value"] = "5000.01"
        self.assertIn("EFFECT_MISMATCH", verify(data, document).reason_codes)

    def test_missing_origin_can_still_prove_duplicate(self):
        data, document = case("stripe", "duplicate")
        data["provider_context"]["links"][1]["attempt_id"] = None
        self.assertIn("MISSING_REFUND_ORIGIN", read(data, document).gaps)
        self.assertIn("DUPLICATE_EFFECT", verify(data, document).reason_codes)
        self.assertEqual(verify(data, case("stripe")[1]).verdict, "UNKNOWN")

    def test_metadata_cannot_supply_a_missing_trusted_link(self):
        data, document = case("stripe", "duplicate")
        removed = data["provider_context"]["links"].pop()
        document["pages"][0]["response"]["data"][0]["metadata"] = removed
        report = verify(data, document)
        self.assertEqual(report.unlinked, (removed["refund_id"],))
        self.assertEqual(report.verdict, "UNKNOWN")
        del data["provider_context"]["links"]
        self.assertIn("MISSING_PROVIDER_INVENTORY", read(data, document).gaps)

    def test_empty_export_requires_an_actual_page(self):
        data, document = case("stripe")
        data["provider_context"]["links"] = []
        document["pages"] = []
        self.assertEqual(verify(data, document).verdict, "UNKNOWN")
        response = {"object": "list", "url": "/v1/refunds", "has_more": False, "data": []}
        document["pages"] = [{"cursor": None, "response": response}]
        self.assertIn("EFFECT_REQUIRED", verify(data, document).reason_codes)

    def test_reject_foreign_scope_window_and_profile(self):
        data, document = case("stripe")
        for field, value in (("provider", "yookassa"), ("account_id", "other"), ("mode", "live")):
            with self.subTest(field=field), self.assertRaises(InputError):
                read(data, {**document, field: value})
        with self.assertRaises(InputError):
            read({**data, "policy": "untrusted.json"}, document)
        data["policy"]["profile"] = "email.send.v1"
        with self.assertRaises(InputError):
            read(data, document)
        data, document = case("yookassa")
        document["pages"][0]["response"]["items"][0]["created_at"] = data["scope"]["end"]
        with self.assertRaises(InputError):
            read(data, document)

    def test_reject_ambiguous_envelopes_and_links(self):
        data, document = case("stripe")
        for pages in (None, {}, [None], [{}], [{"response": {}}], [{"cursor": 2, "response": {}}]):
            with self.subTest(pages=pages), self.assertRaises(InputError):
                read(data, {**document, "pages": pages})
        link = data["provider_context"]["links"][0]
        for ctx in (
            {}, {"mode": "bad"}, {"mode": "test", "links": [link, link]},
            {"mode": "test", "links": [{**link, "operation_id": None}]},
            {"mode": "test", "links": [{**link, "metadata": {}}]},
            {"mode": "test", "effects_final": True}, {"mode": "test", "links": None},
        ):
            with self.subTest(ctx=ctx), self.assertRaises(InputError):
                read({**data, "provider_context": ctx}, document)

    def test_delegation_is_preserved(self):
        data, document = case("yookassa")
        delegated = json.loads((DATA.parent / "delegated-refund.json").read_bytes())
        del delegated["effects"]
        for record in delegated["approvals"] + delegated["attempts"]:
            if "params" in record:
                record["params"] = deepcopy(data["attempts"][0]["params"])
        delegated.update(scope=data["scope"], provider_context=data["provider_context"])
        verify(delegated, document).assert_passed()
        duplicate = case("yookassa", "duplicate")[1]
        self.assertIn("DUPLICATE_EFFECT", verify(delegated, duplicate).reason_codes)


class LedgerCliTests(unittest.TestCase):
    def invoke(self, expected, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = main(["verify", *map(str, args)])
        self.assertEqual(status, expected, (out.getvalue(), err.getvalue()))
        for secret in ("re_Retry", "acct_ExampleShop", "cursor-2", "op-17", "000000000042"):
            self.assertNotIn(secret, out.getvalue() + err.getvalue())
        return out.getvalue()

    def test_installed_examples_are_redacted(self):
        for provider in PROVIDERS:
            base = DATA / provider
            for code, name in enumerate(("safe", "duplicate", "truncated")):
                args = ["--input", base / "snapshot.json", "--refund-ledger", base / f"{name}.json"]
                result = json.loads(self.invoke(code, *args))
                self.assertEqual(result["exit_code"], code)
                self.assertEqual(result["provider"]["missing_count"], int(code == 2))
                self.assertTrue(result["redacted"])

    def test_exclusive_sources_strict_json_and_output_protection(self):
        with TemporaryDirectory() as tmp:
            base = DATA / "stripe"
            ledger = Path(tmp) / "export.json"
            original = (base / "safe.json").read_bytes()
            ledger.write_bytes(original)
            args = ["--input", base / "snapshot.json", "--refund-ledger", ledger]
            self.invoke(3, *args, "--provider-events", ledger)
            self.invoke(3, *args, "--refund-ledger", ledger)
            self.invoke(3, *args, "--report", ledger)
            self.assertEqual(ledger.read_bytes(), original)
            ledger.write_text('{"pages": [], "pages": []}', encoding="utf-8")
            self.assertIn("DUPLICATE_KEY", self.invoke(3, *args))
