"""Policy selects one immutable action schema for all three evidence channels."""

import unittest
from dataclasses import FrozenInstanceError, asdict, dataclass, fields, replace
from datetime import UTC, datetime, timedelta
from typing import Any, get_args

from agent_reconcile import (
    AccessChangeParams,
    ActionParams,
    Attempt,
    ChainGrant,
    Coverage,
    Effect,
    EmailParams,
    FileDeleteParams,
    Grant,
    InputError,
    IssueCreateParams,
    IssueUpdateParams,
    Params,
    Policy,
    Scope,
)
from agent_reconcile.inputs import _params, load_policy, parse_evidence

START = datetime(2026, 1, 15, 12, tzinfo=UTC)
SCOPE = Scope("tenant", "service", "account", START, START + timedelta(hours=1), ("op",))
PROFILES: dict[str, ActionParams] = {
    "email.send.v1": EmailParams("email.send", "sender", "recipient", "message-v2"),
    "file.delete.v1": FileDeleteParams("file.delete", "store", "object", "version-3"),
    "access.change.v1": AccessChangeParams("access.change", "resource", "user", "none", "viewer"),
    "github.issue.create.v1": IssueCreateParams("github.issue.create", "repo", "title-1", "body-2"),
    "github.issue.update.v1": IssueUpdateParams(
        "github.issue.update", "repo", 42, "revision-2", "title-3", "body-4", "closed"
    ),
}
REFUND = Params("refund", "payment", 100, "USD")


def _snapshot(profile: str, params: ActionParams, *, chain: bool = False) -> dict[str, Any]:
    common: dict[str, Any] = {
        "event_id": "g",
        "at": START,
        "operation_id": "op",
        "approval_id": "approval",
        "approver_id": "reviewer",
        "actor_id": "actor",
        "expires_at": SCOPE.end,
        "params": params,
    }
    grant: Grant
    if chain:
        grant = ChainGrant(**common, parent_approval_id=None, remaining_depth=1)
    else:
        grant = Grant(**common)
    return {
        "scope": SCOPE,
        "coverage": Coverage(),
        "policy": Policy(profile=profile, delegation="chain" if chain else "forbid"),
        "approvals": [grant],
        "attempts": [Attempt("a", START, "op", "approval", "try", "actor", params)],
        "effects": [Effect("e", START, "op", "try", "effect", "committed", params)],
    }


class ActionInputTests(unittest.TestCase):
    def test_typed_records_and_mappings_round_trip_for_both_delegation_modes(self) -> None:
        classes = {type(p) for p in PROFILES.values()} | {Params}
        self.assertEqual(set(get_args(ActionParams)), classes)
        for profile, params in PROFILES.items():
            for chain in (False, True):
                with self.subTest(profile=profile, chain=chain):
                    raw = _snapshot(profile, params, chain=chain)
                    evidence = parse_evidence(**raw)
                    self.assertEqual(evidence, parse_evidence(**asdict(evidence)))
                    self.assertEqual(evidence.policy, raw["policy"])
                    grant = evidence.approvals[0]
                    self.assertIs(type(grant), ChainGrant if chain else Grant)
                    self.assertIsInstance(grant, Grant)
                    for row in (grant, evidence.attempts[0], evidence.effects[0]):
                        self.assertEqual(row.params, params)
                        self.assertIs(type(row.params), type(params))
                        self.assertFalse(hasattr(row.params, "__dict__"))
                        with self.assertRaises(FrozenInstanceError):
                            setattr(row.params, "action", "different")

    def test_chain_opt_in_enforces_the_grant_shape_in_both_directions(self) -> None:
        for profile, params in PROFILES.items():
            for chain in (False, True):
                raw = _snapshot(profile, params, chain=chain)
                raw["approvals"] = _snapshot(profile, params, chain=not chain)["approvals"]
                with self.subTest(profile=profile, chain=chain), self.assertRaises(InputError):
                    parse_evidence(**raw)

    def test_one_mixed_row_is_rejected_in_each_channel(self) -> None:
        all_profiles = {**PROFILES, "refund.v1": REFUND}
        for profile, params in all_profiles.items():
            for foreign in all_profiles.values():
                if foreign == params:
                    continue
                for source in ("approvals", "attempts", "effects"):
                    raw = _snapshot(profile, params)
                    raw[source][0] = replace(raw[source][0], params=foreign)
                    with self.subTest(profile=profile, action=foreign.action, source=source):
                        with self.assertRaises(InputError):
                            parse_evidence(**raw)
                        raw[source][0] = asdict(raw[source][0])
                        with self.assertRaises(InputError):
                            parse_evidence(**raw)

    def test_every_field_is_required_and_no_unreviewed_fields_are_dropped(self) -> None:
        for profile, params in PROFILES.items():
            original = asdict(params)
            for name in original:
                partial = original.copy()
                del partial[name]
                with self.subTest(profile=profile, missing=name), self.assertRaises(InputError):
                    _params(partial, "params", profile)
            extended = {**original, "extra-recipient": "private-value"}
            with self.assertRaises(InputError) as caught:
                _params(extended, "params", profile)
            self.assertNotIn("private-value", str(caught.exception))

    def test_revalidate_action_ids_and_versions_even_on_typed_objects(self) -> None:
        for profile, params in PROFILES.items():
            for field in fields(params):
                if field.name in ("issue_number", "previous_role", "new_role", "state"):
                    continue
                invalid = ("refund",) if field.name == "action" else ("", " ", "id\n", 1, None)
                for bad in invalid:
                    row = {**asdict(params), field.name: bad}
                    with self.subTest(profile=profile, field=field.name, bad=bad):
                        self.assert_invalid_mapping_and_record(profile, params, row)

    def assert_invalid_mapping_and_record(
        self, profile: str, params: ActionParams, row: dict[str, Any]
    ) -> None:
        for value in (row, type(params)(**row)):
            with self.assertRaises(InputError):
                _params(value, "params", profile)

    def test_reject_typed_extension_that_alters_the_recipient_set(self) -> None:
        @dataclass(frozen=True)
        class CarbonCopy(EmailParams):
            copy_to: str

        email = CarbonCopy("email.send", "sender", "recipient", "message-7", "another-user")
        with self.assertRaises(InputError):
            parse_evidence(**_snapshot("email.send.v1", email))

    def test_exact_access_roles_and_actual_role_transition(self) -> None:
        profile = "access.change.v1"
        params = PROFILES[profile]
        for old in ("none", "viewer", "editor", "admin"):
            for new in ("none", "viewer", "editor", "admin"):
                row = {**asdict(params), "previous_role": old, "new_role": new}
                with self.subTest(previous=old, new=new):
                    if old == new:
                        self.assert_invalid_mapping_and_record(profile, params, row)
                    else:
                        self.assertEqual(asdict(_params(row, "params", profile)), row)
        for name in ("previous_role", "new_role"):
            for bad in (None, "owner", "ADMIN", False, " viewer", ["editor"]):
                with self.subTest(field=name, bad=bad):
                    row = {**asdict(params), name: bad}
                    self.assert_invalid_mapping_and_record(profile, params, row)

    def test_issue_number_and_lifecycle_state_are_distinct_from_effect_state(self) -> None:
        profile = "github.issue.update.v1"
        params = PROFILES[profile]
        for state in ("open", "closed"):
            row = {**asdict(params), "state": state, "issue_number": 1}
            evidence = parse_evidence(**_snapshot(profile, _params(row, "params", profile)))
            self.assertEqual(evidence.effects[0].state, "committed")
            self.assertEqual(asdict(evidence.effects[0].params), row)
        for name, bad in (
            ("issue_number", True),
            ("issue_number", False),
            ("issue_number", 0),
            ("issue_number", -1),
            ("issue_number", 1.0),
            ("issue_number", "42"),
            ("state", "committed"),
            ("state", "OPEN"),
            ("state", None),
        ):
            with self.subTest(field=name, bad=bad):
                row = {**asdict(params), name: bad}
                self.assert_invalid_mapping_and_record(profile, params, row)


class ActionPolicyTests(unittest.TestCase):
    def test_reject_unknown_profiles_versions_and_delegation_modes(self) -> None:
        for profile, delegation in (
            ("file.delete", "forbid"),
            ("file.delete.chain.v1", "chain"),
            ("github.issue.update.v2", "forbid"),
            ("email.send.v1", "infer"),
            ("access.change.v1", "allow"),
            ("refund.v1", "chain"),
            ("refund.chain.v1", "forbid"),
        ):
            with self.subTest(profile=profile, delegation=delegation):
                policy = Policy(profile=profile, delegation=delegation)
                for candidate in (policy, asdict(policy)):
                    with self.assertRaises(InputError):
                        load_policy(candidate)

    def test_new_profiles_cannot_override_the_other_policy_constraints(self) -> None:
        for profile in PROFILES:
            policy = Policy(profile=profile, require_effect=False)
            self.assertEqual(load_policy(asdict(policy)), policy)
            for name, value in (
                ("version", 2),
                ("authorization_at", "commit"),
                ("max_effects", 2),
                ("require_effect", "no"),
                ("profile", []),
            ):
                with self.subTest(profile=profile, field=name), self.assertRaises(InputError):
                    load_policy({**asdict(policy), name: value})

    def test_refund_profiles_keep_original_schema_and_default(self) -> None:
        self.assertEqual(_params(asdict(REFUND), "params"), REFUND)
        for profile, chain in (("refund.v1", False), ("refund.chain.v1", True)):
            raw = _snapshot(profile, REFUND, chain=chain)
            parsed = parse_evidence(**raw)
            self.assertEqual(parsed.attempts[0].params, REFUND)
        for params in PROFILES.values():
            with self.assertRaises(InputError):
                _params(params, "params")
