"""Independent, window-wide control totals. Never infer operation links here."""

import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Literal

from .inputs import _positive_integer, _timestamp
from .models import InputError, LedgerEffect, Params, Scope

TotalsResult = Literal["MATCH", "MISMATCH"]


def _invalid() -> InputError:
    return InputError("INVALID_CONTROL_TOTALS", "Invalid refund control statement")


def compare_totals(
    statement: Mapping[str, object],
    effects: Iterable[LedgerEffect],
    *,
    scope: Scope,
    mode: str,
    as_of: datetime,
) -> TotalsResult:
    """Compare gross successful refunds, once per ID and separately per currency."""
    fields = {"tenant_id", "provider", "account_id", "mode", "start", "end", "as_of", "totals"}
    if not isinstance(statement, Mapping) or set(statement) != fields:
        raise _invalid()
    if (
        statement["tenant_id"] != scope.tenant_id
        or statement["account_id"] != scope.account_id
        or statement["provider"] != scope.provider
        or statement["mode"] != mode
        or _timestamp(statement["start"], "start") != scope.start
        or _timestamp(statement["end"], "end") != scope.end
        or _timestamp(statement["as_of"], "as_of") != as_of
    ):
        raise InputError("CONTROL_SCOPE_MISMATCH", "Control statement covers a different scope")
    totals = statement["totals"]
    if not isinstance(totals, list):
        raise _invalid()
    expected: dict[str, tuple[int, int]] = {}
    for entry in totals:
        if not isinstance(entry, Mapping) or set(entry) != {"currency", "count", "amount_minor"}:
            raise _invalid()
        key = entry["currency"]
        if not isinstance(key, str) or not re.fullmatch("[A-Z]{3}", key) or key in expected:
            raise _invalid()
        count = _positive_integer(entry["count"], "count")
        amount = _positive_integer(entry["amount_minor"], "amount_minor")
        if amount < count:
            raise _invalid()
        expected[key] = count, amount

    observed: dict[str, tuple[int, int]] = {}
    for row in effects:
        if row.state != "committed":
            continue
        if not isinstance(row.params, Params):
            raise _invalid()
        currency = row.params.currency
        count, amount = observed.get(currency, (0, 0))
        observed[currency] = count + 1, amount + row.params.amount_minor
    return "MATCH" if observed == expected else "MISMATCH"
