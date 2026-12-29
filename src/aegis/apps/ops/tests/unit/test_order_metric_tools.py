import json

from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import Mock
from uuid import uuid4

from aegis.apps.ops.agent.tools import (
    build_order_incident_tool_registry,
)
from aegis.apps.ops.domain import (
    Incident,
    ConnectionPoolSnapshot,
    OrderRequestWindow,
    ConnectionPoolWaitWindow,
)
from aegis.apps.ops.metrics import OrderIncidentMetricsReader
from aegis.harness.model_client import ToolCall


class OrderMetricToolsTest(TestCase):

    def setUp(self):
        self.incident = Incident(
            incident_id=uuid4(),
            affected_service="order-api",
            summary="Database connection pool exhausted",
        )

        self.metrics = Mock(spec=OrderIncidentMetricsReader)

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
                success_count=2,
                pool_exhausted_count=1,
                other_error_count=1,
            )
        )

        self.metrics.get_connection_pool_wait_window.return_value = (
            ConnectionPoolWaitWindow(
                started_at=start,
                ended_at=now,
                acquired_count=3,
                acquired_wait_seconds=0.003,
                timeout_count=1,
                timeout_wait_seconds=0.201,
            )
        )

        self.registry = build_order_incident_tool_registry(
            self.incident,
            self.metrics,
        )

    def call_tool(self, name, arguments):
        return self.registry.execute_model_call(
            ToolCall(
                call_id=f"test-{name}",
                name=name,
                arguments=arguments,
            )
        )

    def test_registered_tools(self):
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
            },
        )

    def test_tool_outputs(self):
        cases = [
            ("read_connection_pool", "available", 0),
            ("read_order_requests", "pool_exhausted_ratio", 0.25),
            ("read_pool_wait", "timeout_count", 1),
        ]

        for name, field, expected in cases:
            with self.subTest(tool=name):
                result = self.call_tool(
                    name,
                    {"service": "order-api"},
                )

                self.assertIsNone(result.error)
                self.assertEqual(result.output[field], expected)

                json.dumps(result.output, allow_nan=False)

    def test_reject_out_of_scope_service(self):
        for tool in self.registry.model_tools():
            result = self.call_tool(
                tool.name,
                {"service": "inventory-worker"},
            )

            self.assertEqual(result.error.code, "out_of_scope")
            self.assertIsNone(result.output)

        self.assertEqual(self.metrics.mock_calls, [])

    def test_reject_extra_arguments(self):
        result = self.call_tool(
            "read_connection_pool",
            {
                "service": "order-api",
                "reserved_slots": 0,
            },
        )

        self.assertEqual(result.error.code, "invalid_arguments")
        self.assertEqual(self.metrics.mock_calls, [])

    def test_unsupported_service_has_no_tools(self):
        incident = Incident(
            incident_id=uuid4(),
            affected_service="inventory-worker",
            summary="Inventory backlog",
        )

        registry = build_order_incident_tool_registry(
            incident,
            self.metrics,
        )

        self.assertEqual(registry.model_tools(), ())

    def test_metric_reader_failure(self):
        self.metrics.get_order_request_window.side_effect = (
            LookupError("Request metrics unavailable")
        )

        result = self.call_tool(
            "read_order_requests",
            {"service": "order-api"},
        )

        self.assertIsNone(result.output)
        self.assertEqual(result.error.code, "tool_failed")
