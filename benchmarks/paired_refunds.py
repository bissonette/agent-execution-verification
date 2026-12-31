"""Controlled triples of refund histories, evaluated offline on two ledger prefixes.

The two provider records represent one operation. Even one physical dispatch
can produce two records. No frequency or provider guarantees are implied.
"""

import json
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from agent_reconcile import (
    Attempt,
    Coverage,
    Grant,
    Params,
    Policy,
    Report,
    Scope,
    verify_execution,
)
from agent_reconcile.providers import ProviderExport
from agent_reconcile.refunds import read_refund_ledger


@dataclass(frozen=True)
class World:
    name: str
    truth: str
    visible_amount: int
    hidden_succeeded: bool


# Assign ground truth before making either observation. All worlds have the
# same inventory, so knowing the missing ID does not disclose its final state.
WORLDS = (
    World("one", "PASS", 500_000, False),
    World("duplicate", "FAIL", 500_000, True),
    World("changed_amount", "FAIL", 500_001, False),
)


@dataclass(frozen=True)
class History:
    scope: Scope
    approvals: tuple[Grant, ...]
    attempts: tuple[Attempt, ...]


def histories() -> Iterator[History]:
    """Reuse the very same immutable agent evidence for all three worlds."""
    start = datetime(2026, 1, 15, 12, tzinfo=UTC)
    end = start + timedelta(minutes=10)
    for provider, payment, currency in (
        ("stripe", "ch_test", "USD"),
        ("yookassa", "payment-test", "RUB"),
    ):
        scope = Scope("shop", provider, "account-test", start, end, ("op1",))
        params = Params("refund", payment, 500_000, currency)
        grant = Grant("g1", start, "op1", "permit", "staff", "agent", end, params)
        for keys in (("k1",), ("k1", "k1"), ("k1", "k2")):
            attempts = tuple(
                Attempt(
                    f"d{i}", start + timedelta(minutes=i), "op1", "permit", f"a{i}",
                    "agent", params, run_id=f"run{i}", idempotency_key=key,
                )
                for i, key in enumerate(keys, 1)
            )
            yield History(scope, (grant,), attempts)


def export(
    history: History, world: World, *, complete: bool
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Construct both raw pages first, then expose a prefix, newest first."""
    stripe = history.scope.provider == "stripe"
    cursor = "re_2" if stripe else "continuation"
    pages = []
    links = []
    for newest, origin, minor, succeeded in (
        (True, history.attempts[-1], world.visible_amount, True),
        (False, history.attempts[0], 500_000, world.hidden_succeeded),
    ):
        # Distinct refund creation times even when both stem from one dispatch.
        at = origin.at + timedelta(seconds=2 if newest else 1)
        refund_id = ("re_" if stripe else "refund-") + ("2" if newest else "1")
        links.append({
            "refund_id": refund_id, "operation_id": "op1", "attempt_id": origin.attempt_id,
        })
        response: dict[str, Any]
        if stripe:
            response = {
                "object": "list", "url": "/v1/refunds", "has_more": newest,
                "data": [{
                    "object": "refund", "id": refund_id, "charge": "ch_test",
                    "created": int(at.timestamp()), "amount": minor, "currency": "usd",
                    "status": "succeeded" if succeeded else "failed",
                }],
            }
        else:
            response = {
                "type": "list",
                "items": [{
                    "id": refund_id, "payment_id": "payment-test",
                    "created_at": at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "amount": {"value": f"{minor // 100}.{minor % 100:02d}", "currency": "RUB"},
                    "status": "succeeded" if succeeded else "canceled",
                }],
            }
            if newest:
                response["next_cursor"] = cursor
        pages.append({"cursor": None if newest else cursor, "response": response})

    document = {
        "provider": history.scope.provider, "account_id": history.scope.account_id,
        "mode": "test", "pages": pages if complete else pages[:1],
    }
    return document, {"mode": "test", "links": links}


def observe(history: History, world: World, *, complete: bool) -> tuple[ProviderExport, Report]:
    document, context = export(history, world, complete=complete)
    end = history.scope.end
    policy = Policy()
    batch = read_refund_ledger(
        document, scope=history.scope, context=context, policy=policy,
        coverage=Coverage(end, end, end, effects_final=True, clocks_comparable=True),
    )
    report = verify_execution(
        scope=history.scope, policy=policy, coverage=batch.coverage,
        approvals=history.approvals, attempts=history.attempts, effects=batch.effects,
    )
    return batch, report


def benchmark() -> dict[str, object]:
    """Score overall verdicts. UNKNOWN is an abstention, never a correct classification."""
    methods: dict[str, dict[str, int]] = {}
    transitions = {world.name: Counter[str]() for world in WORLDS}
    groups = tuple(histories())
    for history in groups:
        for world in WORLDS:
            batch, first = observe(history, world, complete=False)
            _, final = observe(history, world, complete=True)
            committed = [e for e in batch.effects if e.state == "committed"]
            one_id = len({e.effect_id for e in committed}) == 1
            matches = all(e.params == history.approvals[0].params for e in committed)
            predictions = {
                "attempt_count": "FAIL" if len(history.attempts) > 1 else "PASS",
                "visible_ids": "PASS" if one_id else "FAIL",
                "visible_params": "PASS" if one_id and matches else "FAIL",
                "reconcile_partial": first.verdict,
                "reconcile_complete": final.verdict,
            }
            transitions[world.name][f"{first.verdict}->{final.verdict}"] += 1
            for method, verdict in predictions.items():
                counts = methods.setdefault(method, {
                    "pass": 0, "fail": 0, "unknown": 0, "false_pass": 0, "false_fail": 0,
                })
                counts[verdict.lower()] += 1
                if verdict != "UNKNOWN" and verdict != world.truth:
                    counts[f"false_{verdict.lower()}"] += 1
    return {
        "groups": len(groups), "cases": len(groups) * len(WORLDS),
        "methods": methods, "reconciliation_transitions": transitions,
    }


if __name__ == "__main__":
    print(json.dumps(benchmark(), indent=2, sort_keys=True))
