from unittest import TestCase
from unittest.mock import Mock
from uuid import uuid4

from aegis.apps.ops.adapters.order_config import OrderConfigReader
from aegis.apps.ops.agent.tools import (
    ServiceMetricArguments, build_order_config_tool_registry,
)
from aegis.apps.ops.application.errors import AgentSkillConfigurationError
from aegis.apps.ops.application.skill_service import _validate_order_config_skill
from aegis.apps.ops.domain import Incident
from aegis.apps.ops.log_analysis.recent_log_reader import RecentLogReader
from aegis.apps.ops.metrics import OrderConfigMetricsReader


class F04SkillTest(TestCase):
    def setUp(self):
        self.incident = Incident(uuid4(), "order-api", "F04")
        self.metrics = Mock(spec=OrderConfigMetricsReader)
        self.config = Mock(spec=OrderConfigReader)
        self.log_reader = Mock(spec=RecentLogReader)

    def test_exact_read_only_tool_set(self):
        registry = build_order_config_tool_registry(
            self.incident, self.metrics, self.config, log_reader=self.log_reader,
        )
        self.assertEqual(_validate_order_config_skill(self.incident, registry), ("f04",))
        self.assertEqual(len(registry.model_tools()), 4)

    def test_reject_missing_required_tool(self):
        registry = build_order_config_tool_registry(self.incident, self.metrics, self.config)
        with self.assertRaises(AgentSkillConfigurationError):
            _validate_order_config_skill(self.incident, registry)

    def test_reject_extra_tool(self):
        registry = build_order_config_tool_registry(
            self.incident, self.metrics, self.config, log_reader=self.log_reader,
        )
        registry.register_read_only(
            "unexpected_tool", lambda service: None,
            description="Unexpected tool", parameters=ServiceMetricArguments,
            scoped_arguments={"service": "order-api"},
        )
        with self.assertRaises(AgentSkillConfigurationError):
            _validate_order_config_skill(self.incident, registry)

    def test_no_tools_for_worker(self):
        incident = Incident(uuid4(), "inventory-worker", "F04")
        registry = build_order_config_tool_registry(
            incident, self.metrics, self.config, log_reader=self.log_reader,
        )
        self.assertEqual(registry.model_tools(), ())
        with self.assertRaises(AgentSkillConfigurationError):
            _validate_order_config_skill(incident, registry)
