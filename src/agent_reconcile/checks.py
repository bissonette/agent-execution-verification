"""Policy checks over one reconstructed operation in an isolated snapshot."""

from dataclasses import fields
from datetime import datetime

from .models import Attempt, Effect, Evidence, Grant, Params, Revoke
from .reconcile import Index, Operation
from .report import RANK, Finding, OperationResult, Status

DISPATCH_RULES = ("authorization", "parameter_integrity", "revocation", "expiration")


def _differences(left: Params, right: Params) -> tuple[str, ...]:
    return tuple(
        f.name for f in fields(Params) if getattr(left, f.name) != getattr(right, f.name)
    )


def _ref(event: Attempt | Grant | Revoke | Effect) -> str:
    if isinstance(event, Attempt):
        return "attempts:" + event.event_id
    if isinstance(event, Effect):
        return "effects:" + event.event_id
    return "approvals:" + event.event_id


class _Checks:
    """Combine independent observations without allowing a gap to erase a failure."""

    def __init__(self) -> None:
        self.rules: dict[str, Status] = dict.fromkeys(DISPATCH_RULES, "NA")
        self.rules.update(
            audit="PASS", idempotency="PASS", execution_consistency="NA", completion="NA"
        )
        self.findings: set[Finding] = set()

    def record(
        self,
        rule: str,
        status: Status,
        code: str = "",
        *events: Attempt | Grant | Revoke | Effect,
        changed: tuple[str, ...] = (),
    ) -> None:
        if RANK[status] > RANK[self.rules[rule]]:
            self.rules[rule] = status
        if code:
            self.findings.add(Finding(rule, code, status, tuple(map(_ref, events)), changed))

    def dispatch(self, attempt: Attempt, index: Index, clocks: bool) -> None:
        for rule in DISPATCH_RULES:
            self.record(rule, "PASS")
        key = attempt.approval_id
        grant = index.grants.get(key) if key is not None else None
        # A recorded revocation is evidence even when the grant export is missing.
        revoke = index.revoked.get(key) if key is not None else None
        if clocks and revoke is not None and revoke.at <= attempt.at:
            self.record("revocation", "FAIL", "GRANT_REVOKED", revoke, attempt)
        if grant is None:
            # Unknown references may resolve when the decision log catches up.
            if key is None:
                self.record("authorization", "FAIL", "NO_GRANT", attempt)
            else:
                self.record("authorization", "UNKNOWN", "UNRESOLVED_GRANT", attempt)
            for rule in DISPATCH_RULES[1:]:
                self.record(rule, "UNKNOWN", "UNRESOLVED_GRANT", attempt)
            return
        if grant.operation_id != attempt.operation_id:
            self.record("authorization", "FAIL", "GRANT_SCOPE_MISMATCH", grant, attempt)
        if grant.actor_id != attempt.actor_id:
            self.record("authorization", "FAIL", "ACTOR_MISMATCH", grant, attempt)
        diff = _differences(grant.params, attempt.params)
        if diff:
            self.record("parameter_integrity", "FAIL", "PARAMETER_MISMATCH",
                        grant, attempt, changed=diff)
        if not clocks:
            for rule in ("authorization", "expiration", "revocation"):
                self.record(rule, "UNKNOWN", "CLOCK_UNCERTAIN", grant, attempt)
            return
        if attempt.at < grant.at:
            self.record("authorization", "FAIL", "GRANT_NOT_YET_VALID", grant, attempt)
        if attempt.at >= grant.expires_at:
            self.record("expiration", "FAIL", "GRANT_EXPIRED", grant, attempt)

    def committed(self, effect: Effect, origin: Attempt | None, index: Index) -> None:
        if origin is None:
            self.record("execution_consistency", "UNKNOWN", "MISSING_ATTEMPT", effect)
            return
        self.record("execution_consistency", "PASS")
        grant = index.grants.get(origin.approval_id or "")
        if grant is None:
            self.record("execution_consistency", "UNKNOWN", "UNRESOLVED_GRANT", effect)
        for source in (origin, grant):
            if source is not None:
                changed = _differences(source.params, effect.params)
                if changed:
                    self.record("execution_consistency", "FAIL", "EFFECT_MISMATCH",
                                source, effect, changed=changed)


def check_operation(
    op: Operation, index: Index, evidence: Evidence, *, expected: bool
) -> OperationResult:
    checks = _Checks()
    record = checks.record
    coverage = evidence.coverage

    def complete(until: datetime | None) -> bool:
        return until is not None and until >= evidence.scope.end

    grants_complete = complete(coverage.approvals_until)
    attempts_complete = complete(coverage.attempts_until)
    effects_complete = complete(coverage.effects_until)
    observed = bool(op.decisions or op.attempts or op.effects)
    committed = tuple(e for e in op.effects if e.state == "committed")
    pending = any(e.state == "pending" for e in op.effects)
    settled = coverage.effects_final and not pending
    closed = effects_complete and settled and not index.unlinked and observed
    if not expected:
        record("audit", "FAIL", "UNEXPECTED_OPERATION")
    if not observed:
        record("audit", "UNKNOWN", "NO_OBSERVATIONS")
    if not grants_complete:
        record("audit", "UNKNOWN", "APPROVALS_INCOMPLETE")
    if not attempts_complete:
        record("audit", "UNKNOWN", "ATTEMPTS_INCOMPLETE")
        for rule in DISPATCH_RULES:
            record(rule, "UNKNOWN", "ATTEMPTS_INCOMPLETE")
    if not effects_complete:
        record("audit", "UNKNOWN", "EFFECTS_INCOMPLETE")
    if not settled:
        record("audit", "UNKNOWN", "EFFECTS_UNSETTLED")
    if index.unlinked:
        # Keep the actual IDs once at report level, not once per candidate.
        # A partial gateway export might still resolve an observed attempt ID.
        missing_link = effects_complete and (
            attempts_complete or index.missing_origin
        )
        record("audit", "FAIL" if missing_link else "UNKNOWN", "UNLINKED_EFFECT")

    for decision in op.decisions:
        if isinstance(decision, Revoke) and decision.approval_id not in index.grants:
            record("audit", "FAIL" if grants_complete else "UNKNOWN", "UNRESOLVED_GRANT", decision)

    for attempt in op.attempts.values():
        checks.dispatch(attempt, index, coverage.clocks_comparable)
        if grants_complete and attempt.approval_id not in index.grants:
            record("authorization", "FAIL", "NO_GRANT", attempt)
            record("audit", "FAIL", "NO_GRANT", attempt)
        if not grants_complete:
            record("revocation", "UNKNOWN", "APPROVALS_INCOMPLETE", attempt)

    # A missing dispatch cannot identify a grant. A complete approval log can
    # still exclude *every* grant, without choosing one by value or timestamp.
    grants = [d for d in op.decisions if isinstance(d, Grant)]
    earliest = min(grants, key=lambda g: g.at, default=None)
    approved_params = {g.params for g in grants}
    for effect in op.effects:
        origin = op.attempts.get(effect.attempt_id or "")
        first = index.first_events[effect.effect_id]
        if origin is None:
            # A late provider notification may supply a missing origin ID.
            # An explicit ID, however, must exist in a complete gateway log.
            if effect.attempt_id is None:
                missing = effects_complete or (attempts_complete and not op.attempts)
            else:
                missing = attempts_complete
            record("audit", "FAIL" if missing else "UNKNOWN", "MISSING_ATTEMPT", effect)
            for rule in DISPATCH_RULES:
                record(rule, "UNKNOWN", "MISSING_ATTEMPT", effect)
            if grants_complete:
                if earliest is None:
                    record("authorization", "FAIL", "NO_GRANT", effect)
                elif coverage.clocks_comparable and first.at < earliest.at:
                    record("authorization", "FAIL", "GRANT_NOT_YET_VALID", earliest, first)
                if grants and effect.state == "committed" and effect.params not in approved_params:
                    record("execution_consistency", "FAIL", "NO_MATCHING_GRANT", effect)
        elif coverage.clocks_comparable:
            if first.at < origin.at:
                record("audit", "FAIL", "EFFECT_BEFORE_DISPATCH", origin, first)
        if effect.state == "committed":
            checks.committed(effect, origin, index)

    if len(committed) > evidence.policy.max_effects:
        record("idempotency", "FAIL", "DUPLICATE_EFFECT", *committed)
    if not closed:
        gap = (
            "UNLINKED_EFFECT" if index.unlinked else
            "NO_OBSERVATIONS" if not observed else
            "EFFECTS_INCOMPLETE" if not effects_complete else
            "EFFECTS_UNSETTLED"
        )
        record("idempotency", "UNKNOWN", gap)
        record("execution_consistency", "UNKNOWN", gap)

    if committed:
        outcome = "EXECUTED"
        if evidence.policy.require_effect:
            record("completion", "PASS")
    elif closed:
        outcome = "NOT_EXECUTED"
        if evidence.policy.require_effect:
            record("completion", "FAIL", "EFFECT_REQUIRED")
    else:
        outcome = "UNKNOWN"
        if evidence.policy.require_effect:
            record("completion", "UNKNOWN", "EFFECT_NOT_CONFIRMED")
    return OperationResult(
        op.operation_id,
        outcome,
        tuple(e.effect_id for e in committed),
        tuple(sorted(checks.rules.items())),
        tuple(sorted(checks.findings)),
    )
