from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from aegis.apps.ops import repository
from aegis.apps.ops.agent.policy import verify_order_pool_diagnosis
from aegis.apps.ops.domain import (
    Incident,
    ConnectionPoolSnapshot,
    OrderRequestWindow,
    ConnectionPoolWaitWindow,
)

from aegis.apps.ops.metrics import OrderIncidentMetricsReader

from aegis.apps.ops.log_analysis.recent_log_reader import (
    RecentLogReader,
)

from aegis.apps.ops.service import (
    AgentSkillConfigurationError,
    IncidentNotFoundError,
    investigate_order_incident,
    run_order_agent_diagnosis,
)

from aegis.harness.model_client import (
    ModelClient,
    ToolCall,
    FinalDiagnosis,
)


class F02AgentTest(TestCase):

    def setUp(self):

        self.incident = Incident(
            incident_id=uuid4(),
            affected_service="order-api",
            summary="Order requests are failing",
        )

        self.metrics = Mock(spec=OrderIncidentMetricsReader)
        self.log_reader = Mock(spec=RecentLogReader)
        self.model = Mock(spec=ModelClient)

        now = datetime.now(timezone.utc)
        start = now - timedelta(seconds=55)

        self.metrics.get_connection_pool_snapshot.return_value = (
            ConnectionPoolSnapshot(
                sampled_at=now,
                capacity=4,
                active=0,
                reserved=4,
                available=0,
            )
        )

        self.metrics.get_order_request_window.return_value = (
            OrderRequestWindow(
                started_at=start,
                ended_at=now,
                success_count=0,
                pool_exhausted_count=3,
                other_error_count=0,
            )
        )

        self.metrics.get_connection_pool_wait_window.return_value = (
            ConnectionPoolWaitWindow(
                started_at=start,
                ended_at=now,
                acquired_count=0,
                acquired_wait_seconds=0.0,
                timeout_count=3,
                timeout_wait_seconds=0.603,
            )
        )

        self.log_reader.analyze_service_logs.return_value = {
            "service": "order-api",
            "source_type": "live_snapshot",
            "started_at": start.isoformat(),
            "ended_at": now.isoformat(),
            "total_lines": 9,
            "level_counts": {
                "WARNING": 3,
                "ERROR": 6,
            },
            "event_counts": {
                "pool_wait_timeout": 3,
                "connection_pool_exhausted": 3,
                "request_failed": 3,
            },
        }

    def build_call(self, call_id, name):

        return ToolCall(
            call_id=call_id,
            name=name,
            arguments={"service": "order-api"},
        )

    def test_full_f02_diagnosis(self):

        diagnosis = FinalDiagnosis(
            summary="Database connection pool exhaustion confirmed.",
            evidence_call_ids=(
                "pool-1",
                "requests-1",
                "wait-1",
                "logs-1",
            ),
            suggested_action=None,
        )

        self.model.decide.side_effect = [
            self.build_call("pool-1", "read_connection_pool"),
            self.build_call("requests-1", "read_order_requests"),
            self.build_call("wait-1", "read_pool_wait"),
            self.build_call("logs-1", "analyze_service_logs"),
            diagnosis,
        ]

        run, skill_ids = run_order_agent_diagnosis(
            self.incident,
            self.model,
            self.metrics,
            self.log_reader,
        )

        self.assertEqual(run.status, "completed")
        self.assertEqual(skill_ids, ("f02",))
        self.assertEqual(run.diagnosis, diagnosis)

        self.assertEqual(len(run.tool_calls), 4)
        self.assertEqual(len(run.tool_results), 4)
        self.assertEqual(self.model.decide.call_count, 5)

        for result in run.tool_results:
            self.assertIsNone(result.error)

        self.assertEqual(
            {result.call_id for result in run.tool_results},
            set(diagnosis.evidence_call_ids),
        )

        requests = [
            call.args[0]
            for call in self.model.decide.call_args_list
        ]

        self.assertEqual(
            [len(request.tool_results) for request in requests],
            [0, 1, 2, 3, 4],
        )

        self.assertEqual(
            requests[-1].tool_results,
            run.tool_results,
        )

        verified = verify_order_pool_diagnosis(
            self.incident,
            run,
        )

        self.assertIsNotNone(verified)
        self.assertEqual(verified.capacity, 4)
        self.assertEqual(verified.reserved_slots, 4)
        self.assertEqual(verified.pool_exhausted_count, 3)
        self.assertEqual(verified.timeout_count, 3)
        self.assertEqual(verified.log_exhausted_count, 3)

    def test_log_failure_does_not_crash_agent(self):

        self.log_reader.analyze_service_logs.side_effect = (
            RuntimeError("Sandbox unavailable")
        )

        self.model.decide.side_effect = [
            self.build_call("logs-1", "analyze_service_logs"),
            FinalDiagnosis(
                summary="Log evidence unavailable.",
                evidence_call_ids=(),
                suggested_action=None,
            ),
        ]

        run, skill_ids = run_order_agent_diagnosis(
            self.incident,
            self.model,
            self.metrics,
            self.log_reader,
        )

        self.assertEqual(run.status, "completed")
        self.assertEqual(skill_ids, ("f02",))

        self.assertEqual(
            run.tool_results[0].error.code,
            "tool_failed",
        )

        self.assertIsNone(run.diagnosis.suggested_action)

        verified = verify_order_pool_diagnosis(
            self.incident,
            run,
        )

        self.assertIsNone(verified)

    def test_tool_budget_exhausted(self):

        self.model.decide.side_effect = [
            self.build_call("pool-1", "read_connection_pool"),
            self.build_call("requests-1", "read_order_requests"),
            self.build_call("wait-1", "read_pool_wait"),
        ]

        run, skill_ids = run_order_agent_diagnosis(
            self.incident,
            self.model,
            self.metrics,
            self.log_reader,
            max_model_turns=5,
            max_tool_calls=2,
        )

        self.assertEqual(run.status, "budget_exhausted")
        self.assertIsNone(run.diagnosis)

        self.assertEqual(len(run.tool_results), 2)
        self.assertEqual(len(run.tool_calls), 2)

        self.metrics.get_connection_pool_wait_window.assert_not_called()

        self.assertIsNone(
            verify_order_pool_diagnosis(self.incident, run)
        )

    def _prepare_investigation_database(self, *, register=True):
        """Use a real, isolated SQLite database for the application entry point."""
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(
            patch.object(repository, "DB_PATH", Path(directory) / "ops.sqlite3")
        )
        repository.init_db()
        if register:
            repository.save_incident(self.incident)

    def _prepare_full_investigation(self, *, suggested_action=None, missing_logs=False):
        calls = [
            self.build_call("pool-1", "read_connection_pool"),
            self.build_call("requests-1", "read_order_requests"),
            self.build_call("wait-1", "read_pool_wait"),
            self.build_call("logs-1", "analyze_service_logs"),
        ]
        evidence_ids = tuple(call.call_id for call in calls)
        if missing_logs:
            self.log_reader.analyze_service_logs.side_effect = RuntimeError(
                "Sandbox unavailable"
            )
            evidence_ids = evidence_ids[:-1]
        self.model.decide.side_effect = [
            *calls,
            FinalDiagnosis(
                summary="Pool exhaustion investigation",
                evidence_call_ids=evidence_ids,
                suggested_action=suggested_action,
            ),
        ]

    def _investigate(self, **kwargs):
        return investigate_order_incident(
            self.incident.incident_id,
            self.model,
            self.metrics,
            self.log_reader,
            **kwargs,
        )

    def _assert_saved_trace(self, result):
        trace = repository.find_order_agent_trace(
            result.incident_id, result.agent_run_id,
        )
        self.assertIsNotNone(trace)
        self.assertEqual(trace["incident_id"], str(result.incident_id))
        self.assertEqual(trace["agent_run_id"], str(result.agent_run_id))
        self.assertEqual(trace["status"], result.run.status)
        self.assertEqual(trace["confirmed"], result.confirmed)
        self.assertEqual(trace["validated_skill_ids"], list(result.validated_skill_ids))
        self.assertEqual(trace["tool_calls"], [
            call.model_dump(mode="json") for call in result.run.tool_calls
        ])
        self.assertEqual(trace["tool_results"], json.loads(json.dumps([
            asdict(item) for item in result.run.tool_results
        ])))
        raw = result.run.diagnosis
        self.assertEqual(trace["diagnosis"],
                         json.loads(json.dumps(asdict(raw))) if raw else None)
        verified = result.verified_diagnosis
        if verified is None:
            self.assertIsNone(trace["verified_diagnosis"])
        else:
            expected = asdict(verified)
            expected["incident_id"] = str(verified.incident_id)
            expected["verified_at"] = verified.verified_at.isoformat()
            self.assertEqual(trace["verified_diagnosis"],
                             json.loads(json.dumps(expected)))
        return trace

    def test_investigate_registered_incident(self):
        self._prepare_investigation_database()
        self._prepare_full_investigation()

        result = self._investigate()
        self._assert_saved_trace(result)

        self.assertTrue(result.confirmed)
        self.assertEqual(result.incident_id, self.incident.incident_id)
        self.assertEqual(result.run.status, "completed")
        self.assertEqual(result.validated_skill_ids, ("f02",))
        self.assertEqual(result.verified_diagnosis.reserved_slots, 4)
        self.assertEqual(result.verified_diagnosis.pool_exhausted_count, 3)
        self.assertEqual(len(result.run.tool_results), 4)
        self.assertIsNone(result.run.diagnosis.suggested_action)
        self.assertEqual(
            repository.list_incident_recovery_plans(self.incident.incident_id), []
        )

    def test_investigate_without_log_evidence_is_unconfirmed(self):
        self._prepare_investigation_database()
        self._prepare_full_investigation(missing_logs=True)

        result = self._investigate()
        self._assert_saved_trace(result)

        self.assertEqual(result.run.status, "completed")
        self.assertFalse(result.confirmed)
        self.assertIsNone(result.verified_diagnosis)
        self.assertEqual(result.run.tool_results[-1].error.code, "tool_failed")

    def test_investigate_rejects_recovery_action_even_with_valid_evidence(self):
        self._prepare_investigation_database()
        self._prepare_full_investigation(suggested_action="resume_worker")

        result = self._investigate()
        self._assert_saved_trace(result)

        self.assertEqual(result.run.status, "completed")
        self.assertEqual(len(result.run.tool_results), 4)
        self.assertTrue(all(item.error is None for item in result.run.tool_results))
        self.assertFalse(result.confirmed)
        self.assertIsNone(result.verified_diagnosis)
        self.assertEqual(
            repository.list_incident_recovery_plans(self.incident.incident_id), []
        )

    def test_investigate_unknown_incident(self):
        self._prepare_investigation_database(register=False)

        with self.assertRaises(IncidentNotFoundError):
            self._investigate()

        self.model.decide.assert_not_called()
        self.assertEqual(self.metrics.mock_calls, [])
        self.assertEqual(self.log_reader.mock_calls, [])

    def test_investigate_rejects_other_service(self):
        self.incident = Incident(
            incident_id=uuid4(),
            affected_service="inventory-worker",
            summary="Wrong service for F02",
        )
        self._prepare_investigation_database()

        with self.assertRaises(AgentSkillConfigurationError):
            self._investigate()

        self.model.decide.assert_not_called()
        self.assertEqual(self.metrics.mock_calls, [])
        self.assertEqual(self.log_reader.mock_calls, [])

    def test_investigate_budget_exhaustion_is_unconfirmed(self):
        self._prepare_investigation_database()
        self._prepare_full_investigation()

        result = self._investigate(max_tool_calls=2)
        self._assert_saved_trace(result)

        self.assertEqual(result.run.status, "budget_exhausted")
        self.assertFalse(result.confirmed)
        self.assertIsNone(result.verified_diagnosis)
        self.assertEqual(len(result.run.tool_results), 2)
        self.metrics.get_connection_pool_wait_window.assert_not_called()
        self.log_reader.analyze_service_logs.assert_not_called()

    def test_repeated_investigations_preserve_independent_traces(self):
        self._prepare_investigation_database()
        self._prepare_full_investigation()
        first = self._investigate()
        first_trace = self._assert_saved_trace(first)

        self._prepare_full_investigation(missing_logs=True)
        second = self._investigate()
        self._assert_saved_trace(second)

        self.assertNotEqual(first.agent_run_id, second.agent_run_id)
        self.assertTrue(first.confirmed)
        self.assertFalse(second.confirmed)
        self.assertEqual(repository.find_order_agent_trace(
            first.incident_id, first.agent_run_id,
        ), first_trace)

    def test_investigation_does_not_return_success_when_storage_fails(self):
        self._prepare_investigation_database()
        self._prepare_full_investigation()

        with patch(
            "aegis.apps.ops.application.diagnosis_service.save_order_agent_run",
            side_effect=sqlite3.OperationalError("Simulated storage failure"),
        ) as save:
            with self.assertRaises(sqlite3.OperationalError):
                self._investigate()

        save.assert_called_once()
        run_id = save.call_args.kwargs["agent_run_id"]
        self.assertIsNone(repository.find_order_agent_trace(
            self.incident.incident_id, run_id,
        ))
