"""Provider-only version gaps must not erase confirmed external effects."""

import unittest
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from itertools import combinations
from typing import Any

from agent_reconcile import (
    ActionParams,
    Attempt,
    Coverage,
    Effect,
    EmailParams,
    Grant,
    InputError,
    IssueCreateParams,
    IssueUpdateParams,
    Policy,
    Scope,
    verify_execution,
)
from agent_reconcile.inputs import parse_evidence, provider_params
from agent_reconcile.models import PartialParams

START = datetime(2026, 1, 15, 12, tzinfo=UTC)
END = START + timedelta(hours=1)
SCOPE = Scope("tenant", "service", "account", START, END, ("op",))
COVERAGE = Coverage(END, END, END, effects_final=True, clocks_comparable=True)
EMAIL = EmailParams("email.send", "sender", "recipient", "message")
CREATE = IssueCreateParams("github.issue.create", "repo", "title", "body")
UPDATE = IssueUpdateParams("github.issue.update", "repo", 41, "rev", "title", "body", "open")


def _effect(params: ActionParams, **observed: object) -> Effect:
    row = {**asdict(params), **observed}
    parsed = provider_params(row, f"{params.action}.v1")
    return Effect("event", START, "op", "attempt", "effect", "committed", parsed)


def _snapshot(params: ActionParams, *effects: Effect) -> dict[str, Any]:
    return {
        "scope": SCOPE,
        "coverage": COVERAGE,
        "policy": Policy(profile=f"{params.action}.v1"),
        "approvals": [Grant("g", START, "op", "grant", "user", "actor", END, params)],
        "attempts": [Attempt("a", START, "op", "grant", "attempt", "actor", params)],
        "effects": effects,
    }


class ProviderParameterTests(unittest.TestCase):
    def test_only_version_gaps_are_permitted_and_key_order_is_irrelevant(self) -> None:
        for params, nullable in (
            (EMAIL, ("message_version_id",)),
            (CREATE, ("title_version_id", "body_version_id")),
            (UPDATE, ("title_version_id", "body_version_id", "expected_revision")),
        ):
            profile = f"{params.action}.v1"
            row = asdict(params)
            self.assertEqual(provider_params(row, profile), params)
            for name in row:
                if name not in nullable:
                    with self.subTest(field=name), self.assertRaises(InputError):
                        provider_params({**row, name: None}, profile)
                with self.assertRaises(InputError):
                    provider_params({k: v for k, v in row.items() if k != name}, profile)
            for size in range(1, len(nullable) + 1):
                for missing in combinations(nullable, size):
                    with self.subTest(profile=profile, missing=missing):
                        raw = {**row, **dict.fromkeys(missing)}
                        partial = provider_params(raw, profile)
                        self.assertIsInstance(partial, PartialParams)
                        reversed_row = dict(reversed(raw.items()))
                        self.assertEqual(partial, provider_params(reversed_row, profile))
                        assert isinstance(partial, PartialParams)
                        self.assertEqual({"action": partial.action, **dict(partial.fields)}, raw)
                        effect = _effect(params, **dict.fromkeys(missing))
                        report = verify_execution(**_snapshot(params, effect))
                        self.assertEqual(report.verdict, "UNKNOWN")
                        self.assertEqual(report.reason_codes, ("PARTIAL_EFFECT_PARAMS",))
                        result = report.operations[0]
                        self.assertEqual((result.outcome, result.min_committed), ("EXECUTED", 1))
                        self.assertEqual(dict(result.rules)["idempotency"], "PASS")
                        self.assertEqual(
                            {f.rule for f in result.findings}, {"audit", "execution_consistency"}
                        )
                        for finding in result.findings:
                            self.assertEqual(finding.status, "UNKNOWN")
                            self.assertEqual(set(finding.fields), set(missing))

    def test_partial_rows_still_validate_every_observed_field(self) -> None:
        row = {**asdict(UPDATE), "expected_revision": None}
        for name, value in (
            ("action", "github.issue.create"),
            ("repository_id", " "),
            ("issue_number", True),
            ("issue_number", 0),
            ("state", "committed"),
            ("title_version_id", 9),
            ("body_version_id", ""),
            ("unexpected", None),
        ):
            with self.subTest(field=name, value=value), self.assertRaises(InputError):
                provider_params({**row, name: value}, "github.issue.update.v1")
        with self.assertRaises(InputError):
            provider_params(
                {"action": "file.delete", "storage_id": "s", "object_id": "o", "version_id": None},
                "file.delete.v1",
            )

    def test_snapshot_mappings_grants_and_dispatches_cannot_opt_in(self) -> None:
        effect = _effect(EMAIL, message_version_id=None)
        raw = {**asdict(EMAIL), "message_version_id": None}
        for source in ("approvals", "attempts", "effects"):
            data = _snapshot(EMAIL, _effect(EMAIL))
            original = data[source][0]
            for params in (raw, effect.params, asdict(effect.params)):
                with self.subTest(source=source, params=params):
                    data[source] = [{**asdict(original), "params": params}]
                    with self.assertRaises(InputError):
                        parse_evidence(**data)
                    if source != "effects" or params is not effect.params:
                        data[source] = [replace(original, params=params)]
                        with self.assertRaises(InputError):
                            parse_evidence(**data)

    def test_hand_constructed_partial_objects_are_revalidated(self) -> None:
        effect = _effect(EMAIL, message_version_id=None)
        assert isinstance(effect.params, PartialParams)
        pairs = effect.params.fields
        malformed: tuple[Any, ...] = (
            list(pairs),
            (*pairs, pairs[0]),
            (*pairs, ("action", "email.send")),
            (*pairs, ("extra", None)),
            (*pairs, ("bad",)),
            (*pairs, ([], 1)),
            pairs[:-1],
            (("sender_id", None), *pairs[1:]),
            (*pairs[:-1], ("message_version_id", "no-gap")),
        )
        for bad in malformed:
            changed = replace(effect, params=PartialParams("email.send", bad))
            with self.subTest(fields=bad), self.assertRaises(InputError):
                parse_evidence(**_snapshot(EMAIL, changed))
        with self.assertRaises(InputError):
            parse_evidence(**_snapshot(UPDATE, effect))

    def test_observed_mismatch_and_duplicate_each_outweigh_unknown(self) -> None:
        first = _effect(EMAIL, message_version_id=None, recipient_id="private-alternative")
        mismatch = verify_execution(**_snapshot(EMAIL, first))
        self.assertEqual(mismatch.verdict, "FAIL")
        findings = [f for f in mismatch.operations[0].findings if f.code == "EFFECT_MISMATCH"]
        self.assertEqual(len(findings), 2)
        self.assertTrue(all(f.fields == ("recipient_id",) for f in findings))
        self.assertNotIn("private-alternative", str(mismatch.to_dict()))
        first = _effect(EMAIL, message_version_id=None)
        second = replace(first, event_id="e2", effect_id="second")
        duplicate = verify_execution(**_snapshot(EMAIL, first, second))
        self.assertEqual(duplicate.verdict, "FAIL")
        self.assertEqual(duplicate.operations[0].min_committed, 2)
        self.assertIn("DUPLICATE_EFFECT", duplicate.reason_codes)

    def test_missing_origin_requires_one_grant_covering_all_visible_values(self) -> None:
        data = _snapshot(EMAIL, _effect(EMAIL, message_version_id=None))
        data["attempts"] = []
        data["coverage"] = replace(COVERAGE, attempts_until=None)
        other = replace(EMAIL, sender_id="other-sender", recipient_id="other-recipient")
        data["approvals"].append(
            replace(data["approvals"][0], event_id="g2", approval_id="other", params=other)
        )
        self.assertEqual(verify_execution(**data).verdict, "UNKNOWN")
        data["effects"] = [_effect(EMAIL, message_version_id=None, sender_id="other-sender")]
        report = verify_execution(**data)
        self.assertEqual(report.verdict, "FAIL")
        self.assertIn("NO_MATCHING_GRANT", report.reason_codes)

    def test_only_consistent_observations_of_one_effect_can_resolve_a_gap(self) -> None:
        first = _effect(UPDATE, expected_revision=None, body_version_id=None)
        second = replace(_effect(UPDATE, title_version_id=None), event_id="e2")
        complete = replace(_effect(UPDATE), event_id="e3")
        for history in ((first, second), (second, first), (first, complete), (complete, second)):
            report = verify_execution(**_snapshot(UPDATE, *history))
            report.assert_passed()
            self.assertEqual(report.operations[0].min_committed, 1)
        conflicting = replace(
            _effect(UPDATE, title_version_id=None, issue_number=2), event_id="conflict"
        )
        with self.assertRaises(InputError) as caught:
            verify_execution(**_snapshot(UPDATE, first, conflicting))
        self.assertEqual(caught.exception.code, "CONFLICTING_EFFECT")
        with self.assertRaises(InputError) as caught:
            verify_execution(**_snapshot(UPDATE, first, replace(second, event_id=first.event_id)))
        self.assertEqual(caught.exception.code, "CONFLICTING_EVENT")
