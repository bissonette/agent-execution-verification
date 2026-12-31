"""Policy checks over one reconstructed operation in an isolated snapshot."""

from dataclasses import fields
from datetime import datetime, timedelta

from .delegation import Lineage, trace_chain
from .models import (
    ActionParams,
    Attempt,
    ChainGrant,
    Effect,
    Evidence,
    Grant,
    LedgerEffect,
    PartialParams,
    Revoke,
)
from .reconcile import Index, Operation
from .report import RANK, Finding, OperationResult, Status

DISPATCH_RULES = ("authorization", "parameter_integrity", "revocation", "expiration")


def _differences(left: ActionParams, right: ActionParams | PartialParams) -> tuple[str, ...]:
    # Parsing fixes one action schema for the snapshot. Only compare observed values.
    if isinstance(right, PartialParams):
        return tuple(
            name
            for name, value in right.fields
            if value is not None and getattr(left, name) != value
        )
    return tuple(
        f.name for f in fields(left) if getattr(left, f.name) != getattr(right, f.name)
    )


def _overlaps(effect: Effect, later: datetime) -> bool:
    """Can a coarse provider timestamp also represent the later instant?"""
    return isinstance(effect, LedgerEffect) and (
        later - effect.at < timedelta(microseconds=effect.resolution_us)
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
        self.paths: dict[str, Lineage] = {}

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

    def issuance(self, grant: ChainGrant, index: Index, complete: bool) -> None:
        """Inspect delegated authority even when no request consumed it."""
        if grant.parent_approval_id is None or grant.approval_id in self.paths:
            return
        path = trace_chain(grant, index)
        self.paths[grant.approval_id] = path
        self.record("delegation", "PASS")
        for issue in path.violations:
            changed = (
                _differences(issue.child.params, issue.source.params)
                if issue.code == "DELEGATION_PARAMS" and isinstance(issue.source, ChainGrant)
                else ()
            )
            self.record("delegation", "FAIL", issue.code, issue.source, issue.child, changed=changed)
        if path.missing is not None:
            child = path.parents[-1] if path.parents else grant
            for rule in ("audit", "delegation"):
                self.record(rule, "FAIL" if complete else "UNKNOWN", "UNRESOLVED_PARENT", child)

    def dispatch(self, attempt: Attempt, index: Index, clocks: bool, complete: bool) -> None:
        for rule in DISPATCH_RULES:
            self.record(rule, "PASS")
        key = attempt.approval_id or ""
        grant = index.grants.get(key)
        path = self.paths.get(key)

        def fail(
            rule: str, code: str, source: Grant | Revoke, changed: tuple[str, ...] = ()
        ) -> None:
            self.record(rule, "FAIL", code, source, attempt, changed=changed)
            if path or (rule == "authorization" and "delegation" in self.rules):
                self.record("delegation", "FAIL", code, source, attempt, changed=changed)

        # Check the leaf ID and every explicit parent pointer. A visible
        # revocation is conclusive even if the corresponding grant is absent.
        if clocks:
            ids = [key]
            if path:
                ids.extend(parent.approval_id for parent in path.parents)
                if path.missing:
                    ids.append(path.missing)
            for approval_id in ids:
                revoke = index.revoked.get(approval_id)
                if revoke is not None and revoke.at <= attempt.at:
                    fail("revocation", "GRANT_REVOKED", revoke)
        if grant is None:
            if not key:
                self.record("authorization", "FAIL", "NO_GRANT", attempt)
            else:
                self.record("authorization", "UNKNOWN", "UNRESOLVED_GRANT", attempt)
            for rule in DISPATCH_RULES[1:]:
                self.record(rule, "UNKNOWN", "UNRESOLVED_GRANT", attempt)
            if "delegation" in self.rules:
                self.record("delegation", "UNKNOWN", "UNRESOLVED_GRANT", attempt)
            return
        if grant.operation_id != attempt.operation_id:
            fail("authorization", "GRANT_SCOPE_MISMATCH", grant)
        if grant.actor_id != attempt.actor_id:
            fail("authorization", "ACTOR_MISMATCH", grant)
        if path and path.violations:
            self.record("authorization", "FAIL", "INVALID_DELEGATION", grant, attempt)
        if path and path.missing:
            for rule in DISPATCH_RULES:
                disproved = complete and rule == "authorization"
                self.record(rule, "FAIL" if disproved else "UNKNOWN",
                            "UNRESOLVED_PARENT", grant, attempt)
        if not clocks:
            for rule in ("authorization", "expiration", "revocation"):
                self.record(rule, "UNKNOWN", "CLOCK_UNCERTAIN", grant, attempt)
            if path:
                self.record("delegation", "UNKNOWN", "CLOCK_UNCERTAIN", grant, attempt)
        # Only the leaf names the caller. Every grant constrains the request.
        parents = path.parents if path else ()
        for source in (grant, *parents):
            diff = _differences(source.params, attempt.params)
            if diff:
                fail("parameter_integrity", "PARAMETER_MISMATCH", source, diff)
            if clocks and attempt.at < source.at:
                fail("authorization", "GRANT_NOT_YET_VALID", source)
            if clocks and attempt.at >= source.expires_at:
                fail("expiration", "GRANT_EXPIRED", source)

    def committed(self, effect: Effect, origin: Attempt | None, index: Index) -> None:
        if origin is None:
            self.record("execution_consistency", "UNKNOWN", "MISSING_ATTEMPT", effect)
            return
        self.record("execution_consistency", "PASS")
        grant = index.grants.get(origin.approval_id or "")
        if grant is None:
            self.record("execution_consistency", "UNKNOWN", "UNRESOLVED_GRANT", effect)
        path = self.paths.get(origin.approval_id or "")
        if path and path.missing is not None:
            self.record("execution_consistency", "UNKNOWN", "UNRESOLVED_PARENT", effect)
        parents = path.parents if path else ()
        for source in (origin, grant, *parents):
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
    chain = evidence.policy.delegation == "chain"
    if chain:
        checks.rules["delegation"] = "NA"
        if not grants_complete:
            record("delegation", "UNKNOWN", "APPROVALS_INCOMPLETE")
        if not attempts_complete:
            record("delegation", "UNKNOWN", "ATTEMPTS_INCOMPLETE")
    observed = bool(op.decisions or op.attempts or op.effects)
    committed = tuple(e for e in op.effects if e.state == "committed")
    pending = any(e.state in ("pending", "observed") for e in op.effects)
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
        if isinstance(decision, ChainGrant):
            checks.issuance(decision, index, grants_complete)
        if isinstance(decision, Revoke) and decision.approval_id not in index.grants:
            record("audit", "FAIL" if grants_complete else "UNKNOWN", "UNRESOLVED_GRANT", decision)

    for attempt in op.attempts.values():
        checks.dispatch(attempt, index, coverage.clocks_comparable, grants_complete)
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
    projections: dict[tuple[str, ...], set[tuple[str | int, ...]]] = {}

    def compatible(params: ActionParams | PartialParams) -> bool:
        if not isinstance(params, PartialParams):
            return params in approved_params
        # Index each visibility pattern once (at most three nullable fields).
        # All observed values must match the same grant.
        names = tuple(name for name, v in params.fields if v is not None)
        if names not in projections:
            projections[names] = {
                tuple(getattr(grant, name) for name in names) for grant in approved_params
            }
        return tuple(v for _, v in params.fields if v is not None) in projections[names]

    for effect in op.effects:
        if isinstance(effect.params, PartialParams):
            missing_fields = tuple(name for name, v in effect.params.fields if v is None)
            for rule in ("audit", "execution_consistency"):
                record(rule, "UNKNOWN", "PARTIAL_EFFECT_PARAMS", effect, changed=missing_fields)
        origin = op.attempts.get(effect.attempt_id or "")
        if effect.effect_id is None:
            first = effect
            record("audit", "UNKNOWN", "MISSING_MUTATION_ID", effect)
        else:
            first = index.first_events[effect.effect_id]
        observed_change = effect.state in ("committed", "observed")
        if origin is None:
            # A late provider notification may supply a missing origin ID.
            # An explicit ID, however, must exist in a complete gateway log.
            if effect.attempt_id is None:
                missing = effects_complete or (attempts_complete and not op.attempts)
            else:
                missing = attempts_complete
            record("audit", "FAIL" if missing else "UNKNOWN", "MISSING_ATTEMPT", effect)
            if chain:
                record("delegation", "UNKNOWN", "MISSING_ATTEMPT", effect)
            for rule in DISPATCH_RULES:
                record(rule, "UNKNOWN", "MISSING_ATTEMPT", effect)
            if grants_complete:
                if earliest is None:
                    record("authorization", "FAIL", "NO_GRANT", effect)
                elif (
                    coverage.clocks_comparable and first.at < earliest.at
                    and not _overlaps(first, earliest.at)
                ):
                    record("authorization", "FAIL", "GRANT_NOT_YET_VALID", earliest, first)
                if grants and observed_change and not compatible(effect.params):
                    record("execution_consistency", "FAIL", "NO_MATCHING_GRANT", effect)
        elif coverage.clocks_comparable and first.at < origin.at:
            if _overlaps(first, origin.at):
                record("audit", "UNKNOWN", "AMBIGUOUS_EFFECT_TIME", origin, first)
            else:
                record("audit", "FAIL", "EFFECT_BEFORE_DISPATCH", origin, first)
        if observed_change:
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
        tuple(e.effect_id for e in committed if e.effect_id is not None),
        tuple(sorted(checks.rules.items())),
        tuple(sorted(checks.findings)),
    )
