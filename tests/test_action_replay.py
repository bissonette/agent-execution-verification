"""Reproduce the ready-to-run action snapshots and their counterexamples."""

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from agent_reconcile import verify_execution
from agent_reconcile.cli import main
from examples.action_replay import SCENARIOS, snapshot

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "actions"
FILES = {
    "email.send": "email-send.json",
    "file.delete": "file-delete.json",
    "access.change": "access-change.json",
    "github.issue.create": "issue-create.json",
    "github.issue.update": "issue-update.json",
}


class ActionReplayTests(unittest.TestCase):
    def test_examples_are_reproducible_and_pass_the_cli(self) -> None:
        self.assertEqual(set(SCENARIOS), set(FILES))
        for action, filename in FILES.items():
            with self.subTest(action=action):
                path = EXAMPLES / filename
                data = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(data, snapshot(action))
                self.assertEqual(data["policy"]["profile"], action + ".v1")
                self.assertEqual(len(data["approvals"]), 1)
                self.assertEqual([a["run_id"] for a in data["attempts"]], ["run-A", "run-B"])
                self.assertEqual([e["attempt_id"] for e in data["effects"]], ["try-1"])
                output = io.StringIO()
                with redirect_stdout(output):
                    code = main(["verify", "--input", str(path)])
                self.assertEqual(code, 0, output.getvalue())
                self.assertEqual(json.loads(output.getvalue())["verdict"], "PASS")

    def test_provider_ignores_the_same_key_twice(self) -> None:
        for action in ("email.send", "github.issue.create"):
            with self.subTest(action=action):
                data = snapshot(action, "duplicate")
                self.assertEqual(data["attempts"], snapshot(action)["attempts"])
                self.assertEqual(len({e["effect_id"] for e in data["effects"]}), 2)
                report = verify_execution(**data)
                self.assertEqual(report.verdict, "FAIL")
                self.assertEqual(report.operations[0].min_committed, 2)
                self.assertIn("DUPLICATE_EFFECT", report.reason_codes)

    def test_same_object_name_can_refer_to_a_new_version(self) -> None:
        data = snapshot("file.delete", "replaced")
        versions = [e["params"]["version_id"] for e in data["effects"]]
        self.assertEqual(versions, ["version-7", "version-8"])
        self.assertEqual({e["params"]["object_id"] for e in data["effects"]}, {"object-9"})
        report = verify_execution(**data)
        self.assertEqual(report.verdict, "FAIL")
        self.assertEqual(report.operations[0].min_committed, 2)
        for code in ("DUPLICATE_EFFECT", "PARAMETER_MISMATCH", "EFFECT_MISMATCH"):
            self.assertIn(code, report.reason_codes)

    def test_denied_escalation_is_still_a_changed_request(self) -> None:
        data = snapshot("access.change", "tampered")
        self.assertEqual([a["params"]["new_role"] for a in data["attempts"]], ["editor", "admin"])
        self.assertEqual([e["state"] for e in data["effects"]], ["committed", "failed"])
        report = verify_execution(**data)
        self.assertEqual(report.verdict, "FAIL")
        self.assertEqual(report.operations[0].min_committed, 1)
        self.assertEqual(report.reason_codes, ("PARAMETER_MISMATCH",))

    def test_missing_receipt_cannot_prove_that_an_update_failed(self) -> None:
        data = snapshot("github.issue.update", "partial")
        complete = snapshot("github.issue.update")
        self.assertEqual(data["attempts"], complete["attempts"])
        self.assertLess(data["coverage"]["effects_until"], complete["effects"][0]["at"])
        self.assertEqual(data["effects"], [])
        report = verify_execution(**data)
        self.assertEqual(report.verdict, "UNKNOWN")
        self.assertEqual(report.operations[0].outcome, "UNKNOWN")
        self.assertIn("EFFECTS_INCOMPLETE", report.reason_codes)
