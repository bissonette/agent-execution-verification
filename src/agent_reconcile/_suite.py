"""Summarize independent CI snapshots without exposing local paths or raw identifiers."""

import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Any

# The first non-empty group sets the process exit code.
_EXIT_CODES = {"ERROR": 3, "FAIL": 1, "UNKNOWN": 2, "PASS": 0}


@dataclass(frozen=True, slots=True)
class Case:
    name: str
    profile: str
    verdict: str
    reason_codes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Suite:
    cases: tuple[Case, ...]

    @classmethod
    def from_reports(cls, reports: Iterable[dict[str, Any]]) -> "Suite":
        cases = tuple(
            Case(
                f"case-{i:04d}",
                report.get("policy", {}).get("profile", "invalid"),
                report["verdict"],
                tuple(report["reason_codes"]),
            )
            for i, report in enumerate(reports, 1)
        )
        if not cases:
            # Replace any stale green JUnit report even if a fixture glob ran empty.
            cases = (Case("suite", "invalid", "ERROR", ("EMPTY_SUITE",)),)
        return cls(cases)

    @property
    def verdict(self) -> str:
        present = {case.verdict for case in self.cases}
        return next(key for key in _EXIT_CODES if key in present)

    @property
    def exit_code(self) -> int:
        return _EXIT_CODES[self.verdict]

    def summary(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "exit_code": self.exit_code,
            "counts": {
                key: sum(case.verdict == key for case in self.cases) for key in _EXIT_CODES
            },
            "cases": [asdict(case) for case in self.cases],
        }

    def junit(self) -> str:
        # UNKNOWN is a failed assertion in CI. A skipped case could clear a gate.
        root = ET.Element(
            "testsuite",
            name="agent-reconcile",
            tests=str(len(self.cases)),
            failures=str(sum(case.verdict in ("FAIL", "UNKNOWN") for case in self.cases)),
            errors=str(sum(case.verdict == "ERROR" for case in self.cases)),
            skipped="0",
        )
        for case in self.cases:
            node = ET.SubElement(root, "testcase", classname=case.profile, name=case.name)
            if case.verdict != "PASS":
                kind = "error" if case.verdict == "ERROR" else "failure"
                detail = ET.SubElement(node, kind, type=case.verdict, message=case.verdict)
                detail.text = ", ".join(case.reason_codes)
        return ET.tostring(root, encoding="unicode", xml_declaration=True) + "\n"
