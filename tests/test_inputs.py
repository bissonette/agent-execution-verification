"""Boundary checks for application inputs and on-disk policies."""

import json
import sys
import unittest
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from agent_reconcile.inputs import load_policy, parse_evidence
from agent_reconcile.models import Coverage, Grant, InputError, Params, Policy

START = "2026-01-15T12:00:00Z"
END = "2026-01-15T13:00:00Z"


def snapshot() -> dict[str, Any]:
    params = {"action": "refund", "payment_id": "p1", "amount_minor": 500, "currency": "USD"}
    return {
        "policy": Policy(),
        "coverage": {},
        "scope": {
            "tenant_id": "shop",
            "provider": "demo",
            "account_id": "merchant",
            "expected_operations": ["op"],
            "start": START,
            "end": END,
        },
        "approvals": [
            {
                "kind": "grant",
                "event_id": "g",
                "at": START,
                "expires_at": END,
                "operation_id": "op",
                "approval_id": "a",
                "actor_id": "actor",
                "approver_id": "human",
                "params": params.copy(),
            }
        ],
        "attempts": [
            {
                "event_id": "d",
                "at": START,
                "operation_id": "op",
                "attempt_id": "attempt",
                "approval_id": None,
                "actor_id": "actor",
                "params": params.copy(),
            }
        ],
        "effects": [
            {
                "event_id": "e",
                "at": START,
                "effect_id": "refund",
                "operation_id": None,
                "attempt_id": None,
                "state": "committed",
                "params": params.copy(),
            }
        ],
    }


class EvidenceTests(unittest.TestCase):
    def test_freezes_iterables_and_accepts_explicit_absent_links(self) -> None:
        data = snapshot()
        data["approvals"] = iter(data["approvals"])
        result = parse_evidence(**data)
        data["effects"][0]["params"]["amount_minor"] = 100
        self.assertEqual(result.effects[0].params.amount_minor, 500)
        self.assertIsNone(result.effects[0].attempt_id)
        self.assertIsNone(result.effects[0].operation_id)
        self.assertIsNone(result.attempts[0].approval_id)
        self.assertIsNone(result.attempts[0].run_id)
        self.assertIsNone(result.attempts[0].idempotency_key)
        self.assertIsInstance(result.approvals[0], Grant)
        self.assertEqual(result.coverage, Coverage())
        self.assertEqual(result, parse_evidence(**asdict(result)))

    def test_typed_records_are_also_validated(self) -> None:
        data = snapshot()
        parsed = parse_evidence(**data)
        data.update(
            approvals=parsed.approvals,
            effects=parsed.effects,
            attempts=parsed.attempts,
            scope=parsed.scope,
            coverage=parsed.coverage,
        )
        self.assertEqual(parse_evidence(**data), parsed)
        data["attempts"] = (replace(parsed.attempts[0], actor_id=""),)
        with self.assertRaises(InputError):
            parse_evidence(**data)

    def test_typed_params_cannot_drop_recipient(self) -> None:
        @dataclass(frozen=True)
        class RedirectedRefund(Params):
            payee_id: str

        data = snapshot()
        effect = data["effects"][0]
        effect["params"] = RedirectedRefund(**effect["params"], payee_id="redirect")
        with self.assertRaises(InputError) as raised:
            parse_evidence(**data)
        self.assertEqual(raised.exception.code, "INVALID_INPUT")

    def test_positive_integer_minor_units_only(self) -> None:
        for bad in (0, -1, 0.1, 500.0, False, True, "500", None):
            with self.subTest(value=bad), self.assertRaisesRegex(InputError, "amount_minor"):
                data = snapshot()
                data["attempts"][0]["params"]["amount_minor"] = bad
                parse_evidence(**data)

    def test_invalid_identifiers_discriminators_and_protected_fields(self) -> None:
        for stream, key, wrong in (
            ("attempts", "event_id", "  "),
            ("attempts", "actor_id", "id\nnotice"),
            ("attempts", "approval_id", 1),
            ("approvals", "kind", "accept"),
            ("effects", "state", "reversed"),
            ("effects", "operation_id", ""),
            ("effects", "attempt_id", False),
        ):
            with self.subTest(stream=stream, field=key), self.assertRaises(InputError):
                data = snapshot()
                data[stream][0][key] = wrong
                parse_evidence(**data)
        for key, wrong in (("action", "charge"), ("currency", "usd"), ("currency", "US")):
            with self.subTest(field=key), self.assertRaises(InputError):
                data = snapshot()
                data["effects"][0]["params"][key] = wrong
                parse_evidence(**data)

    def test_utc_time_and_exclusive_window_end(self) -> None:
        data = snapshot()
        data["attempts"][0]["at"] = "2026-01-15T12:59:59.999999+00:00"
        result = parse_evidence(**data)
        self.assertEqual(result.attempts[0].at, datetime(2026, 1, 15, 12, 59, 59, 999999, UTC))
        for bad in (
            END,
            "2026-01-15T11:59:59Z",
            "2026-02-31T12:30:00Z",
            "2026-01-15T12:30:00",
            "2026-01-15T12:30:00.0000001Z",
            "2026-01-15T14:30:00+02:00",
            datetime(2026, 1, 15, 12),
            None,
        ):
            with self.subTest(value=bad), self.assertRaises(InputError):
                data["attempts"][0]["at"] = bad
                parse_evidence(**data)

    def test_invalid_expiry_windows_and_operation_sets(self) -> None:
        for key, value in (
            ("start", END),
            ("end", START),
            ("expected_operations", []),
            ("expected_operations", ["op", "op"]),
            ("expected_operations", ["op", ""]),
            ("expected_operations", "op"),
        ):
            with self.subTest(field=key, value=value), self.assertRaises(InputError):
                data = snapshot()
                data["scope"][key] = value
                parse_evidence(**data)
        data = snapshot()
        data["approvals"][0]["expires_at"] = START
        with self.assertRaisesRegex(InputError, "expires_at"):
            parse_evidence(**data)

    def test_coverage_cannot_be_implicitly_coerced(self) -> None:
        for key, value in (
            ("effects_final", "false"),
            ("clocks_comparable", 1),
            ("effects_until", False),
            ("attempts_until", "later"),
        ):
            with self.subTest(field=key), self.assertRaises(InputError):
                data = snapshot()
                data["coverage"][key] = value
                parse_evidence(**data)

    def test_wrong_channel_and_incomplete_records_are_rejected(self) -> None:
        for wrong in (None, {}, "", [None], [snapshot()["approvals"][0]]):
            with self.subTest(value=wrong), self.assertRaises(InputError):
                data = snapshot()
                data["effects"] = wrong
                parse_evidence(**data)
        data = snapshot()
        del data["effects"][0]["operation_id"]
        with self.assertRaisesRegex(InputError, "operation_id"):
            parse_evidence(**data)

    def test_rejects_unknown_fields_without_echoing_untrusted_data(self) -> None:
        data = snapshot()
        data["attempts"][0]["params"]["secret-field"] = "secret-value"
        with self.assertRaises(InputError) as raised:
            parse_evidence(**data)
        self.assertNotIn("secret", str(raised.exception))


class PolicyTests(unittest.TestCase):
    def test_policy_subclass_cannot_drop_additional_constraint(self) -> None:
        @dataclass(frozen=True)
        class RestrictedPolicy(Policy):
            require_manager: bool = True

        with self.assertRaises(InputError) as raised:
            load_policy(RestrictedPolicy())
        self.assertEqual(raised.exception.code, "INVALID_POLICY")

    def test_rejects_invalid_policy_objects_and_mappings(self) -> None:
        for key, bad in (
            ("max_effects", True),
            ("version", 1.0),
            ("authorization_at", "commit"),
            ("delegation", "chain"),
            ("profile", "refund.v2"),
            ("require_effect", 0),
        ):
            policy: dict[str, Any] = {**asdict(Policy()), key: bad}
            for value in (policy, Policy(**policy)):
                with self.subTest(field=key), self.assertRaises(InputError):
                    load_policy(value)
        for value in (None, {}, {**asdict(Policy()), "unknown": False}):
            with self.subTest(policy=value), self.assertRaises(InputError):
                load_policy(value)

    def test_json_policy_and_duplicate_keys(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "policy.json"
            text = json.dumps(asdict(Policy(require_effect=False)))
            path.write_text(text, encoding="utf-8")
            self.assertEqual(load_policy(str(path)), Policy(require_effect=False))
            path.write_text(text[:-1] + ', "require_effect": true}', encoding="utf-8")
            with self.assertRaisesRegex(InputError, "duplicate"):
                load_policy(path)

    def test_policy_file_errors(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "missing.json"
            with self.assertRaises(InputError):
                load_policy(path)
            for raw in (b"{", b"\xff", b"[]"):
                path.write_bytes(raw)
                with self.assertRaises(InputError):
                    load_policy(path)

    def test_missing_optional_yaml_dependency(self) -> None:
        with TemporaryDirectory() as directory, patch.dict(sys.modules, {"yaml": None}):
            path = Path(directory) / "policy.yaml"
            path.write_text("version: 1", encoding="utf-8")
            with self.assertRaises(InputError) as raised:
                load_policy(path)
            self.assertEqual(raised.exception.code, "YAML_UNAVAILABLE")

    @unittest.skipIf(find_spec("yaml") is None, "optional PyYAML extra is unavailable")
    def test_yaml_strict_mapping_and_boolean_types(self) -> None:
        text = (
            "version: 1\nprofile: refund.v1\nauthorization_at: dispatch\n"
            "delegation: forbid\nmax_effects: 1\nrequire_effect: false\n"
        )
        with TemporaryDirectory() as directory:
            path = Path(directory) / "policy.yml"
            path.write_text(text, encoding="utf-8")
            self.assertEqual(load_policy(path), Policy(require_effect=False))
            for bad in (
                text + "version: 1\n",
                text + "---\nprofile: refund.v1\n",
                text.replace("false", "off"),
                text.replace("false", '"false"'),
                text.replace("false", "[false]"),
                text.replace("false", "!!timestamp invalid"),
                text + "<<: {version: 1}\n",
            ):
                with self.subTest(text=bad), self.assertRaises(InputError):
                    path.write_text(bad, encoding="utf-8")
                    load_policy(path)
