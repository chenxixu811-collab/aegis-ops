"""Read-only configuration history evidence and service-scope checks."""

import json
from datetime import datetime, timezone
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from aegis.apps.ops.adapters.order_config import OrderConfigReader
from aegis.apps.ops.agent.tools import register_order_config_history_tool
from aegis.apps.ops.domain import Incident
from aegis.harness.model_client import ToolCall
from aegis.harness.tools import ToolRegistry


class OrderConfigHistoryToolTest(TestCase):
    def setUp(self):
        self.reader = OrderConfigReader("http://127.0.0.1:8002")
        self.registry = ToolRegistry()
        register_order_config_history_tool(
            self.registry, Incident(uuid4(), "order-api", "F04"), self.reader,
        )
        now = datetime.now(timezone.utc).isoformat()
        self.history = [
            {"version": 1, "dispatch_target": "inventory-worker", "changed_at": now},
            {"version": 2, "dispatch_target": "unavailable-worker", "changed_at": now},
        ]

    def _call(self, service="order-api"):
        return self.registry.execute_model_call(
            ToolCall(call_id="config-1", name="read_order_config_history", arguments={"service": service})
        )

    def test_read_history(self):
        with patch("aegis.apps.ops.adapters.order_config.urlopen",
                   return_value=BytesIO(json.dumps(self.history).encode())) as read:
            result = self._call()
        read.assert_called_once_with("http://127.0.0.1:8002/simulation/config/history", timeout=3)
        self.assertIsNone(result.error)
        self.assertEqual(result.output["current_version"], 2)
        self.assertEqual(len(result.output["history"]), 2)

    def test_scope_rejects_other_service(self):
        with patch("aegis.apps.ops.adapters.order_config.urlopen") as read:
            self.assertEqual(self._call("inventory-worker").error.code, "out_of_scope")
        read.assert_not_called()

    def test_empty_and_discontinuous_history_rejected(self):
        for payload in ([], [dict(self.history[0], version=2)]):
            with self.subTest(payload=payload):
                with patch("aegis.apps.ops.adapters.order_config.urlopen",
                           return_value=BytesIO(json.dumps(payload).encode())):
                    self.assertEqual(self._call().error.code, "tool_failed")

    def test_oversized_response_rejected(self):
        with patch("aegis.apps.ops.adapters.order_config.urlopen",
                   return_value=BytesIO(b"x" * 65537)):
            self.assertEqual(self._call().error.code, "tool_failed")

    def test_not_registered_for_worker(self):
        registry = ToolRegistry()
        register_order_config_history_tool(
            registry, Incident(uuid4(), "inventory-worker", "F04"), self.reader,
        )
        self.assertEqual(registry.model_tools(), ())
