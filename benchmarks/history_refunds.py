"""Compare three offline refund checks with different amounts of evidence.

The latest and history checks use the last export or all exports respectively.
Only history_with_totals receives a separately delivered accounting statement,
simulated from the full provider ledger before any observations go missing.
"""

import json
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal

from agent_reconcile import Coverage, Policy, Report, verify_execution
from agent_reconcile.history import verify_refund_history
from agent_reconcile.refunds import read_refund_ledger

from .paired_refunds import WORLDS, History, export, histories

View = Literal["all", "pending", "first_page", "second_page", "false_complete"]


@dataclass(frozen=True)
class Scenario:
    name: str
    truth: str
    ledger: Literal["singleton", "one", "duplicate"]
    views: tuple[View, View]


@dataclass(frozen=True)
class Sample:
    history: dict[str, Any]
    control_totals: dict[str, Any]


# The oracle describes the final physical outcome, even when the evidence is
# insufficient. "one" includes a second, failed refund. "singleton" has no second row.
SCENARIOS = (
    Scenario("pending_to_success", "PASS", "singleton", ("pending", "all")),
    Scenario("redelivery", "PASS", "singleton", ("all", "all")),
    Scenario("incomplete", "PASS", "one", ("first_page", "first_page")),
    Scenario("split_duplicate", "FAIL", "duplicate", ("first_page", "second_page")),
    Scenario("disappearing_duplicate", "FAIL", "duplicate", ("all", "false_complete")),
    Scenario("never_visible_duplicate", "FAIL", "duplicate", ("false_complete", "false_complete")),
)


def _keep_one(ledger: dict[str, Any], links: list[Any]) -> None:
    """Make a self-consistent one-object list and inventory, including pagination."""
    del ledger["pages"][1:]
    del links[1:]
    response = ledger["pages"][0]["response"]
    if ledger["provider"] == "stripe":
        response["has_more"] = False
    else:
        response.pop("next_cursor", None)


def accounting_rows(source: dict[str, Any]) -> list[dict[str, Any]]:
    """Sum unique source rows before delivery, using no links or scenario labels."""
    counts = Counter[str]()
    amounts = Counter[str]()
    stripe = source["provider"] == "stripe"
    for page in source["pages"]:
        for refund in page["response"]["data" if stripe else "items"]:
            if refund["status"] != "succeeded":
                continue
            if stripe:
                currency = refund["currency"].upper()
                minor = refund["amount"]
            else:
                currency = refund["amount"]["currency"]
                whole, cents = refund["amount"]["value"].split(".")
                minor = int(whole) * 100 + int(cents)
            counts[currency] += 1
            amounts[currency] += minor
    return [
        {"currency": c, "count": counts[c], "amount_minor": amounts[c]}
        for c in sorted(counts)
    ]


def observations(gateway: History, scenario: Scenario) -> Sample:
    """Apply visibility changes to copies of a fixed, independently labelled ledger."""
    name = "one" if scenario.ledger == "singleton" else scenario.ledger
    world = next(w for w in WORLDS if w.name == name)
    source, context = export(gateway, world, complete=True)
    totals = accounting_rows(source)
    if scenario.ledger == "singleton":
        # The removed row is failed, excluded from successful totals above.
        _keep_one(source, context["links"])

    end = gateway.scope.end
    reads = []
    for i, view in enumerate(scenario.views, 1):
        ledger, links = deepcopy(source), deepcopy(context["links"])
        partial = view in ("first_page", "second_page")
        if partial:
            # Preserve both expected IDs and the original page cursor.
            ledger["pages"] = [ledger["pages"][0 if view == "first_page" else 1]]
        elif view == "pending":
            key = "data" if ledger["provider"] == "stripe" else "items"
            ledger["pages"][0]["response"][key][0]["status"] = "pending"
        elif view == "false_complete":
            # Negative control: hide a real commitment AND its link, then falsely
            # attest completeness. The trusted coverage field itself is wrong.
            _keep_one(ledger, links)
        reads.append({
            "observed_at": (end + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "coverage": {
                "effects_until": None if partial else end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "effects_final": not partial and view != "pending",
            },
            "links": links,
            "ledger": ledger,
        })
    scope = gateway.scope
    return Sample(
        history={"mode": context["mode"], "reads": reads},
        control_totals={
            "provider": scope.provider, "account_id": scope.account_id,
            "tenant_id": scope.tenant_id, "mode": context["mode"],
            "start": scope.start, "end": scope.end,
            "as_of": reads[-1]["observed_at"], "totals": totals,
        },
    )


def snapshot_report(gateway: History, read: dict[str, Any], *, mode: str) -> Report:
    """Run the standalone ledger adapter on just one observation."""
    end = gateway.scope.end
    policy = Policy()
    batch = read_refund_ledger(
        read["ledger"], scope=gateway.scope, policy=policy,
        context={"mode": mode, "links": read["links"]},
        coverage={
            "approvals_until": end, "attempts_until": end, "clocks_comparable": True,
            **read["coverage"],
        },
    )
    return verify_execution(
        scope=gateway.scope, policy=policy, approvals=gateway.approvals,
        attempts=gateway.attempts, coverage=batch.coverage, effects=batch.effects,
    )


def compare(gateway: History, sample: Sample) -> dict[str, Report]:
    """Keep policy, gateway evidence and observed refunds fixed across methods."""
    document = sample.history
    end = gateway.scope.end
    common: dict[str, Any] = {
        "scope": gateway.scope, "policy": Policy(),
        "approvals": gateway.approvals, "attempts": gateway.attempts,
        "coverage": Coverage(approvals_until=end, attempts_until=end, clocks_comparable=True),
    }
    return {
        "latest": snapshot_report(gateway, document["reads"][-1], mode=document["mode"]),
        "history": verify_refund_history(document, **common).report,
        "history_with_totals": verify_refund_history(
            document, **common, control_totals=sample.control_totals,
        ).report,
    }


def benchmark() -> dict[str, Any]:
    groups = tuple(histories())
    methods = {
        name: {"pass": 0, "fail": 0, "unknown": 0, "false_pass": 0, "false_fail": 0}
        for name in ("latest", "history", "history_with_totals")
    }
    scenarios = {}
    for case in SCENARIOS:
        outcomes = {name: Counter[str]() for name in methods}
        for gateway in groups:
            reports = compare(gateway, observations(gateway, case))
            for name, report in reports.items():
                verdict = report.verdict
                outcomes[name][verdict] += 1
                methods[name][verdict.lower()] += 1
                if verdict != "UNKNOWN" and verdict != case.truth:
                    methods[name][f"false_{verdict.lower()}"] += 1
        scenarios[case.name] = {
            "truth": case.truth,
            "false_complete_reads": [
                i for i, view in enumerate(case.views, 1) if view == "false_complete"
            ],
            **outcomes,
        }
    return {
        "cases": len(groups) * len(SCENARIOS), "groups": len(groups),
        "methods": methods, "scenarios": scenarios,
    }


if __name__ == "__main__":
    print(json.dumps(benchmark(), indent=2, sort_keys=True))
