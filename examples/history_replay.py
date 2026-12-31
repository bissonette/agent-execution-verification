"""Replay three synthetic collection histories and print a Markdown CI summary."""

import json
from pathlib import Path
from typing import Any

from agent_reconcile import RefundHistoryReport, verify_refund_history

DATA = Path(__file__).with_name("history")


def _load(name: str) -> dict[str, Any]:
    return json.loads((DATA / f"{name}.json").read_bytes())


def replay() -> dict[str, RefundHistoryReport]:
    """The two masked cases differ only in the availability of accounting totals."""
    snapshot = _load("snapshot")
    totals = _load("totals")
    return {
        "Retry canceled": verify_refund_history(_load("cleared"), **snapshot),
        "Duplicate disappears": verify_refund_history(_load("duplicate"), **snapshot),
        "Hidden from both exports": verify_refund_history(_load("masked"), **snapshot),
        "Same exports with totals": verify_refund_history(
            _load("masked"), control_totals=totals, **snapshot
        ),
    }


def main() -> None:
    print("## Refund history replay")
    print()
    print("Synthetic cases. Each row uses the same approval and gateway attempts.")
    print()
    print("| Case | Decisions by read | Last export | Retained | Known successes | Totals |")
    print("| --- | --- | ---: | ---: | ---: | --- |")
    for label, result in replay().items():
        decisions = " → ".join(step.verdict for step in result.steps)
        last = result.steps[-1]
        print(
            f"| {label} | {decisions} | {last.visible_count} | {last.retained_count} "
            f"| {last.committed_count} | {last.control_totals or 'Absent'} |"
        )
    print()
    print("The third case deliberately hides a second success and falsely claims completeness.")
    print("The fourth case blocks that false PASS using an independent control total.")


if __name__ == "__main__":
    main()
