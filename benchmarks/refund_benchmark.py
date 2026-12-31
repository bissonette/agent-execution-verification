"""Compare three duplicate-refund checks on synthetic, single-operation histories.

Each trial has 1–4 dispatches (uniform). On retry, the run changes with probability
1/2 and the key rotates with probability 1/4. Half of providers reuse a successful
response for the same key. Other requests fail with probability 1/5. Each success
has a 1/10 chance of creating two postings, even on a single dispatch.

Half of exports are complete. Otherwise we choose uniformly among a delayed
prefix, independently sampling each row at 50%, or withholding finality alone.
For each visible row there are independent 1/4 chances of exact redelivery and
a new notification for the same refund. These are stress-test assumptions,
not estimates of production incident rates.
"""

import argparse
import json
from dataclasses import asdict, dataclass, field
from random import Random
from typing import Any

METHODS = ("attempt_count", "visible_commits", "idempotency")
PARTIAL = ("delayed", "sampled", "unconfirmed")
END = "2026-04-03T08:01:00Z"


@dataclass(frozen=True)
class Dispatch:
    second: int
    run: int
    key: int


@dataclass(frozen=True)
class Posting:
    """One real provider object, before notifications, loss or redelivery."""

    reference: str
    origin: int
    second: int
    committed: bool


@dataclass(frozen=True)
class History:
    dispatches: tuple[Dispatch, ...]
    ledger: tuple[Posting, ...]

    @property
    def duplicates(self) -> bool:
        return sum(row.committed for row in self.ledger) > 1


def simulate(rng: Random) -> History:
    """Produce authoritative objects independently of all three detectors."""
    dispatches = []
    ledger = []
    keyed = rng.random() < 0.5
    used: set[int] = set()
    # Opaque identifiers are assigned before sampling and do not reveal omitted rows.
    references = rng.sample(range(1000, 10000), 8)
    run = key = 0
    for i in range(rng.randint(1, 4)):
        if i:
            run += int(rng.random() < 0.5)
            key += int(rng.random() < 0.25)
        second = 5 + 10 * i
        dispatches.append(Dispatch(second, run, key))
        if keyed and key in used:
            continue
        success = rng.random() >= 0.2
        if success:
            used.add(key)
        copies = 2 if success and rng.random() < 0.1 else 1
        for offset in range(copies):
            ledger.append(Posting(f"refund-{references.pop()}", i, second + 1 + offset, success))
    return History(tuple(dispatches), tuple(ledger))


def _at(second: int) -> str:
    return f"2026-04-03T08:00:{second:02d}Z"


def observe(history: History, mode: str, rng: Random) -> dict[str, Any]:
    """Export a detached snapshot. Only the evaluator retains the full ledger."""
    if mode not in ("complete", *PARTIAL):
        raise ValueError(f"Unknown observation mode: {mode}")
    cutoff = rng.randint(1, 40) if mode == "delayed" else 60
    until = _at(cutoff) if mode == "delayed" else END
    params = {"action": "refund", "payment_id": "order", "amount_minor": 12500, "currency": "USD"}
    shared = {"operation_id": "request", "approval_id": "grant", "actor_id": "operator"}
    grant = {
        **shared,
        "event_id": "approval",
        "kind": "grant",
        "at": _at(1),
        "expires_at": END,
        "approver_id": "reviewer",
        "params": params.copy(),
    }
    attempts = [
        {
            **shared,
            "event_id": f"send-{i}",
            "attempt_id": f"attempt-{i}",
            "at": _at(row.second),
            "run_id": f"run-{row.run}",
            "idempotency_key": f"key-{row.key}",
            "params": params.copy(),
        }
        for i, row in enumerate(history.dispatches)
    ]
    effects = []
    for entry in history.ledger:
        if entry.second >= cutoff or (mode == "sampled" and rng.random() < 0.5):
            continue
        notice = {
            "operation_id": "request",
            "attempt_id": f"attempt-{entry.origin}",
            "effect_id": entry.reference,
            "event_id": f"notice-{entry.reference}",
            "at": _at(entry.second),
            "state": "committed" if entry.committed else "failed",
            "params": params.copy(),
        }
        effects.append(notice)
        if rng.random() < 0.25:
            effects.append(notice.copy())
        if rng.random() < 0.25:
            effects.append({**notice, "event_id": f"repeat-{entry.reference}"})
    rng.shuffle(attempts)
    rng.shuffle(effects)
    return {
        "approvals": [grant],
        "attempts": attempts,
        "effects": effects,
        "scope": {
            "tenant_id": "synthetic",
            "provider": "simulator",
            "account_id": "local",
            "start": _at(0),
            "end": END,
            "expected_operations": ["request"],
        },
        "coverage": {
            "approvals_until": END,
            "attempts_until": END,
            "effects_until": None if mode == "sampled" else until,
            "effects_final": mode in ("complete", "sampled"),
            "clocks_comparable": True,
        },
        "policy": {
            "version": 1,
            "profile": "refund.v1",
            "authorization_at": "dispatch",
            "delegation": "forbid",
            "max_effects": 1,
            "require_effect": False,
        },
    }


def _visible(snapshot: dict[str, Any]) -> int:
    return len({e["effect_id"] for e in snapshot["effects"] if e["state"] == "committed"})


def classify(snapshot: dict[str, Any]) -> dict[str, str]:
    """All methods receive the same evidence. Ignore unrelated rules in the report."""
    from agent_reconcile import verify_execution

    dispatches = {a["attempt_id"] for a in snapshot["attempts"]}
    report = verify_execution(**snapshot).to_dict()
    return {
        "attempt_count": "FAIL" if len(dispatches) > 1 else "PASS",
        "visible_commits": "FAIL" if _visible(snapshot) > 1 else "PASS",
        "idempotency": report["operations"]["request"]["rules"]["idempotency"],
    }


@dataclass
class Counts:
    passed: int = 0
    failed: int = 0
    unknown: int = 0
    false_pass: int = 0
    false_fail: int = 0
    unjustified_pass: int = 0

    def add(self, verdict: str, duplicate: bool, inconclusive: bool) -> None:
        if verdict == "PASS":
            self.passed += 1
            self.false_pass += int(duplicate)
            self.unjustified_pass += int(inconclusive)
        elif verdict == "FAIL":
            self.failed += 1
            self.false_fail += int(not duplicate)
        elif verdict == "UNKNOWN":
            self.unknown += 1
        else:
            raise ValueError(f"Unexpected idempotency verdict: {verdict}")


@dataclass
class Group:
    cases: int = 0
    duplicates: int = 0
    safe: int = 0
    inconclusive: int = 0
    hidden_duplicates: int = 0
    methods: dict[str, Counts] = field(default_factory=lambda: {k: Counts() for k in METHODS})

    def add(self, predictions: dict[str, str], duplicate: bool, inconclusive: bool) -> None:
        self.cases += 1
        self.duplicates += int(duplicate)
        self.safe += int(not duplicate)
        self.inconclusive += int(inconclusive)
        self.hidden_duplicates += int(duplicate and inconclusive)
        for method in METHODS:
            self.methods[method].add(predictions[method], duplicate, inconclusive)


def run_benchmark(seed: int, cases: int) -> dict[str, Any]:
    if cases < 1:
        raise ValueError("cases must be positive")
    # Changing delivery noise must not change provider histories or group assignment.
    provider = Random(seed)
    selection = Random(f"observation-{seed}")
    delivery = Random(f"delivery-{seed}")
    followup = Random(f"followup-{seed}")
    resolved = {"PASS": 0, "FAIL": 0, "UNKNOWN": 0}
    groups = {name: Group() for name in ("all", "complete", "partial")}
    modes = dict.fromkeys(("complete", *PARTIAL), 0)
    for _ in range(cases):
        history = simulate(provider)
        duplicate = history.duplicates
        mode = "complete" if selection.random() < 0.5 else selection.choice(PARTIAL)
        modes[mode] += 1
        snapshot = observe(history, mode, delivery)
        # Two observed refunds prove a violation even when more records could be missing.
        inconclusive = mode != "complete" and _visible(snapshot) < 2
        predictions = classify(snapshot)
        if predictions["idempotency"] == "UNKNOWN":
            # A second read of the same ledger, not another payment request.
            final_view = observe(history, "complete", followup)
            resolved[classify(final_view)["idempotency"]] += 1
        group = "complete" if mode == "complete" else "partial"
        for name in ("all", group):
            groups[name].add(predictions, duplicate, inconclusive)
    return {
        "seed": seed,
        "cases": cases,
        "observations": modes,
        "after_complete_export": resolved,
        "groups": {name: asdict(group) for name, group in groups.items()},
    }


def _print_table(result: dict[str, Any]) -> None:
    print(f"Synthetic refunds   seed={result['seed']}   cases={result['cases']}")
    print("  ".join(f"{key}={value}" for key, value in result["observations"].items()))
    for name, group in result["groups"].items():
        print(
            f"\n{name}   safe={group['safe']}   duplicates={group['duplicates']}   "
            f"inconclusive={group['inconclusive']}   hidden_duplicates={group['hidden_duplicates']}"
        )
        print(
            "method             PASS   FAIL  UNKNOWN   false_PASS   false_FAIL   unjustified_PASS"
        )
        for method, row in group["methods"].items():
            print(
                f"{method:16} {row['passed']:6} {row['failed']:6} {row['unknown']:8} "
                f"{row['false_pass']:12} {row['false_fail']:12} {row['unjustified_pass']:18}"
            )
    print("\nRecheck initial UNKNOWNs on the complete ledger:", result["after_complete_export"])
    print("Unjustified PASS = PASS with partial evidence and fewer than two visible commits.")
    print("It can overlap with false PASS. UNKNOWN is an abstention.")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--cases", type=int, default=1000)
    parser.add_argument("--json", action="store_true", help="Emit machine-readable counts")
    args = parser.parse_args(argv)
    if args.cases < 1:
        parser.error("--cases must be positive")
    result = run_benchmark(args.seed, args.cases)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        _print_table(result)


if __name__ == "__main__":
    main()
