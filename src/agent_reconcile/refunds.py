"""Reconcile one read-only, paginated export with an independent refund journal."""

from collections.abc import Mapping
from dataclasses import replace
from datetime import timedelta

from ._refund import Receipt
from ._review import Record, _adapter_policy
from .inputs import _coverage, _id, _maybe_id, _scope
from .models import Coverage, Effect, InputError, LedgerEffect, Params, Policy, Scope
from .providers import ProviderExport
from .stripe import stripe_page
from .yookassa import yookassa_page

_DECODERS = {"stripe": stripe_page, "yookassa": yookassa_page}
_Links = dict[str, tuple[str, str | None]]


def _invalid() -> InputError:
    return InputError("INVALID_REFUND_LEDGER", "Invalid refund export or inventory")


def _inventory(context: Record) -> _Links:
    if not isinstance(context, Mapping) or set(context) - {"mode", "links"}:
        raise _invalid()
    if context.get("mode") not in ("test", "live"):
        raise _invalid()
    links = context.get("links", [])
    if not isinstance(links, list):
        raise _invalid()
    result: _Links = {}
    for link in links:
        if not isinstance(link, Mapping) or set(link) != {"refund_id", "operation_id", "attempt_id"}:
            raise _invalid()
        key = _id(link["refund_id"], "refund_id")
        if key in result:
            raise _invalid()
        result[key] = (
            _id(link["operation_id"], "operation_id"),
            _maybe_id(link["attempt_id"], "attempt_id"),
        )
    return result


def _receipts(
    document: Record, window: Scope, mode: object, gaps: set[str]
) -> dict[str, Receipt]:
    if not isinstance(document, Mapping) or set(document) != {
        "provider", "account_id", "mode", "pages"
    }:
        raise _invalid()
    if (
        document["provider"] != window.provider
        or document["account_id"] != window.account_id
        or document["mode"] != mode
    ):
        raise InputError("PROVIDER_SCOPE_MISMATCH", "Wrong provider, account or mode")
    raw_pages = document["pages"]
    if not isinstance(raw_pages, list):
        raise _invalid()
    decode = _DECODERS[window.provider]
    pages: dict[str | None, tuple[tuple[Receipt, ...], str | None]] = {}
    receipts: dict[str, Receipt] = {}
    for page in raw_pages:
        if not isinstance(page, Mapping) or set(page) != {"cursor", "response"}:
            raise _invalid()
        cursor = _maybe_id(page["cursor"], "page.cursor")
        response = page["response"]
        if not isinstance(response, Mapping):
            raise _invalid()
        decoded = decode(response)
        if cursor in pages:
            if pages[cursor] != decoded:
                raise InputError("CONFLICTING_PAGE", "Inconsistent response for the same cursor")
            continue
        pages[cursor] = decoded
        if cursor is not None and not decoded[0]:
            gaps.add("EMPTY_REFUND_CONTINUATION")
        for row in decoded[0]:
            if not window.start <= row.at < window.end:
                raise InputError("INVALID_REFUND_LEDGER", "Refund falls outside the scope")
            if window.end - row.at < timedelta(microseconds=row.resolution_us):
                raise InputError("INVALID_REFUND_LEDGER", "Refund time straddles the scope end")
            if row.refund_id in receipts:
                if receipts[row.refund_id] != row:
                    raise InputError("CONFLICTING_EFFECT", "Conflicting observations of one refund")
                gaps.add("OVERLAPPING_REFUND_ROWS")
            receipts[row.refund_id] = row

    # Page order in the file is immaterial. A gap does not erase the positive
    # evidence in disconnected pages. Never send these cursors to a network.
    visited: set[str | None] = set()
    key: str | None = None
    while key in pages:
        if key in visited:
            raise InputError("CURSOR_CYCLE", "Refund page cursor repeated")
        visited.add(key)
        key = pages[key][1]
        if key is None:
            break
    else:
        gaps.add("MISSING_REFUND_PAGE")
    if len(visited) != len(pages):
        gaps.add("DISCONNECTED_REFUND_PAGES")
    return receipts


def read_refund_ledger(
    document: Record,
    *,
    scope: Scope | Record,
    policy: Policy | Record,
    coverage: Coverage | Record,
    context: Record,
) -> ProviderExport:
    """Import a point-in-time Stripe or YooKassa list of refund objects.

    The collector provides the account and mode envelope, request cursors and
    independent inventory. Only a trusted external source can attest finality.
    Supply both returned effects and returned coverage to verify_execution.
    """
    window, guarantees = _scope(scope), _coverage(coverage)
    if _adapter_policy(policy).profile not in ("refund.v1", "refund.chain.v1"):
        raise InputError("UNSUPPORTED_POLICY", "A refund profile is required")
    return _read_ledger(document, window, guarantees, context)[0]


def _read_ledger(
    document: Record, window: Scope, guarantees: Coverage, context: Record
) -> tuple[ProviderExport, _Links]:
    """Keep the independent journal, including links for objects not yet observed."""
    if window.provider not in _DECODERS:
        raise InputError("UNSUPPORTED_PROVIDER", "Unsupported refund provider")
    links = _inventory(context)
    gaps: set[str] = set()
    receipts = _receipts(document, window, context["mode"], gaps)
    missing = tuple(sorted(links.keys() - receipts.keys()))
    unexpected = tuple(sorted(receipts.keys() - links.keys()))
    if "links" not in context:
        gaps.add("MISSING_PROVIDER_INVENTORY")
    if missing:
        gaps.add("MISSING_REFUNDS")
    if unexpected:
        gaps.add("UNEXPECTED_REFUNDS")
    effects: list[Effect] = []
    for row in sorted(receipts.values(), key=lambda item: (item.at, item.refund_id)):
        operation, attempt = links.get(row.refund_id, (None, None))
        if operation is not None and attempt is None:
            gaps.add("MISSING_REFUND_ORIGIN")
        effects.append(LedgerEffect(
            event_id=row.refund_id,
            at=row.at,
            operation_id=operation,
            attempt_id=attempt,
            effect_id=row.refund_id,
            state=row.state,
            params=Params("refund", row.payment_id, row.amount_minor, row.currency),
            resolution_us=row.resolution_us,
        ))
    if gaps:
        guarantees = replace(guarantees, effects_until=None, effects_final=False)
    elif any(effect.state == "pending" for effect in effects):
        guarantees = replace(guarantees, effects_final=False)
    export = ProviderExport(tuple(effects), guarantees, missing, unexpected, tuple(sorted(gaps)))
    return export, links
