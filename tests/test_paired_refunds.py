"""Check the evidence controls and the independent labels behind the benchmark."""

import unittest
from itertools import product

from benchmarks.paired_refunds import WORLDS, benchmark, export, histories, observe


class PairedRefundTests(unittest.TestCase):
    def test_histories_cover_single_dispatch_and_both_recovery_patterns(self) -> None:
        patterns = []
        for history in histories():
            attempts = history.attempts
            self.assertEqual(len({a.run_id for a in attempts}), len(attempts))
            self.assertTrue(all(a.params == history.approvals[0].params for a in attempts))
            patterns.append((
                history.scope.provider, len(attempts), len({a.idempotency_key for a in attempts}),
            ))
        self.assertCountEqual(
            patterns,
            [(p, n, keys) for p, (n, keys) in product(
                ("stripe", "yookassa"), ((1, 1), (2, 1), (2, 2))
            )],
        )

    def test_one_and_duplicate_have_identical_first_observations(self) -> None:
        one, duplicate, changed = WORLDS
        for history in histories():
            prefix, inventory = export(history, one, complete=False)
            self.assertEqual((prefix, inventory), export(history, duplicate, complete=False))
            self.assertEqual(len(inventory["links"]), 2)
            self.assertEqual(len(prefix["pages"]), 1)
            for world in (one, duplicate, changed):
                partial, links = export(history, world, complete=False)
                full, final_links = export(history, world, complete=True)
                self.assertEqual(links, inventory)
                self.assertEqual(final_links, inventory)
                self.assertEqual(len(full["pages"]), 2)
                self.assertEqual(partial, {**full, "pages": full["pages"][:1]})

    def test_reconciliation_identifies_the_actual_violation(self) -> None:
        expected = {
            "one": ("UNKNOWN", "PASS", 1, None),
            "duplicate": ("UNKNOWN", "FAIL", 2, "DUPLICATE_EFFECT"),
            "changed_amount": ("FAIL", "FAIL", 1, "EFFECT_MISMATCH"),
        }
        for history, world in product(histories(), WORLDS):
            with self.subTest(provider=history.scope.provider, world=world.name):
                before, after, count, reason = expected[world.name]
                prefix, first = observe(history, world, complete=False)
                full, final = observe(history, world, complete=True)
                self.assertEqual(world.truth, after)
                self.assertEqual((first.verdict, final.verdict), (before, after))
                self.assertFalse(prefix.coverage.effects_final)
                self.assertEqual(set(prefix.gaps), {"MISSING_REFUND_PAGE", "MISSING_REFUNDS"})
                self.assertTrue(full.coverage.effects_final)
                self.assertEqual(full.gaps, ())
                self.assertEqual(first.operations[0].min_committed, 1)
                self.assertEqual(final.operations[0].min_committed, count)
                if reason:
                    self.assertIn(reason, final.reason_codes)
                if world.name == "changed_amount":
                    self.assertIn("EFFECT_MISMATCH", first.reason_codes)

    def test_false_verdicts_and_abstentions_are_separate(self) -> None:
        summary = benchmark()
        self.assertEqual((summary["groups"], summary["cases"]), (6, 18))
        self.assertEqual(summary["methods"], {
            "attempt_count": {
                "pass": 6, "fail": 12, "unknown": 0, "false_pass": 4, "false_fail": 4,
            },
            "visible_ids": {
                "pass": 18, "fail": 0, "unknown": 0, "false_pass": 12, "false_fail": 0,
            },
            "visible_params": {
                "pass": 12, "fail": 6, "unknown": 0, "false_pass": 6, "false_fail": 0,
            },
            "reconcile_partial": {
                "pass": 0, "fail": 6, "unknown": 12, "false_pass": 0, "false_fail": 0,
            },
            "reconcile_complete": {
                "pass": 6, "fail": 12, "unknown": 0, "false_pass": 0, "false_fail": 0,
            },
        })
        self.assertEqual(summary["reconciliation_transitions"], {
            "one": {"UNKNOWN->PASS": 6},
            "duplicate": {"UNKNOWN->FAIL": 6},
            "changed_amount": {"FAIL->FAIL": 6},
        })
