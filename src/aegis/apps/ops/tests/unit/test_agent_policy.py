from dataclasses import replace
from unittest import TestCase
from uuid import uuid4

from aegis.apps.ops.agent.policy import approve_resume_proposal
from aegis.apps.ops.domain import Incident
from aegis.harness.model_client import FinalDiagnosis, ToolCall, ToolError, ToolResult
from aegis.harness.runtime import AgentLoopResult


class AgentPolicyTest(TestCase):
    def setUp(self):
        self.incident = Incident(
            incident_id=uuid4(),
            affected_service="inventory-worker",
            summary="Inventory tasks are accumulating",
        )
        self.run = AgentLoopResult(
            status="completed",
            diagnosis=FinalDiagnosis(
                summary="Model suggests resuming consumption.",
                evidence_call_ids=("backlog-1", "pause-1"),
                suggested_action="resume_worker",
            ),
            tool_calls=(
                ToolCall(
                    call_id="backlog-1",
                    name="read_pending_tasks",
                    arguments={"service": "inventory-worker"},
                ),
                ToolCall(
                    call_id="pause-1",
                    name="read_consumption_paused",
                    arguments={"service": "inventory-worker"},
                ),
            ),
            tool_results=(
                ToolResult(call_id="backlog-1", output=6),
                ToolResult(call_id="pause-1", output=True),
            ),
        )

    def test_accepts_cited_evidence_for_paused_worker_with_backlog(self):
        verified = approve_resume_proposal(self.incident, self.run)

        self.assertIsNotNone(verified)
        self.assertEqual(verified.incident_id, self.incident.incident_id)
        self.assertEqual(verified.pending_tasks, 6)
        self.assertTrue(verified.recommend_resume)

    def test_rejects_unsupported_recovery_proposals(self):
        backlog, pause = self.run.tool_results
        backlog_call, pause_call = self.run.tool_calls
        diagnosis = self.run.diagnosis

        cases = {
            "fabricated_id": replace(
                self.run,
                diagnosis=replace(
                    diagnosis, evidence_call_ids=("fake-id", "pause-1")
                ),
            ),
            "missing_metric": replace(
                self.run,
                tool_results=(
                    ToolResult(
                        call_id="backlog-1",
                        error=ToolError("tool_failed", "Metric unavailable"),
                    ),
                    pause,
                ),
            ),
            "worker_not_paused": replace(
                self.run, tool_results=(backlog, replace(pause, output=False))
            ),
            "zero_backlog": replace(
                self.run, tool_results=(replace(backlog, output=0), pause)
            ),
            "different_service": replace(
                self.run,
                tool_calls=(
                    backlog_call.model_copy(update={"arguments": {"service": "order-api"}}),
                    pause_call,
                ),
            ),
        }
        for case, run in cases.items():
            with self.subTest(case=case):
                self.assertIsNone(approve_resume_proposal(self.incident, run))
