"""Follow explicit approval-service links, including unused grants and missing parents."""

from dataclasses import dataclass

from .models import MAX_DELEGATION_DEPTH, ChainGrant, Revoke
from .reconcile import Index


@dataclass(frozen=True, slots=True)
class Violation:
    code: str
    child: ChainGrant
    source: ChainGrant | Revoke


@dataclass(frozen=True, slots=True)
class Lineage:
    parents: tuple[ChainGrant, ...]
    violations: tuple[Violation, ...]
    missing: str | None = None


def trace_chain(leaf: ChainGrant, index: Index) -> Lineage:
    """Check issuance in the approval service's own clock domain.

    Paths run from a child toward a trusted root. A missing parent keeps the
    known prefix and its violations. Each lookup costs at most eight hops,
    even for cyclic or adversarially long input.
    """
    parents: list[ChainGrant] = []
    violations: list[Violation] = []
    visited = {leaf.approval_id}
    actors = {leaf.actor_id: leaf}
    child = leaf
    while (key := child.parent_approval_id) is not None:
        # Even if the grant export is missing, a revocation names its target.
        revoked = index.revoked.get(key)
        if revoked is not None and revoked.at <= leaf.at:
            violations.append(Violation("DELEGATION_REVOKED", leaf, revoked))
        if len(parents) >= MAX_DELEGATION_DEPTH:
            violations.append(Violation("DELEGATION_DEPTH", leaf, child))
            break
        parent = index.grants.get(key)
        if not isinstance(parent, ChainGrant):
            if leaf.remaining_depth + len(parents) >= MAX_DELEGATION_DEPTH:
                violations.append(Violation("DELEGATION_DEPTH", leaf, child))
            return Lineage(tuple(parents), tuple(violations), key)
        if key in visited:
            violations.append(Violation("DELEGATION_CYCLE", child, parent))
            break
        visited.add(key)
        if parent.actor_id in actors:
            violations.append(Violation("DELEGATION_CYCLE", actors[parent.actor_id], parent))
        actors[parent.actor_id] = parent
        if child.approver_id != parent.actor_id:
            violations.append(Violation("DELEGATION_ISSUER", child, parent))
        if child.operation_id != parent.operation_id:
            violations.append(Violation("DELEGATION_SCOPE", child, parent))
        if child.params != parent.params:
            violations.append(Violation("DELEGATION_PARAMS", child, parent))
        if child.remaining_depth >= parent.remaining_depth:
            violations.append(Violation("DELEGATION_DEPTH", child, parent))
        if child.at < parent.at or child.expires_at > parent.expires_at:
            violations.append(Violation("DELEGATION_WINDOW", child, parent))
        parents.append(parent)
        child = parent
    return Lineage(tuple(parents), tuple(violations))
