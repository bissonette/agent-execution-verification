"""Exercise the trust boundary between provider events, receipts and the verifier."""

import json
import unittest
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path

from agent_reconcile import InputError, verify_execution
from agent_reconcile.providers import read_provider_events

DATA = Path(__file__).resolve().parents[1] / "examples" / "providers"


def example(name):
    directory = DATA / name
    data = json.loads((directory / "snapshot.json").read_bytes())
    events = json.loads((directory / "events.json").read_bytes())["events"]
    return data, events


def read(data, events):
    return read_provider_events(
        events,
        scope=data["scope"],
        coverage=data["coverage"],
        policy=data["policy"],
        context=data["provider_context"],
    )


def verify(data, events):
    batch = read(data, events)
    return verify_execution(
        approvals=data["approvals"],
        attempts=data["attempts"],
        scope=data["scope"],
        policy=data["policy"],
        effects=batch.effects,
        coverage=batch.coverage,
    )


class ReceiptTests(unittest.TestCase):
    def test_ses_redelivery_and_two_independent_acceptances(self):
        data, events = example("ses")
        baseline = verify(data, events)
        self.assertEqual(baseline.reason_codes, ("DUPLICATE_EFFECT",))
        self.assertEqual(baseline.operations[0].min_committed, 2)
        self.assertEqual(verify(data, [events[1], events[0], events[1]]), baseline)
        data["provider_context"]["links"].pop()
        verify(data, [events[0], events[0]]).assert_passed()

    def test_unavailable_message_body_does_not_hide_duplicates_or_wrong_recipient(self):
        data, events = example("ses")
        for link in data["provider_context"]["links"]:
            del link["message_version_id"]
        report = verify(data, events)
        self.assertEqual(report.verdict, "FAIL")
        self.assertIn("DUPLICATE_EFFECT", report.reason_codes)
        self.assertIn("PARTIAL_EFFECT_PARAMS", report.reason_codes)
        data["provider_context"]["links"].pop()
        self.assertEqual(verify(data, events[:1]).verdict, "UNKNOWN")
        events[0]["mail"]["destination"] = ["other@example.test"]
        report = verify(data, events[:1])
        self.assertIn("EFFECT_MISMATCH", report.reason_codes)
        self.assertEqual(report.verdict, "FAIL")
        self.assertNotIn("example.test", json.dumps(report.to_dict(redact=True)))

    def test_missing_inventory_or_missing_events_cannot_pass(self):
        data, events = example("ses")
        batch = read(data, events[:1])
        self.assertEqual(batch.missing_event_ids, ("ses-message-2",))
        self.assertIsNone(batch.coverage.effects_until)
        self.assertFalse(batch.coverage.effects_final)
        self.assertIsNotNone(batch.coverage.attempts_until)
        self.assertEqual(verify(data, events[:1]).verdict, "UNKNOWN")
        data["provider_context"] = {}
        self.assertIn("MISSING_PROVIDER_INVENTORY", read(data, []).gaps)
        self.assertEqual(verify(data, []).verdict, "UNKNOWN")
        data["provider_context"] = {"links": []}
        self.assertEqual(verify(data, []).verdict, "FAIL")
        self.assertIn("EFFECT_REQUIRED", verify(data, []).reason_codes)

    def test_unexpected_receipt_is_preserved_without_matching_by_value(self):
        data, events = example("ses")
        data["provider_context"]["links"].pop()
        events[1]["mail"]["tags"] = {"attempt_id": ["try-2"], "operation_id": ["ticket-17"]}
        batch = read(data, events)
        self.assertEqual(batch.unexpected_event_ids, ("ses-message-2",))
        self.assertIsNone(batch.effects[1].attempt_id)
        self.assertEqual(verify(data, events).unlinked, ("ses-message-2",))
        self.assertEqual(verify(data, events).verdict, "UNKNOWN")

    def test_duplicate_proof_survives_an_incomplete_inventory(self):
        data, events = example("ses")
        links = data["provider_context"]["links"]
        links.append({**links[1], "event_id": "missing"})
        report = verify(data, events)
        self.assertIn("DUPLICATE_EFFECT", report.reason_codes)
        self.assertEqual(report.verdict, "FAIL")

    def test_import_never_promotes_coverage(self):
        data, events = example("issue-create")
        data["coverage"] = {}
        report = verify(data, events)
        self.assertEqual(report.verdict, "UNKNOWN")
        self.assertFalse(report.coverage.effects_final)
        self.assertIsNone(report.coverage.effects_until)

    def test_create_counts_issues_across_distinct_deliveries(self):
        data, events = example("issue-create")
        events.append(deepcopy(events[0]))
        events[1]["delivery_id"] = "additional"
        links = data["provider_context"]["links"]
        links.append({**links[0], "event_id": "additional"})
        verify(data, events).assert_passed()
        events[1]["payload"]["issue"].update(id=74009, number=53)
        self.assertIn("DUPLICATE_EFFECT", verify(data, events).reason_codes)

    def test_update_counts_mutations_even_with_equal_timestamps(self):
        data, events = example("issue-update")
        events.append({**events[0], "delivery_id": "additional"})
        links = data["provider_context"]["links"]
        links.append({**links[0], "event_id": "additional"})
        verify(data, events).assert_passed()
        links[1].update(mutation_id="mutation-301", attempt_id="try-2")
        events[1] = deepcopy(events[1])
        events[1]["payload"]["issue"]["updated_at"] = "2026-01-15T12:02:02Z"
        self.assertIn("DUPLICATE_EFFECT", verify(data, events).reason_codes)
        events[0]["payload"]["issue"]["updated_at"] = "2026-01-15T12:02:02Z"
        self.assertIn("DUPLICATE_EFFECT", verify(data, events).reason_codes)

    def test_missing_mutation_identity_cannot_prove_an_update(self):
        data, events = example("issue-update")
        del data["provider_context"]["links"][0]["mutation_id"]
        batch = read(data, events)
        self.assertIsNone(batch.effects[0].effect_id)
        self.assertEqual(batch.gaps, ("MISSING_MUTATION_ID",))
        self.assertEqual(verify(data, events).verdict, "UNKNOWN")
        # An unknown mutation count cannot erase independently visible drift.
        events[0]["payload"]["issue"]["number"] += 1
        report = verify(data, events * 3)
        self.assertEqual(report.verdict, "FAIL")
        self.assertEqual(report.operations[0].effect_ids, ())
        self.assertIn("EFFECT_MISMATCH", report.reason_codes)
        self.assertEqual(dict(report.operations[0].rules)["idempotency"], "UNKNOWN")

    def test_only_typed_observations_can_omit_mutation_identity(self):
        data, events = example("issue-update")
        del data["provider_context"]["links"][0]["mutation_id"]
        effect = read(data, events).effects[0]
        del data["provider_context"]
        result = verify_execution(**data, effects=[effect])
        self.assertEqual(result.verdict, "UNKNOWN")
        self.assertIn("MISSING_MUTATION_ID", result.reason_codes)
        for invalid in (
            asdict(effect), replace(effect, state="committed"), replace(effect, attempt_id=None),
            replace(effect, operation_id=None), replace(effect, effect_id="unproven"),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(InputError):
                verify_execution(**data, effects=[invalid])

    def test_delivery_action_is_immutable_but_one_mutation_can_emit_two_actions(self):
        data, events = example("issue-update")
        events.append(deepcopy(events[0]))
        events[1]["payload"]["action"] = "edited"
        with self.assertRaises(InputError) as err:
            read(data, events)
        self.assertEqual(err.exception.code, "CONFLICTING_EVENT")
        events[1]["delivery_id"] = "additional"
        links = data["provider_context"]["links"]
        links.append({**links[0], "event_id": "additional"})
        del links[0]["previous_revision"]
        verify(data, events).assert_passed()
        links[0]["previous_revision"] = "conflicting"
        with self.assertRaises(InputError):
            verify(data, events)

    def test_unknown_issue_content_and_proven_mismatch(self):
        data, events = example("issue-update")
        issue = events[0]["payload"]["issue"]
        issue["title"] += " "
        self.assertEqual(verify(data, events).verdict, "UNKNOWN")
        data["provider_context"]["titles"][issue["title"]] = "other-version"
        del data["provider_context"]["links"][0]["previous_revision"]
        report = verify(data, events)
        self.assertEqual(report.verdict, "FAIL")
        self.assertIn("EFFECT_MISMATCH", report.reason_codes)
        self.assertIn("PARTIAL_EFFECT_PARAMS", report.reason_codes)

    def test_conflicting_unmapped_issue_content_cannot_collapse(self):
        data, events = example("issue-update")
        data["provider_context"]["bodies"] = {}
        events.append(deepcopy(events[0]))
        events[1]["payload"]["issue"]["body"] = "different"
        with self.assertRaises(InputError) as err:
            read(data, events)
        self.assertEqual(err.exception.code, "CONFLICTING_EVENT")
        links = data["provider_context"]["links"]
        links.append({**links[0], "event_id": "additional"})
        events[1]["delivery_id"] = "additional"
        with self.assertRaises(InputError) as err:
            read(data, events)
        self.assertEqual(err.exception.code, "CONFLICTING_EFFECT")

    def test_malformed_context_and_ambiguous_mapping(self):
        data, events = example("issue-update")
        link = data["provider_context"]["links"][0]
        for context in (
            None, {"links": None}, {"links": [link, link]}, {"links": [False]},
            {"links": [{"event_id": "e"}]}, {"links": [{**link, "other": "field"}]},
            {"links": [{**link, "mutation_id": 1}]}, {"bodies": {"a": "x", "b": "x"}},
            {"titles": {"a": ""}}, {"titles": []}, {"effects_final": True},
        ):
            with self.subTest(context=context), self.assertRaises(InputError):
                read({**data, "provider_context": context}, events)

    def test_reject_bad_provider_window_and_profile(self):
        data, events = example("ses")
        with self.assertRaises(InputError):
            read(data, [None])
        with self.assertRaises(InputError):
            read({**data, "policy": "external.yaml"}, events)
        with self.assertRaises(InputError):
            read({**data, "policy": {**data["policy"], "profile": "refund.v1"}}, [])
        data["scope"]["provider"] = "github"
        with self.assertRaises(InputError):
            read(data, events)
        data["scope"]["provider"] = "aws.ses"
        events[1]["mail"]["timestamp"] = data["scope"]["end"]
        with self.assertRaises(InputError):
            read(data, events)
