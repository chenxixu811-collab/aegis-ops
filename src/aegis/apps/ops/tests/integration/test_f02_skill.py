from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from aegis.apps.ops.agent.tools import (
    build_order_incident_tool_registry,
)

from aegis.apps.ops.domain import Incident
from aegis.apps.ops.metrics import OrderIncidentMetricsReader

from aegis.apps.ops.log_analysis.recent_log_reader import (
    RecentLogReader,
)

from aegis.apps.ops.service import (
    _validate_order_skill,
    AgentSkillConfigurationError,
)

from aegis.harness.skills import SkillDefinition


class F02SkillTest(TestCase):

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

    def test_validate_f02_skill(self):

        validated = _validate_order_skill(
            self.incident,
            self.registry,
        )

        self.assertEqual(validated, ("f02",))

    def test_reject_missing_log_tool(self):

        registry = build_order_incident_tool_registry(
            self.incident,
            self.metrics,
        )

        with self.assertRaises(AgentSkillConfigurationError):
            _validate_order_skill(
                self.incident,
                registry,
            )

    def test_reject_unsupported_service(self):

        incident = Incident(
            incident_id=uuid4(),
            affected_service="inventory-worker",
            summary="Worker backlog",
        )

        with self.assertRaises(AgentSkillConfigurationError):
            _validate_order_skill(
                incident,
                self.registry,
            )

    def test_reject_wrong_skill_id(self):

        invalid_skill = SkillDefinition(
            skill_id="f99",
            service="order-api",
            required_tools=("read_connection_pool",),
        )

        with patch(
            "aegis.apps.ops.application.skill_service.load_skill",
            return_value=invalid_skill,
        ):
            with self.assertRaises(AgentSkillConfigurationError):
                _validate_order_skill(
                    self.incident,
                    self.registry,
                )

    def test_reject_wrong_skill_service(self):

        invalid_skill = SkillDefinition(
            skill_id="f02",
            service="inventory-worker",
            required_tools=("read_connection_pool",),
        )

        with patch(
            "aegis.apps.ops.application.skill_service.load_skill",
            return_value=invalid_skill,
        ):
            with self.assertRaises(AgentSkillConfigurationError):
                _validate_order_skill(
                    self.incident,
                    self.registry,
                )
