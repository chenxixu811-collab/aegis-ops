"""Integration coverage for F02 trace storage using isolated SQLite databases."""

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from aegis.apps.ops import repository
from aegis.apps.ops.domain import Incident, OrderPoolDiagnosis
from aegis.harness.model_client import FinalDiagnosis, ToolCall, ToolError, ToolResult
from aegis.harness.runtime import AgentLoopResult


class OrderAgentPersistenceTest(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(
            patch.object(repository, "DB_PATH", Path(directory) / "ops.sqlite3")
        )
        repository.init_db()
        self.incident = Incident(uuid4(), "order-api", "Pool exhausted")
        repository.save_incident(self.incident)
        self.run_id = uuid4()
        self.now = datetime.now(timezone.utc)
        window = {
            "service": "order-api",
            "started_at": (self.now - timedelta(seconds=55)).isoformat(),
            "ended_at": self.now.isoformat(),
        }
        tools = (
            ("pool-1", "read_connection_pool", {
                "service": "order-api", "capacity": 4, "active": 0,
                "reserved": 4, "available": 0, "sampled_at": self.now.isoformat(),
            }),
            ("requests-1", "read_order_requests", {
                **window, "pool_exhausted_count": 3,
            }),
            ("wait-1", "read_pool_wait", {
                **window, "timeout_count": 3, "mean_timeout_wait_seconds": 0.201,
            }),
            ("logs-1", "analyze_service_logs", {
                **window, "source_type": "live_snapshot",
                "event_counts": {"connection_pool_exhausted": 3, "pool_wait_timeout": 3},
            }),
        )
        ids = tuple(call_id for call_id, _, _ in tools)
        self.run = AgentLoopResult(
            status="completed",
            diagnosis=FinalDiagnosis(
                summary="Connection pool exhausted", evidence_call_ids=ids,
            ),
            tool_calls=tuple(
                ToolCall(call_id=call_id, name=name, arguments={"service": "order-api"})
                for call_id, name, _ in tools
            ),
            tool_results=tuple(
                ToolResult(call_id=call_id, output=output)
                for call_id, _, output in tools
            ),
        )
        self.verified = OrderPoolDiagnosis(
            incident_id=self.incident.incident_id,
            affected_service="order-api",
            capacity=4,
            reserved_slots=4,
            pool_exhausted_count=3,
            timeout_count=3,
            mean_timeout_wait_seconds=0.201,
            log_exhausted_count=3,
            evidence_call_ids=ids,
            verified_at=self.now,
        )

    def _save(self, run, verified=None, *, run_id=None):
        repository.save_order_agent_run(
            self.incident.incident_id,
            run,
            agent_run_id=self.run_id if run_id is None else run_id,
            validated_skill_ids=("f02",),
            verified_diagnosis=verified,
        )

    def _find(self):
        return repository.find_order_agent_trace(
            self.incident.incident_id, self.run_id,
        )

    def test_confirmed_trace_round_trip(self):
        self._save(self.run, self.verified)
        # Reinitialization must not destroy stored records.
        repository.init_db()
        trace = self._find()
        self.assertIsNotNone(trace)
        self.assertEqual(trace["incident_id"], str(self.incident.incident_id))
        self.assertEqual(trace["agent_run_id"], str(self.run_id))
        self.assertEqual(trace["status"], "completed")
        self.assertTrue(trace["confirmed"])
        self.assertEqual(trace["validated_skill_ids"], ["f02"])
        self.assertEqual(trace["diagnosis"]["evidence_call_ids"],
                         list(self.verified.evidence_call_ids))
        self.assertIsNone(trace["diagnosis"]["suggested_action"])
        self.assertEqual(trace["verified_diagnosis"]["incident_id"],
                         str(self.incident.incident_id))
        self.assertEqual(trace["verified_diagnosis"]["verified_at"], self.now.isoformat())
        self.assertEqual(trace["verified_diagnosis"]["reserved_slots"], 4)
        self.assertEqual(trace["tool_calls"],
                         [call.model_dump(mode="json") for call in self.run.tool_calls])
        self.assertEqual([item["output"] for item in trace["tool_results"]],
                         [item.output for item in self.run.tool_results])
        self.assertIsNotNone(datetime.fromisoformat(trace["recorded_at"]).tzinfo)
        self.assertIsNone(repository.find_backlog_agent_trace(
            self.incident.incident_id, self.run_id,
        ))
        self.assertEqual(repository.list_incident_recovery_plans(
            self.incident.incident_id,
        ), [])

    def test_unconfirmed_keeps_raw_diagnosis(self):
        self._save(self.run)
        trace = self._find()
        self.assertEqual(trace["status"], "completed")
        self.assertFalse(trace["confirmed"])
        self.assertIsNone(trace["verified_diagnosis"])
        self.assertIsNotNone(trace["diagnosis"])

    def test_failed_tool_result_round_trip(self):
        call = self.run.tool_calls[-1]
        run = AgentLoopResult(
            status="completed",
            diagnosis=FinalDiagnosis(summary="Evidence unavailable"),
            tool_calls=(call,),
            tool_results=(ToolResult(
                call_id=call.call_id,
                error=ToolError(code="tool_failed", message="Tool execution failed"),
            ),),
        )
        self._save(run)
        trace = self._find()
        self.assertFalse(trace["confirmed"])
        self.assertIsNone(trace["tool_results"][0]["output"])
        self.assertEqual(trace["tool_results"][0]["error"], {
            "code": "tool_failed", "message": "Tool execution failed",
        })

    def test_unfinished_diagnosis_keeps_budget_status_and_calls(self):
        run = AgentLoopResult(
            status="budget_exhausted",
            diagnosis=None,
            tool_calls=self.run.tool_calls[:2],
            tool_results=self.run.tool_results[:2],
        )
        self._save(run)
        trace = self._find()
        self.assertEqual(trace["status"], "budget_exhausted")
        self.assertFalse(trace["confirmed"])
        self.assertIsNone(trace["diagnosis"])
        self.assertEqual(len(trace["tool_calls"]), 2)
        self.assertEqual(len(trace["tool_results"]), 2)

    def test_duplicate_run_id_cannot_overwrite_original_trace(self):
        self._save(self.run, self.verified)
        original = self._find()
        with self.assertRaises(sqlite3.IntegrityError):
            self._save(AgentLoopResult("budget_exhausted", None, ()))
        self.assertEqual(self._find(), original)

    def test_trace_lookup_is_scoped_by_incident_and_run(self):
        self._save(self.run)
        other = Incident(uuid4(), "order-api", "Different incident")
        repository.save_incident(other)
        self.assertIsNone(repository.find_order_agent_trace(
            other.incident_id, self.run_id,
        ))
        self.assertIsNone(repository.find_order_agent_trace(
            self.incident.incident_id, uuid4(),
        ))
        second_run_id = uuid4()
        self._save(self.run, self.verified, run_id=second_run_id)
        self.assertFalse(self._find()["confirmed"])
        self.assertTrue(repository.find_order_agent_trace(
            self.incident.incident_id, second_run_id,
        )["confirmed"])
