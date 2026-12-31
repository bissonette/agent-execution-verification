"""Property tests for the evidence model. Hypothesis is a development extra."""

from __future__ import annotations

import json
import unittest
from copy import deepcopy
from pathlib import Path

from agent_reconcile import verify_execution

try:
    from hypothesis import example, given, settings
    from hypothesis import strategies as st
except ModuleNotFoundError as exc:
    if exc.name != "hypothesis":
        raise
    raise unittest.SkipTest("Install Hypothesis to run the property tests") from exc


CASES_PATH = Path(__file__).resolve().parents[1] / "refund-cases.json"
SNAPSHOTS = {
    case["id"]: case["input"]
    for case in json.loads(CASES_PATH.read_bytes())["cases"]
    if case["expected"]["verdict"] != "ERROR"
}
STREAMS = ("approvals", "attempts", "effects")
OBSERVED = tuple(key for key, value in SNAPSHOTS.items() if any(value[s] for s in STREAMS))
DISPATCHED = tuple(key for key, value in SNAPSHOTS.items() if value["attempts"])
RUN = settings(derandomize=True, max_examples=100, deadline=None)


class EvidenceProperties(unittest.TestCase):
    @RUN
    @given(st.sampled_from(tuple(SNAPSHOTS)), st.data())
    def test_permutations_preserve_the_report(self, case: str, data: st.DataObject) -> None:
        snapshot = deepcopy(SNAPSHOTS[case])
        before = verify_execution(**snapshot).to_dict()
        for source in STREAMS:
            rows = snapshot[source]
            order = data.draw(st.permutations(range(len(rows))), label=source)
            snapshot[source] = [rows[i] for i in order]
        self.assertEqual(verify_execution(**snapshot).to_dict(), before)

    @RUN
    @given(st.sampled_from(OBSERVED), st.data())
    def test_redelivery_preserves_the_report(self, case: str, data: st.DataObject) -> None:
        snapshot = deepcopy(SNAPSHOTS[case])
        before = verify_execution(**snapshot).to_dict()
        events = [(source, event) for source in STREAMS for event in snapshot[source]]
        extra = data.draw(st.lists(st.integers(0, len(events) - 1), min_size=1, max_size=10))
        for index in extra:
            source, event = events[index]
            snapshot[source].append(deepcopy(event))
        self.assertEqual(verify_execution(**snapshot).to_dict(), before)

    @RUN
    @given(st.sampled_from(DISPATCHED), st.integers(0, 1000), st.booleans())
    def test_run_ids_are_diagnostic(self, case: str, seed: int, merge: bool) -> None:
        snapshot = deepcopy(SNAPSHOTS[case])
        before = verify_execution(**snapshot).verdict
        for row in snapshot["attempts"]:
            row["run_id"] = f"run-{seed}" if merge else f"run-{seed}-{row['attempt_id']}"
        self.assertEqual(verify_execution(**snapshot).verdict, before)

    @RUN
    @given(st.sampled_from(tuple(SNAPSHOTS)), st.booleans())
    def test_incomplete_ledger_cannot_certify_safety(self, case: str, keep_rows: bool) -> None:
        snapshot = deepcopy(SNAPSHOTS[case])
        before = verify_execution(**snapshot).to_dict()
        snapshot["coverage"].update(effects_until=None, effects_final=False)
        if not keep_rows:
            snapshot["effects"] = []
        after = verify_execution(**snapshot)
        self.assertFalse(after.passed)
        if keep_rows:
            operations = after.to_dict()["operations"]
            for key, original in before["operations"].items():
                observed = operations[key]
                self.assertEqual(observed["min_committed"], original["min_committed"])
                if original["min_committed"] > 1:
                    self.assertEqual(observed["rules"]["idempotency"], "FAIL")

    @RUN
    @given(st.lists(st.integers(0, 9), max_size=30), st.sets(st.integers(0, 9)))
    @example([], set())
    @example([2, 2, 2, 3], {2})
    @example([1, 2, 1, 3], {1, 2, 3})
    def test_only_distinct_committed_refunds_count(
        self, notifications: list[int], successes: set[int]
    ) -> None:
        snapshot = deepcopy(SNAPSHOTS["retry_one_effect"])
        snapshot["policy"]["require_effect"] = False
        template = snapshot["effects"][0]
        # A provider can publish multiple confirmations with different event IDs.
        snapshot["effects"] = [
            {
                **template,
                "event_id": f"notice-{i}",
                "effect_id": f"ref-{number}",
                "state": "committed" if number in successes else "failed",
            }
            for i, number in enumerate(notifications)
        ]
        expected = {f"ref-{number}" for number in set(notifications) & successes}
        operation = verify_execution(**snapshot).to_dict()["operations"]["op-17"]
        self.assertEqual(operation["min_committed"], len(expected))
        self.assertEqual(set(operation["effect_ids"]), expected)
        self.assertEqual(operation["rules"]["idempotency"], "FAIL" if len(expected) > 1 else "PASS")
