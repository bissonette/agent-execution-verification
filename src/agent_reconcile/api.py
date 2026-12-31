"""Public entry point. All execution is offline and read-only."""

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TypeAlias

from .checks import check_operation
from .inputs import parse_evidence
from .models import Attempt, Coverage, Effect, Evidence, Grant, Policy, Revoke, Scope
from .reconcile import reconcile
from .report import Report

Record: TypeAlias = Mapping[str, object]


def verify_execution(
    *,
    approvals: Iterable[Record | Grant | Revoke],
    attempts: Iterable[Record | Attempt],
    effects: Iterable[Record | Effect],
    policy: Policy | Record | str | Path,
    scope: Scope | Record,
    coverage: Coverage | Record,
) -> Report:
    """Verify one isolated snapshot. Raises InputError for an invalid contract."""
    evidence = parse_evidence(
        approvals=approvals, attempts=attempts, effects=effects,
        policy=policy, scope=scope, coverage=coverage,
    )
    return _verify_evidence(evidence)


def _verify_evidence(evidence: Evidence) -> Report:
    """Run the same policy checks on a validated snapshot or a history prefix."""
    index = reconcile(evidence)
    expected = set(evidence.scope.expected_operations)
    operations = tuple(
        check_operation(index.operations[key], index, evidence, expected=key in expected)
        for key in sorted(index.operations)
    )
    return Report(
        evidence.scope, evidence.coverage, evidence.policy, operations,
        tuple(e.effect_id for e in index.unlinked if e.effect_id is not None),
    )
