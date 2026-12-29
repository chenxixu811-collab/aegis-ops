from unittest import TestCase
from unittest.mock import Mock
from uuid import uuid4

from aegis.apps.ops.agent.tools import (
    build_order_incident_tool_registry,
)

from aegis.apps.ops.domain import Incident
from aegis.apps.ops.metrics import OrderIncidentMetricsReader

from aegis.apps.ops.log_analysis.recent_log_reader import (
    RecentLogReader,
)

from aegis.apps.ops.log_analysis.log_reader import (
    LogAnalysisError,
)

from aegis.harness.model_client import ToolCall


class RecentLogToolTest(TestCase):

    def setUp(self):

        self.incident = Incident(
            incident_id=uuid4(),
            affected_service="order-api",
            summary="Database connection pool exhausted",
        )

        self.metrics = Mock(spec=OrderIncidentMetricsReader)
        self.log_reader = Mock(spec=RecentLogReader)

        self.registry = build_order_incident_tool_registry(
            self.incident,
            self.metrics,
            log_reader=self.log_reader,
        )

    def call_log_tool(self, arguments):

        return self.registry.execute_model_call(
            ToolCall(
                call_id="live-log-1",
                name="analyze_service_logs",
                arguments=arguments,
            )
        )

    def test_four_tools_registered(self):

        names = {
            tool.name
            for tool in self.registry.model_tools()
        }

        self.assertEqual(
            names,
            {
                "read_connection_pool",
                "read_order_requests",
                "read_pool_wait",
                "analyze_service_logs",
            },
        )

    def test_live_log_tool_execution(self):

        expected = {
            "service": "order-api",
            "source_type": "live_snapshot",
            "total_lines": 1,
            "level_counts": {"ERROR": 1},
            "event_counts": {
                "connection_pool_exhausted": 1,
            },
        }

        self.log_reader.analyze_service_logs.return_value = expected

        result = self.call_log_tool({
            "service": "order-api",
        })

        self.assertIsNone(result.error)
        self.assertEqual(result.output, expected)

        self.log_reader.analyze_service_logs.assert_called_once_with(
            service="order-api"
        )

    def test_reject_out_of_scope_service(self):

        result = self.call_log_tool({
            "service": "inventory-worker",
        })

        self.assertEqual(result.error.code, "out_of_scope")
        self.assertIsNone(result.output)

        self.log_reader.analyze_service_logs.assert_not_called()

    def test_reject_arbitrary_path(self):

        result = self.call_log_tool({
            "service": "order-api",
            "input_path": "private.jsonl",
        })

        self.assertEqual(result.error.code, "invalid_arguments")

        self.log_reader.analyze_service_logs.assert_not_called()

    def test_log_analysis_failure(self):

        self.log_reader.analyze_service_logs.side_effect = (
            LogAnalysisError("Sandbox analysis failed")
        )

        result = self.call_log_tool({
            "service": "order-api",
        })

        self.assertIsNone(result.output)
        self.assertEqual(result.error.code, "tool_failed")

    def test_unsupported_service_has_no_tools(self):

        incident = Incident(
            incident_id=uuid4(),
            affected_service="inventory-worker",
            summary="Worker backlog",
        )

        registry = build_order_incident_tool_registry(
            incident,
            self.metrics,
            log_reader=self.log_reader,
        )

        self.assertEqual(registry.model_tools(), ())
