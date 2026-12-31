"""Exercise a real crash, recovery and replay of the exported snapshots in CI."""

import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, ClassVar

from agent_reconcile import verify_execution

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "refund_restart.py"
EXPECTED = {
    "safe": ("PASS", 0, ["ref-41"]),
    "duplicate": ("FAIL", 1, ["ref-41", "ref-42"]),
    "partial": ("UNKNOWN", 2, ["ref-41"]),
}


class RefundRestartTests(unittest.TestCase):
    directory: ClassVar[Path]
    snapshots: ClassVar[dict[str, dict[str, Any]]]
    summary: ClassVar[str]

    @classmethod
    def setUpClass(cls) -> None:
        output = TemporaryDirectory()
        cls.addClassCleanup(output.cleanup)
        cls.directory = Path(output.name) / "exported snapshots"
        result = subprocess.run(
            [sys.executable, str(EXAMPLE), "--output-dir", str(cls.directory)],
            text=True,
            capture_output=True,
            timeout=90,
            check=False,
        )
        if result.returncode:
            raise RuntimeError(f"Restart demo failed: {result.stderr}")
        cls.summary = result.stdout
        cls.snapshots = {
            mode: json.loads((cls.directory / f"{mode}.json").read_bytes()) for mode in EXPECTED
        }

    def test_only_ledger_evidence_changes(self) -> None:
        safe = self.snapshots["safe"]
        duplicate = self.snapshots["duplicate"]
        partial = self.snapshots["partial"]
        self.assertEqual(len(safe["approvals"]), 1)
        attempts = safe["attempts"]
        self.assertEqual([a["attempt_id"] for a in attempts], ["try-1", "try-2"])
        self.assertEqual([a["run_id"] for a in attempts], ["run-A", "run-B"])
        self.assertEqual({a["idempotency_key"] for a in attempts}, {"key-17"})
        for key in ("approvals", "attempts", "scope", "policy"):
            self.assertEqual(safe[key], duplicate[key])
            self.assertEqual(safe[key], partial[key])
        self.assertEqual(safe["effects"], duplicate["effects"][:1])
        self.assertEqual(partial["effects"], safe["effects"])
        self.assertEqual(safe["coverage"], duplicate["coverage"])
        self.assertFalse(partial["coverage"]["effects_final"])
        cutoff = partial["coverage"]["effects_until"]
        self.assertLess(partial["effects"][0]["at"], cutoff)
        self.assertLess(cutoff, attempts[1]["at"])

    def test_verdict_and_committed_refunds(self) -> None:
        for mode, (verdict, code, ids) in EXPECTED.items():
            with self.subTest(mode=mode):
                evidence = self.snapshots[mode]
                self.assertEqual([row["effect_id"] for row in evidence["effects"]], ids)
                report = verify_execution(**evidence)
                self.assertEqual(report.verdict, verdict)
                self.assertEqual(report.exit_code, code)
                self.assertIs(report.passed, verdict == "PASS")
                operation = report.to_dict()["operations"]["op-17"]
                self.assertEqual(operation["outcome"], "EXECUTED")
                self.assertEqual(operation["rules"]["idempotency"], verdict)
                self.assertEqual(operation["min_committed"], len(ids))
                self.assertEqual(operation["effect_ids"], ids)
                self.assertRegex(self.summary, rf"(?m)^{mode}\s+{verdict}\s")

    def test_cli_accepts_each_snapshot_with_its_inline_policy(self) -> None:
        for mode, (verdict, code, _) in EXPECTED.items():
            with self.subTest(mode=mode):
                path = self.directory / f"{mode}.json"
                result = subprocess.run(
                    [sys.executable, "-m", "agent_reconcile", "verify", "--input", str(path)],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(result.returncode, code, result.stderr or result.stdout)
                self.assertEqual(json.loads(result.stdout)["verdict"], verdict)
