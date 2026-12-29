from unittest import TestCase
from unittest.mock import Mock
from uuid import uuid4
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from aegis.apps.ops.log_analysis.log_reader import LogAnalysisError

from aegis.apps.ops import repository
from aegis.apps.ops.agent.tools import register_log_analysis_tool
from aegis.apps.ops.domain import Incident
from aegis.apps.ops.log_analysis.log_reader import FixtureLogReader
from aegis.harness.tools import ToolRegistry
from aegis.harness.model_client import (
    ToolCall,
    ModelClient,
    ModelRequest,
    FinalDiagnosis,
)
from aegis.harness.runtime import (
    AgentCheckpoint,
    run_agent_loop,
)

class LogAnalysisToolTest(TestCase):

    def setUp(self):
        self.incident = Incident(
            incident_id=uuid4(),
            affected_service="order-api",
            summary="Database connection pool exhausted",
        )

        self.log_reader = Mock(spec=FixtureLogReader)

        self.registry = ToolRegistry()

        register_log_analysis_tool(
            self.registry,
            self.incident,
            self.log_reader,
        )
        
        
    def test_execute_log_analysis_tool(self):
        expected = {
        "service": "order-api",
        "sample_id": "f02_pool_exhausted",
        "source_type": "fixture",
        "total_lines": 6,
    }
        self.log_reader.analyze_service_logs.return_value = expected

        call = ToolCall(
            call_id="log-1",
            name="analyze_service_logs",
            arguments={"service": "order-api"},
        )

        result = self.registry.execute_model_call(call)

        self.assertEqual(result.call_id, "log-1")
        self.assertIsNone(result.error)
        self.assertEqual(result.output, expected)

        self.log_reader.analyze_service_logs.assert_called_once_with(
            service="order-api"
        )
        
    def test_reject_out_of_scope_service(self):
        call = ToolCall(
            call_id="log-2",
            name="analyze_service_logs",
            arguments={"service": "inventory-worker"},
        )

        result = self.registry.execute_model_call(call)

        self.assertIsNotNone(result.error)
        self.assertEqual(result.error.code, "out_of_scope")

        self.log_reader.analyze_service_logs.assert_not_called()
        
    def test_tool_unavailable_for_unsupported_service(self):
        incident = Incident(
            incident_id=uuid4(),
            affected_service="inventory-worker",
            summary="Inventory backlog",
        )

        registry = ToolRegistry()

        register_log_analysis_tool(
            registry,
            incident,
            self.log_reader,
        )

        self.assertNotIn(
            "analyze_service_logs",
            {tool.name for tool in registry.model_tools()},
        )
        
    def test_agent_loop_uses_log_analysis_tool(self):
        expected = {
            "service": "order-api",
            "source_type": "fixture",
            "sample_id": "f02_pool_exhausted",
            "total_lines": 6,
            "level_counts": {
                "INFO": 2,
                "WARNING": 1,
                "ERROR": 3,
            },
            "event_counts": {
                "request_completed": 1,
                "connection_acquired": 1,
                "pool_wait_timeout": 1,
                "connection_pool_exhausted": 2,
                "request_failed": 1,
            },
        }

        self.log_reader.analyze_service_logs.return_value = expected

        model = Mock(spec=ModelClient)

        diagnosis = FinalDiagnosis(
            summary="The synthetic logs indicate connection pool exhaustion.",
            evidence_call_ids=("log-1",),
            suggested_action=None,
        )

        model.decide.side_effect = [
            ToolCall(
                call_id="log-1",
                name="analyze_service_logs",
                arguments={"service": "order-api"},
            ),
            diagnosis,
        ]

        request = ModelRequest(
            incident_summary=self.incident.summary,
            affected_service=self.incident.affected_service,
            tools=(),
        )

        result = run_agent_loop(
            model,
            self.registry,
            request,
            max_model_turns=2,
            max_tool_calls=1,
        )

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.diagnosis, diagnosis)
        self.assertEqual(model.decide.call_count, 2)

        requests = [
            call.args[0]
            for call in model.decide.call_args_list
        ]

        self.assertIn(
            "analyze_service_logs",
            {tool.name for tool in requests[0].tools},
        )

        self.assertEqual(requests[0].tool_results, ())
        self.assertEqual(requests[1].tool_results, result.tool_results)
        self.assertEqual(requests[1].tool_calls, result.tool_calls)
        self.assertEqual(result.tool_results[0].output, expected)
        self.assertIsNone(result.tool_results[0].error)

        self.log_reader.analyze_service_logs.assert_called_once_with(
            service="order-api"
        )
        
    def test_log_analysis_trace_persistence(self):
        directory = self.enterContext(TemporaryDirectory())

        self.enterContext(
            patch.object(
                repository,
                "DB_PATH",
                Path(directory) / "log_trace.sqlite3",
            )
        )

        repository.init_db()
        repository.save_incident(self.incident)

        agent_run_id = uuid4()

        expected = {
            "service": "order-api",
            "sample_id": "f02_pool_exhausted",
            "source_type": "fixture",
            "total_lines": 6,
        }

        self.log_reader.analyze_service_logs.return_value = expected

        model = Mock(spec=ModelClient)

        model.decide.side_effect = [
            ToolCall(
                call_id="log-1",
                name="analyze_service_logs",
                arguments={"service": "order-api"},
            ),
            FinalDiagnosis(
                summary="Synthetic logs indicate pool exhaustion.",
                evidence_call_ids=("log-1",),
                suggested_action=None,
            ),
        ]

        checkpoint = AgentCheckpoint(
            remaining_model_turns=2,
            remaining_tool_calls=1,
            tool_calls=(),
            tool_results=(),
        )

        repository.save_backlog_agent_checkpoint(
            self.incident.incident_id,
            agent_run_id,
            checkpoint,
        )

        def save_progress(progress: AgentCheckpoint) -> None:
            repository.save_backlog_agent_checkpoint(
                self.incident.incident_id,
                agent_run_id,
                progress,
            )

        request = ModelRequest(
            incident_summary=self.incident.summary,
            affected_service=self.incident.affected_service,
            tools=(),
        )

        result = run_agent_loop(
            model,
            self.registry,
            request,
            checkpoint=checkpoint,
            on_checkpoint=save_progress,
        )

        latest_checkpoint = repository.find_backlog_agent_checkpoint(
            self.incident.incident_id,
            agent_run_id,
        )

        self.assertIsNotNone(latest_checkpoint)

        repository.save_backlog_agent_run(
            self.incident.incident_id,
            result,
            agent_run_id=agent_run_id,
            checkpoint=latest_checkpoint,
            plan=None,
        )

        trace = repository.find_backlog_agent_trace(
            self.incident.incident_id,
            agent_run_id,
        )

        self.assertIsNotNone(trace)
        self.assertEqual(trace["status"], "completed")
        self.assertIsNone(trace["plan_id"])

        self.assertEqual(
            trace["tool_calls"][0]["name"],
            "analyze_service_logs",
        )

        self.assertEqual(
            trace["tool_results"][0]["output"],
            expected,
        )

        self.assertEqual(
            trace["diagnosis"]["evidence_call_ids"],
            ["log-1"],
        )

        self.assertIsNone(
            repository.find_backlog_agent_checkpoint(
                self.incident.incident_id,
                agent_run_id,
            )
        )
    def test_reject_arbitrary_file_path(self):
        call = ToolCall(
            call_id="log-path",
            name="analyze_service_logs",
            arguments={
                "service": "order-api",
                "input_path": "private.log",
            },
        )

        result = self.registry.execute_model_call(call)

        self.assertIsNotNone(result.error)
        self.assertEqual(result.error.code, "invalid_arguments")
        self.assertIsNone(result.output)

        self.log_reader.analyze_service_logs.assert_not_called()
        
    def test_log_analysis_failure(self):
        self.log_reader.analyze_service_logs.side_effect = (
            LogAnalysisError("Sandbox analysis failed: timeout")
        )

        call = ToolCall(
            call_id="log-failed",
            name="analyze_service_logs",
            arguments={"service": "order-api"},
        )

        result = self.registry.execute_model_call(call)

        self.assertEqual(result.call_id, "log-failed")
        self.assertIsNone(result.output)
        self.assertIsNotNone(result.error)
        self.assertEqual(result.error.code, "tool_failed")
