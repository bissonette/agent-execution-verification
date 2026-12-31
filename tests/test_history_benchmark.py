"""Visibility controls for the cumulative refund benchmark."""

import unittest

from benchmarks.history_refunds import (
    SCENARIOS,
    accounting_rows,
    benchmark,
    compare,
    observations,
    snapshot_report,
)
from benchmarks.paired_refunds import WORLDS, export, histories


class HistoryBenchmarkTests(unittest.TestCase):
    def test_false_guarantee_can_make_two_worlds_indistinguishable(self) -> None:
        for gateway in histories():
            samples = {case.name: observations(gateway, case) for case in SCENARIOS}
            safe = samples["redelivery"]
            hidden = samples["never_visible_duplicate"]
            self.assertEqual(hidden.history, safe.history)
            first, last = samples["disappearing_duplicate"].history["reads"]
            self.assertEqual(last, safe.history["reads"][-1])
            self.assertEqual([len(r["links"]) for r in (first, last)], [2, 1])
            self.assertEqual([len(r["ledger"]["pages"]) for r in (first, last)], [2, 1])
            self.assertTrue(last["coverage"]["effects_final"])
            self.assertIsNotNone(last["coverage"]["effects_until"])
            self.assertEqual(snapshot_report(gateway, first, mode="test").verdict, "FAIL")

            currency = "USD" if gateway.scope.provider == "stripe" else "RUB"
            for sample, count in ((safe, 1), (hidden, 2)):
                self.assertEqual(sample.control_totals["totals"], [{
                    "currency": currency, "count": count, "amount_minor": count * 500_000,
                }])
            checked = compare(gateway, hidden)["history_with_totals"]
            self.assertEqual(checked.verdict, "UNKNOWN")
            self.assertIn("CONTROL_TOTALS_MISMATCH", checked.reason_codes)
            self.assertEqual(checked.operations[0].min_committed, 1)

    def test_accounting_uses_actual_minor_units_and_excludes_failed_rows(self) -> None:
        changed = next(w for w in WORLDS if w.name == "changed_amount")
        for gateway in histories():
            source, _ = export(gateway, changed, complete=True)
            currency = "USD" if gateway.scope.provider == "stripe" else "RUB"
            self.assertEqual(accounting_rows(source), [{
                "currency": currency, "count": 1, "amount_minor": 500_001,
            }])

    def test_pending_and_partial_views_are_not_claimed_final(self) -> None:
        for gateway in histories():
            docs = {case.name: observations(gateway, case).history for case in SCENARIOS}
            pending, success = docs["pending_to_success"]["reads"]
            key = "data" if gateway.scope.provider == "stripe" else "items"
            row = pending["ledger"]["pages"][0]["response"][key][0]
            self.assertEqual(row["status"], "pending")
            self.assertFalse(pending["coverage"]["effects_final"])
            self.assertEqual(snapshot_report(gateway, pending, mode="test").verdict, "UNKNOWN")
            self.assertEqual(success, docs["redelivery"]["reads"][-1])

            left, right = docs["split_duplicate"]["reads"]
            self.assertEqual(left["links"], right["links"])
            self.assertEqual(len(left["links"]), 2)
            observed = set()
            for read in (left, right):
                self.assertFalse(read["coverage"]["effects_final"])
                self.assertIsNone(read["coverage"]["effects_until"])
                self.assertEqual(snapshot_report(gateway, read, mode="test").verdict, "UNKNOWN")
                (page,) = read["ledger"]["pages"]
                observed.add(page["response"][key][0]["id"])
            self.assertEqual(observed, {link["refund_id"] for link in left["links"]})

    def test_duplicate_verdicts_are_backed_by_two_distinct_commitments(self) -> None:
        for gateway in histories():
            for case in SCENARIOS:
                if case.name not in ("disappearing_duplicate", "split_duplicate"):
                    continue
                reports = compare(gateway, observations(gateway, case))
                self.assertEqual(reports["latest"].operations[0].min_committed, 1)
                for method in ("history", "history_with_totals"):
                    self.assertEqual(reports[method].operations[0].min_committed, 2)
                    self.assertIn("DUPLICATE_EFFECT", reports[method].reason_codes)

    def test_results_include_the_negative_controls_and_separate_abstentions(self) -> None:
        result = benchmark()
        self.assertEqual((result["cases"], result["groups"]), (36, 6))
        expected = {
            "pending_to_success": ("PASS", "PASS", "PASS", "PASS", []),
            "redelivery": ("PASS", "PASS", "PASS", "PASS", []),
            "incomplete": ("PASS", "UNKNOWN", "UNKNOWN", "UNKNOWN", []),
            "split_duplicate": ("FAIL", "UNKNOWN", "FAIL", "FAIL", []),
            "disappearing_duplicate": ("FAIL", "PASS", "FAIL", "FAIL", [2]),
            "never_visible_duplicate": ("FAIL", "PASS", "PASS", "UNKNOWN", [1, 2]),
        }
        self.assertEqual(set(result["scenarios"]), set(expected))
        for name, (truth, latest, history, controlled, false_reads) in expected.items():
            self.assertEqual(result["scenarios"][name], {
                "truth": truth, "latest": {latest: 6}, "history": {history: 6},
                "history_with_totals": {controlled: 6},
                "false_complete_reads": false_reads,
            })
        self.assertEqual(result["methods"], {
            "latest": {
                "pass": 24, "fail": 0, "unknown": 12, "false_pass": 12, "false_fail": 0,
            },
            "history": {
                "pass": 18, "fail": 12, "unknown": 6, "false_pass": 6, "false_fail": 0,
            },
            "history_with_totals": {
                "pass": 12, "fail": 12, "unknown": 12, "false_pass": 0, "false_fail": 0,
            },
        })
