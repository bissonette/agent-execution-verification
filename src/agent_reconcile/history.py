"""Verify repeated observations of one fixed refund window, without re-execution."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from ._review import Record, _adapter_policy
from ._totals import TotalsResult, compare_totals
from .api import _verify_evidence
from .inputs import _coverage, _timestamp, parse_evidence
from .models import (
    Attempt,
    Coverage,
    Evidence,
    Grant,
    InputError,
    LedgerEffect,
    Policy,
    Revoke,
    Scope,
)
from .refunds import _Links, _read_ledger
from .report import Finding, Report, Status

_EFFECT_FIELDS = {"effects_until", "effects_final"}


def _invalid() -> InputError:
    return InputError("INVALID_REFUND_HISTORY", "Invalid refund history or coverage source")


@dataclass(frozen=True, slots=True)
class RefundStep:
    """Summary at one read. No provider IDs, amounts or contact details."""

    observed_at: datetime
    verdict: Status
    reason_codes: tuple[str, ...]
    gaps: tuple[str, ...]
    visible_count: int
    retained_count: int
    committed_count: int
    pending_count: int
    control_totals: TotalsResult | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "observed_at": self.observed_at.isoformat().replace("+00:00", "Z"),
            "verdict": self.verdict,
            "reason_codes": list(self.reason_codes),
            "gaps": list(self.gaps),
            "visible_count": self.visible_count,
            "retained_count": self.retained_count,
            "committed_count": self.committed_count,
            "pending_count": self.pending_count,
            "control_totals": self.control_totals,
        }


@dataclass(frozen=True, slots=True)
class RefundHistoryReport:
    """The final cumulative report and one decision per observation."""

    report: Report
    steps: tuple[RefundStep, ...]

    @property
    def verdict(self) -> Status:
        return self.report.verdict

    @property
    def passed(self) -> bool:
        return self.report.passed

    @property
    def exit_code(self) -> int:
        return self.report.exit_code

    @property
    def reason_codes(self) -> tuple[str, ...]:
        return self.report.reason_codes

    def assert_passed(self) -> None:
        self.report.assert_passed()

    def to_dict(self, *, redact: bool = True) -> dict[str, Any]:
        return {
            **self.report.to_dict(redact=redact),
            "history": [step.to_dict() for step in self.steps],
        }


def _read_coverage(base: Coverage, raw: object, observed_at: datetime) -> Coverage:
    if not isinstance(raw, Mapping) or set(raw) - _EFFECT_FIELDS:
        raise _invalid()
    attestation = _coverage(raw)
    if attestation.effects_until is not None and attestation.effects_until > observed_at:
        raise _invalid()
    return replace(
        base, effects_until=attestation.effects_until, effects_final=attestation.effects_final
    )


def _validate_transition(prior: LedgerEffect, row: LedgerEffect) -> None:
    if (
        prior.at != row.at or prior.resolution_us != row.resolution_us
        or prior.params != row.params
    ):
        raise InputError("CONFLICTING_EFFECT", "Refund identity changed across ledger reads")
    # A provider reversal requires a separate accounting model. Do not silently
    # retract a previously observed success or accept stale pending data.
    if prior.state != "pending" and prior.state != row.state:
        raise InputError(
            "UNSUPPORTED_REFUND_TRANSITION", "A terminal refund changed status across reads"
        )


@dataclass(slots=True)
class _History:
    base: Evidence
    mode: str
    owners: dict[str, str]
    links: _Links = field(default_factory=dict)
    effects: dict[str, LedgerEffect] = field(default_factory=dict)
    steps: list[RefundStep] = field(default_factory=list)
    final_ids: frozenset[str] | None = None
    missing_required: set[str] = field(default_factory=set)

    def merge_links(self, incoming: _Links) -> None:
        for key, (operation, attempt) in incoming.items():
            previous, origin = self.links.get(key, (operation, None))
            if previous != operation or (
                attempt is not None and (
                    origin not in (None, attempt)
                    or self.owners.setdefault(attempt, operation) != operation
                )
            ):
                raise InputError("CONFLICTING_LINK", "Inconsistent refund journal history")
            self.links[key] = (operation, attempt or origin)

    def historical_findings(self, report: Report, control: TotalsResult | None) -> Report:
        """Check claims made on fully covered, settled reads of this fixed window."""
        contradicted = self.final_ids is not None and bool(self.effects.keys() - self.final_ids)
        cov = report.coverage
        if (
            self.final_ids is None and cov.effects_final
            and cov.effects_until is not None and cov.effects_until >= report.scope.end
        ):
            self.final_ids = frozenset(self.effects)

        operations = []
        for op in report.operations:
            findings = set(op.findings)
            rules = dict(op.rules)
            outcome = op.outcome
            if control == "MISMATCH":
                if rules["audit"] != "FAIL":
                    rules["audit"] = "UNKNOWN"
                findings.add(Finding("audit", "CONTROL_TOTALS_MISMATCH", "UNKNOWN"))
            if contradicted:
                # The claim covered the whole account, including other operations.
                rules["audit"] = "FAIL"
                findings.add(Finding("audit", "FINAL_EXPORT_CONTRADICTED", "FAIL"))
            if rules["completion"] == "FAIL":
                self.missing_required.add(op.operation_id)
            elif (
                op.operation_id in self.missing_required and outcome == "UNKNOWN"
                and control != "MISMATCH"
            ):
                # Losing a page later cannot undo a proven absence at finality.
                rules["completion"] = "FAIL"
                outcome = "NOT_EXECUTED"
                findings = {f for f in findings if f.rule != "completion"}
                findings.add(Finding("completion", "EFFECT_REQUIRED", "FAIL"))
            operations.append(replace(
                op, rules=tuple(sorted(rules.items())), outcome=outcome,
                findings=tuple(sorted(findings)),
            ))
        return replace(report, operations=tuple(operations))

    def observe(self, read: object, statement: Record | None = None) -> Report:
        required = {"observed_at", "coverage", "ledger"}
        if not isinstance(read, Mapping) or not required <= set(read) <= required | {"links"}:
            raise _invalid()
        at = _timestamp(read["observed_at"], "observed_at")
        if at < self.base.scope.end or (self.steps and at <= self.steps[-1].observed_at):
            raise InputError("INVALID_READ_TIME", "Reads must follow the window in strict UTC order")
        coverage = _read_coverage(self.base.coverage, read["coverage"], at)
        context: dict[str, object] = {"mode": self.mode}
        if "links" in read:
            context["links"] = read["links"]
        batch, links = _read_ledger(read["ledger"], self.base.scope, coverage, context)
        self.merge_links(links)
        for row in batch.effects:
            if not isinstance(row, LedgerEffect) or row.effect_id is None:
                raise _invalid()
            prior = self.effects.get(row.effect_id)
            if prior is not None:
                _validate_transition(prior, row)
            self.effects[row.effect_id] = row

        # A new journal can explain an earlier receipt even if it is now absent.
        # Coverage, by contrast, must be established by the current read alone.
        for key, (operation, attempt) in self.links.items():
            if key in self.effects:
                self.effects[key] = replace(
                    self.effects[key], operation_id=operation, attempt_id=attempt
                )
        gaps = set(batch.gaps)
        retained = len(self.effects) - len(batch.effects)
        if retained:
            gaps.add("PREVIOUS_REFUNDS_ABSENT")
        if self.links.keys() - links.keys():
            gaps.add("PREVIOUS_LINKS_ABSENT")
        control = None
        if statement is not None:
            control = compare_totals(
                statement, self.effects.values(), scope=self.base.scope, mode=self.mode, as_of=at
            )
            if control == "MISMATCH":
                gaps.add("CONTROL_TOTALS_MISMATCH")
        guarantees = batch.coverage
        if gaps:
            guarantees = replace(guarantees, effects_until=None, effects_final=False)
        evidence = replace(self.base, coverage=guarantees, effects=tuple(self.effects.values()))
        report = self.historical_findings(_verify_evidence(evidence), control)
        self.steps.append(RefundStep(
            at, report.verdict, report.reason_codes, tuple(sorted(gaps)),
            len(batch.effects), retained,
            sum(row.state == "committed" for row in self.effects.values()),
            sum(row.state == "pending" for row in self.effects.values()),
            control,
        ))
        return report


def verify_refund_history(
    history: Record,
    *,
    approvals: Iterable[Record | Grant | Revoke],
    attempts: Iterable[Record | Attempt],
    scope: Scope | Record,
    policy: Policy | Record,
    coverage: Coverage | Record,
    control_totals: Record | None = None,
) -> RefundHistoryReport:
    """Replay ordered, independently collected ledger reads for a single scope.

    Supply the fixed gateway and approval guarantees in coverage. Each read owns
    its own provider coverage and journal. Optional independent control totals
    apply to the last observation only. No data is fetched or saved implicitly.
    """
    if not isinstance(history, Mapping) or set(history) != {"mode", "reads"}:
        raise _invalid()
    mode, reads = history["mode"], history["reads"]
    if not isinstance(mode, str) or mode not in ("test", "live"):
        raise _invalid()
    if not isinstance(reads, list) or not reads:
        raise _invalid()
    if isinstance(coverage, Mapping) and _EFFECT_FIELDS.intersection(coverage):
        raise _invalid()
    selected = _adapter_policy(policy)
    if selected.profile not in ("refund.v1", "refund.chain.v1"):
        raise InputError("UNSUPPORTED_POLICY", "A refund profile is required")
    base = parse_evidence(
        approvals=approvals, attempts=attempts, effects=(),
        scope=scope, policy=selected, coverage=coverage,
    )
    if base.coverage.effects_final or base.coverage.effects_until is not None:
        raise _invalid()
    owners = {item.attempt_id: item.operation_id for item in base.attempts}
    state = _History(base, mode, owners)
    for read in reads[:-1]:
        state.observe(read)
    report = state.observe(reads[-1], control_totals)
    return RefundHistoryReport(report, tuple(state.steps))
