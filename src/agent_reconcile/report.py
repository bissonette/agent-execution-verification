"""Deterministic reports. CLI consumers get report-local identifiers by default."""

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Literal

from .models import Coverage, Policy, Scope

VERSION = "0.5.0"
Status = Literal["PASS", "UNKNOWN", "FAIL", "NA"]
RANK: dict[Status, int] = {"NA": 0, "PASS": 1, "UNKNOWN": 2, "FAIL": 3}


def aggregate(statuses: list[Status]) -> Status:
    if not statuses:
        return "UNKNOWN"
    result: Status = max(statuses, key=RANK.__getitem__)
    return "UNKNOWN" if result == "NA" else result


@dataclass(frozen=True, order=True, slots=True)
class Finding:
    rule: str
    code: str
    status: Status
    evidence: tuple[str, ...] = ()
    fields: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OperationResult:
    operation_id: str
    outcome: str
    effect_ids: tuple[str, ...]
    rules: tuple[tuple[str, Status], ...]
    findings: tuple[Finding, ...]

    @property
    def verdict(self) -> Status:
        return aggregate([value for _, value in self.rules])

    @property
    def min_committed(self) -> int:
        return len(self.effect_ids)


def _timestamp(value: datetime | None) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value is not None else None


@dataclass(frozen=True, slots=True)
class Report:
    scope: Scope
    coverage: Coverage
    policy: Policy
    operations: tuple[OperationResult, ...]
    unlinked: tuple[str, ...]

    @property
    def verdict(self) -> Status:
        return aggregate([op.verdict for op in self.operations])

    @property
    def passed(self) -> bool:
        return self.verdict == "PASS"

    @property
    def exit_code(self) -> int:
        return {"PASS": 0, "FAIL": 1, "UNKNOWN": 2}[self.verdict]

    @property
    def reason_codes(self) -> tuple[str, ...]:
        return tuple(sorted({f.code for op in self.operations for f in op.findings}))

    def assert_passed(self) -> None:
        """Fail even under python -O. Do not copy raw input IDs into CI logs."""
        if not self.passed:
            details = []
            for number, op in enumerate(self.operations, 1):
                if op.verdict != "PASS":
                    reasons = ", ".join(f"{f.rule}/{f.code}" for f in op.findings)
                    details.append(f"op-{number} {op.verdict} [{reasons}]")
            label = "Refund" if self.policy.profile.startswith("refund.") else "Action"
            raise AssertionError(f"{label} verification {self.verdict}: " + " | ".join(details))

    def to_dict(self, *, redact: bool = False) -> dict[str, Any]:
        """Retain references for local investigation or use per-report aliases."""
        aliases: dict[str, dict[str, str]] = {}

        def alias(kind: str, raw: str) -> str:
            if not redact:
                return raw
            mapping = aliases.setdefault(kind, {})
            return mapping.setdefault(raw, f"{kind}-{len(mapping) + 1}")

        def ref(value: str) -> str:
            source, _, identifier = value.partition(":")
            return f"{source}:{alias(source, identifier)}"

        effect_type = "refund" if self.policy.profile.startswith("refund.") else "effect"
        operations = {}
        for op in self.operations:
            operations[alias("op", op.operation_id)] = {
                "verdict": op.verdict,
                "outcome": op.outcome,
                "min_committed": op.min_committed,
                "effect_ids": [alias(effect_type, key) for key in op.effect_ids],
                "rules": dict(op.rules),
                "findings": [
                    {
                        "rule": f.rule,
                        "status": f.status,
                        "code": f.code,
                        "evidence": [ref(key) for key in f.evidence],
                        "fields": list(f.fields),
                    }
                    for f in op.findings
                ],
            }
        return {
            "schema_version": 1,
            "verifier_version": VERSION,
            "verdict": self.verdict,
            "exit_code": self.exit_code,
            "reason_codes": list(self.reason_codes),
            "redacted": redact,
            "policy": asdict(self.policy),
            "scope": {
                "tenant_id": alias("tenant", self.scope.tenant_id),
                "provider": alias("provider", self.scope.provider),
                "account_id": alias("account", self.scope.account_id),
                "start": _timestamp(self.scope.start),
                "end": _timestamp(self.scope.end),
                "expected_operations": [
                    alias("op", key) for key in sorted(self.scope.expected_operations)
                ],
            },
            "coverage": {
                "approvals_until": _timestamp(self.coverage.approvals_until),
                "attempts_until": _timestamp(self.coverage.attempts_until),
                "effects_until": _timestamp(self.coverage.effects_until),
                "effects_final": self.coverage.effects_final,
                "clocks_comparable": self.coverage.clocks_comparable,
            },
            "operations": operations,
            "unlinked": [alias(effect_type, key) for key in self.unlinked],
        }
