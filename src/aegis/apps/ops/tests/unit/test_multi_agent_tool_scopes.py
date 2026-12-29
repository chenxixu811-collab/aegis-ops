"""Scoped read-only registry isolation for delegated F04 tasks."""

from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import Mock
from uuid import uuid4

from aegis.apps.ops.agent.multi_agent.roles import F04_CHANGE_AGENT, F04_METRICS_AGENT
from aegis.apps.ops.agent.multi_agent.tool_scopes import build_f04_sub_agent_registries
from aegis.apps.ops.agent.tools import ServiceMetricArguments, build_order_config_tool_registry
from aegis.apps.ops.domain import ConnectionPoolSnapshot, Incident, OrderConfigWindow
from aegis.harness.model_client import ToolCall


class MultiAgentToolScopeTest(TestCase):
    def setUp(self):
        self.incident = Incident(uuid4(), "order-api", "F04 configuration fault")
        self.metrics, self.config_reader, self.log_reader = Mock(), Mock(), Mock()
        now = datetime.now(timezone.utc)
        self.metrics.get_connection_pool_snapshot.return_value = ConnectionPoolSnapshot(now, 4, 0, 0, 4)
        self.metrics.get_order_config_window.return_value = OrderConfigWindow(
            now - timedelta(seconds=55), now, 2, False, 3, 3, now - timedelta(seconds=10),
        )
        self.config_reader.read_order_config_history.return_value = {"service": "order-api", "current_version": 2}
        self.log_reader.analyze_service_logs.return_value = {"service": "order-api", "event_counts": {"invalid_dispatch_target": 3}}
        self.parent = build_order_config_tool_registry(self.incident, self.metrics, self.config_reader, log_reader=self.log_reader)
        self.registries = build_f04_sub_agent_registries(self.incident, self.metrics, self.config_reader, self.log_reader)
        self.metric_registry = self.registries[F04_METRICS_AGENT.role]
        self.change_registry = self.registries[F04_CHANGE_AGENT.role]

    @staticmethod
    def names(registry):
        return {tool.name for tool in registry.model_tools()}

    @staticmethod
    def call(registry, name, service="order-api"):
        return registry.execute_model_call(ToolCall(call_id="test-1", name=name, arguments={"service": service}))

    def test_exact_non_overlapping_tool_sets(self):
        self.assertEqual(self.names(self.metric_registry), set(F04_METRICS_AGENT.allowed_tools))
        self.assertEqual(self.names(self.change_registry), set(F04_CHANGE_AGENT.allowed_tools))
        self.assertEqual(self.names(self.parent), self.names(self.metric_registry) | self.names(self.change_registry))
        self.assertIsNot(self.metric_registry, self.change_registry)

    def test_unauthorized_calls_do_not_reach_handlers(self):
        self.assertEqual(self.call(self.metric_registry, "analyze_service_logs").error.code, "tool_not_available")
        self.assertEqual(self.call(self.change_registry, "read_connection_pool").error.code, "tool_not_available")
        self.log_reader.analyze_service_logs.assert_not_called()
        self.metrics.get_connection_pool_snapshot.assert_not_called()
        with self.assertRaises(LookupError):
            self.metric_registry.invoke("analyze_service_logs", service="order-api")

    def test_cross_service_scope_preserved(self):
        result = self.call(self.change_registry, "read_order_config_history", "inventory-worker")
        self.assertEqual(result.error.code, "out_of_scope")
        self.config_reader.read_order_config_history.assert_not_called()

    def test_allowed_tools_execute_normally(self):
        for registry in self.registries.values():
            for name in self.names(registry):
                with self.subTest(name=name):
                    self.assertIsNone(self.call(registry, name).error)
        self.metrics.get_connection_pool_snapshot.assert_called_once_with("order-api")
        self.metrics.get_order_config_window.assert_called_once_with("order-api")
        self.config_reader.read_order_config_history.assert_called_once_with(service="order-api")
        self.log_reader.analyze_service_logs.assert_called_once_with(service="order-api")

    def test_reject_missing_duplicate_and_non_read_only_tools(self):
        self.parent.register("hidden_write", lambda: None)
        for names in ((), ("missing",), ("hidden_write",), ("read_connection_pool", "read_connection_pool")):
            with self.subTest(names=names), self.assertRaises(ValueError):
                self.parent.subset_read_only(names)
        self.assertEqual(len(self.parent.model_tools()), 4)

    def test_subset_registration_does_not_modify_parent_or_sibling(self):
        subset = self.parent.subset_read_only(("read_connection_pool",))
        subset.register_read_only("extra_read", lambda service: None, description="test",
                                  parameters=ServiceMetricArguments, scoped_arguments={"service": "order-api"})
        self.assertNotIn("extra_read", self.names(self.parent))
        self.assertNotIn("extra_read", self.names(self.change_registry))
        self.assertEqual(len(self.parent.model_tools()), 4)

    def test_unsupported_service_rejected(self):
        wrong = Incident(uuid4(), "inventory-worker", "Wrong service")
        with self.assertRaises(ValueError):
            build_f04_sub_agent_registries(wrong, self.metrics, self.config_reader, self.log_reader)
