"""Hand-built counterexamples and accounting checks for the synthetic benchmark."""

import json
import subprocess
import sys
import unittest
from copy import deepcopy
from random import Random

from agent_reconcile import verify_execution
from benchmarks.refund_benchmark import (
    METHODS,
    Counts,
    Dispatch,
    History,
    Posting,
    classify,
    observe,
    run_benchmark,
    simulate,
)

REQUESTS = (Dispatch(5, 0, 0), Dispatch(15, 1, 0))
FIRST = Posting("first", 0, 6, True)
SECOND = Posting("second", 1, 16, True)


class ObservationTests(unittest.TestCase):
    def test_one_dispatch_can_create_two_refunds(self) -> None:
        history = History(REQUESTS[:1], (FIRST, Posting("second", 0, 7, True)))
        self.assertTrue(history.duplicates)
        snapshot = observe(history, "complete", Random(7))
        self.assertEqual(
            classify(snapshot),
            {"attempt_count": "PASS", "visible_commits": "FAIL", "idempotency": "FAIL"},
        )

    def test_safe_retry_and_redelivery(self) -> None:
        history = History(REQUESTS, (FIRST,))
        self.assertFalse(history.duplicates)
        snapshot = observe(history, "complete", Random(11))
        notice = snapshot["effects"][0]
        snapshot["effects"].extend([notice.copy(), {**notice, "event_id": "more"}])
        self.assertEqual(
            classify(snapshot),
            {"attempt_count": "FAIL", "visible_commits": "PASS", "idempotency": "PASS"},
        )

    def test_missing_refund_is_invisible_to_every_detector(self) -> None:
        safe = History(REQUESTS, (FIRST,))
        duplicate = History(REQUESTS, (FIRST, SECOND))
        self.assertNotEqual(safe.duplicates, duplicate.duplicates)
        # A prefix ending between the two commits yields indistinguishable observations.
        observed = observe(duplicate, "delayed", Random(1))
        self.assertEqual(observed, observe(safe, "delayed", Random(1)))
        self.assertEqual({row["effect_id"] for row in observed["effects"]}, {"first"})
        self.assertEqual(
            classify(observed),
            {"attempt_count": "FAIL", "visible_commits": "PASS", "idempotency": "UNKNOWN"},
        )
        self.assertEqual(classify(observe(duplicate, "complete", Random(1)))["idempotency"], "FAIL")

    def test_falsely_attested_completeness_can_hide_a_duplicate(self) -> None:
        # Deliberately outside the benchmark's honest-coverage model.
        history = History(REQUESTS, (FIRST, SECOND))
        observed = observe(history, "delayed", Random(1))
        self.assertTrue(history.duplicates)
        self.assertEqual({row["effect_id"] for row in observed["effects"]}, {"first"})
        self.assertEqual(classify(observed)["idempotency"], "UNKNOWN")
        incorrect = deepcopy(observed)
        incorrect["coverage"].update(effects_until=incorrect["scope"]["end"], effects_final=True)
        self.assertEqual(classify(incorrect)["idempotency"], "PASS")
        self.assertTrue(verify_execution(**incorrect).passed)

    def test_missing_finality_does_not_cancel_positive_evidence(self) -> None:
        snapshot = observe(History(REQUESTS, (FIRST, SECOND)), "unconfirmed", Random(19))
        self.assertFalse(snapshot["coverage"]["effects_final"])
        self.assertEqual(classify(snapshot)["idempotency"], "FAIL")

    def test_rule_is_measured_independently_of_completion(self) -> None:
        history = History(REQUESTS, (Posting("a", 0, 6, False), Posting("b", 1, 16, False)))
        self.assertFalse(history.duplicates)
        snapshot = observe(history, "complete", Random(23))
        snapshot["policy"]["require_effect"] = True
        self.assertEqual(verify_execution(**snapshot).verdict, "FAIL")
        self.assertEqual(classify(snapshot)["idempotency"], "PASS")
        self.assertEqual(classify(snapshot)["visible_commits"], "PASS")


class BenchmarkTests(unittest.TestCase):
    def test_provider_objects_are_distinct_and_linked_before_export(self) -> None:
        rng = Random(53)
        for _ in range(100):
            history = simulate(rng)
            self.assertEqual(len(history.ledger), len({r.reference for r in history.ledger}))
            for entry in history.ledger:
                self.assertGreater(entry.second, history.dispatches[entry.origin].second)
            visible = observe(history, "complete", rng)["effects"]
            supplied = {e["effect_id"] for e in visible if e["state"] == "committed"}
            self.assertEqual(supplied, {r.reference for r in history.ledger if r.committed})

    def test_uncertainty_and_incorrect_answers_are_distinct(self) -> None:
        counts = Counts()
        counts.add("PASS", duplicate=True, inconclusive=True)
        counts.add("PASS", duplicate=False, inconclusive=True)
        counts.add("FAIL", duplicate=False, inconclusive=False)
        counts.add("UNKNOWN", duplicate=True, inconclusive=True)
        self.assertEqual(counts.false_pass, 1)
        self.assertEqual(counts.false_fail, 1)
        self.assertEqual(counts.unjustified_pass, 2)
        self.assertEqual(counts.unknown, 1)

    def test_all_counts_reconcile(self) -> None:
        result = run_benchmark(seed=41, cases=150)
        groups = result["groups"]
        second = result["after_complete_export"]
        self.assertEqual(second["FAIL"], groups["all"]["hidden_duplicates"])
        self.assertEqual(second["PASS"], groups["partial"]["safe"])
        self.assertEqual(second["UNKNOWN"], 0)
        self.assertEqual(sum(second.values()), groups["all"]["inconclusive"])
        self.assertEqual(sum(result["observations"].values()), 150)
        self.assertEqual(groups["all"]["cases"], 150)
        self.assertEqual(groups["complete"]["cases"], result["observations"]["complete"])
        for group in groups.values():
            self.assertEqual(group["safe"] + group["duplicates"], group["cases"])
            for row in group["methods"].values():
                self.assertEqual(row["passed"] + row["failed"] + row["unknown"], group["cases"])
            visible = group["methods"]["visible_commits"]
            self.assertEqual(visible["false_pass"], group["hidden_duplicates"])
            self.assertEqual(visible["unjustified_pass"], group["inconclusive"])
            rule = group["methods"]["idempotency"]
            self.assertEqual(rule["unknown"], group["inconclusive"])
            self.assertEqual(rule["failed"], group["duplicates"] - group["hidden_duplicates"])
        for method in METHODS:
            for key, count in groups["all"]["methods"][method].items():
                parts = (groups[name]["methods"][method][key] for name in ("complete", "partial"))
                self.assertEqual(count, sum(parts))

    def test_reproducibility_across_processes(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "benchmarks.refund_benchmark",
                "--seed",
                "17",
                "--cases",
                "40",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        replay = json.loads(result.stdout)
        self.assertEqual(replay, run_benchmark(seed=17, cases=40))
        self.assertNotEqual(run_benchmark(seed=18, cases=40)["groups"], replay["groups"])

    def test_empty_experiments_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            run_benchmark(seed=17, cases=0)
