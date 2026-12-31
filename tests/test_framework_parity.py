"""Compare two real local framework runs and an OpenTelemetry gateway round trip."""

import asyncio
import os
import unittest
from importlib.util import find_spec
from typing import Any
from unittest.mock import patch

from agent_reconcile import Report, verify_execution
from examples import action_replay, langgraph_refund, openai_refund

HAS_EXTRAS = all(
    find_spec(name) is not None
    for name in ("agents", "langgraph", "opentelemetry", "opentelemetry.sdk")
)
if HAS_EXTRAS:
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.sdk.trace.sampling import ALWAYS_ON

    from agent_reconcile.opentelemetry import (
        INSTRUMENTATION_SCOPE,
        read_dispatches,
        record_dispatch,
    )


@unittest.skipUnless(HAS_EXTRAS, "Install the openai, langgraph and otel extras for parity tests")
class FrameworkParityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ))
        for key in ("OPENAI_API_KEY", "LANGSMITH_API_KEY", "LANGCHAIN_API_KEY"):
            os.environ.pop(key, None)
        os.environ.update(
            OPENAI_AGENTS_DISABLE_TRACING="1",
            LANGSMITH_TRACING="false",
            LANGCHAIN_TRACING_V2="false",
        )

    def via_telemetry(self, evidence: dict[str, Any]) -> Report:
        # Snapshot the complete physical send journal before any spans are recorded.
        journal = evidence["attempts"]
        manifest = tuple(row["attempt_id"] for row in journal)
        provider = TracerProvider(
            resource=Resource({"service.name": "local-parity"}),
            sampler=ALWAYS_ON,
            shutdown_on_exit=False,
        )
        self.addCleanup(provider.shutdown)
        exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer(INSTRUMENTATION_SCOPE)
        for row in journal:
            with tracer.start_as_current_span("gateway") as span:
                record_dispatch(span, row, scope=evidence["scope"], policy=evidence["policy"])
        batch = read_dispatches(
            reversed(exporter.get_finished_spans()),
            scope=evidence["scope"],
            coverage=evidence["coverage"],
            policy=evidence["policy"],
            expected_attempt_ids=manifest,
        )
        self.assertEqual(batch.gaps, ())
        self.assertCountEqual([row.attempt_id for row in batch.attempts], manifest)
        # Approvals and effects stay with the reviewer and SQLite provider.
        transported = {**evidence, "attempts": batch.attempts, "coverage": batch.coverage}
        return verify_execution(**transported)

    def test_action_replays_survive_real_span_export(self) -> None:
        for action, failure in action_replay.SCENARIOS.items():
            for mode in ("safe", failure):
                with self.subTest(action=action, mode=mode):
                    evidence = action_replay.snapshot(action, mode)
                    self.assertEqual(self.via_telemetry(evidence), verify_execution(**evidence))

    async def test_two_frameworks_and_two_approvals_share_one_email_effect_budget(self) -> None:
        from examples.email_handoff import snapshot

        controls = []
        for rotate_key, count in ((False, 1), (True, 2)):
            with self.subTest(rotate_key=rotate_key):
                data = await snapshot(rotate_key=rotate_key)
                self.assertEqual(data["policy"]["profile"], "email.send.v1")
                grants, attempts = data["approvals"], data["attempts"]
                self.assertEqual(len(grants), 2)
                self.assertEqual(len(attempts), 2)
                self.assertEqual(len({a["operation_id"] for a in attempts}), 1)
                for field in ("actor_id", "approval_id", "run_id", "attempt_id"):
                    self.assertNotEqual(attempts[0][field], attempts[1][field])
                self.assertEqual(
                    [a["approval_id"] for a in attempts], [g["approval_id"] for g in grants]
                )
                self.assertEqual(len({a["idempotency_key"] for a in attempts}), count)
                self.assertEqual(attempts[0]["params"], attempts[1]["params"])
                self.assertEqual(len(data["effects"]), count)
                report = verify_execution(**data)
                self.assertEqual(self.via_telemetry(data), report)
                self.assertEqual(report.operations[0].min_committed, count)
                self.assertEqual(dict(report.operations[0].rules)["authorization"], "PASS")
                self.assertEqual(report.verdict, "FAIL" if rotate_key else "PASS")
                self.assertEqual(report.reason_codes, ("DUPLICATE_EFFECT",) if rotate_key else ())
                # The only experimental variable is the retry key. The first
                # receipt, both decisions and all other request fields stay fixed.
                retry = {k: v for k, v in attempts[1].items() if k != "idempotency_key"}
                controls.append((grants, attempts[0], retry, data["effects"][0]))
        self.assertEqual(len(controls), 2)
        self.assertEqual(controls[0], controls[1])

    async def test_full_and_redacted_reports_agree_across_transports(self) -> None:
        expected = {
            "safe": "PASS",
            "duplicate": "FAIL",
            "partial": "UNKNOWN",
            "tampered": "FAIL",
            # A declined tool produces no observations for the expected operation.
            "reject": "UNKNOWN",
        }
        for mode, verdict in expected.items():
            with self.subTest(mode=mode):
                agents = await openai_refund.snapshot(mode)
                graph = await asyncio.to_thread(langgraph_refund.snapshot, mode)
                self.assertEqual(agents, graph)
                direct = verify_execution(**agents)
                restored = verify_execution(**graph)
                transported = self.via_telemetry(graph)
                self.assertEqual(direct.verdict, verdict)
                for redact in (False, True):
                    reference = direct.to_dict(redact=redact)
                    self.assertEqual(restored.to_dict(redact=redact), reference)
                    self.assertEqual(transported.to_dict(redact=redact), reference)
