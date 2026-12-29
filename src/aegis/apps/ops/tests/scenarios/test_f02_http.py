"""Offline HTTP contract tests for the F02 investigation and trace endpoints."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from fastapi.testclient import TestClient

from aegis.apps.ops import api, repository
from aegis.apps.ops.domain import (
    ConnectionPoolSnapshot, OrderRequestWindow, ConnectionPoolWaitWindow,
)
from aegis.apps.ops.log_analysis.recent_log_reader import RecentLogReader
from aegis.apps.ops.metrics import OrderIncidentMetricsReader
from aegis.apps.ops.persistence.database import connect
from aegis.apps.ops.service import AgentSkillConfigurationError
from aegis.harness.model_client import (
    FinalDiagnosis, ModelClient, ModelInsufficientBalanceError,
    ModelUnavailableError, ToolCall,
)


class F02HttpTest(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(
            patch.object(repository, "DB_PATH", Path(directory) / "f02_http.sqlite3")
        )
        self.metrics = Mock(spec=OrderIncidentMetricsReader)
        self.log_reader = Mock(spec=RecentLogReader)
        self.model = Mock(spec=ModelClient)
        self.enterContext(patch.object(api, "metrics_reader", self.metrics))
        self.enterContext(patch.dict(api.app.dependency_overrides, {
            api.get_order_model_client: lambda: self.model,
            api.get_order_log_reader: lambda: self.log_reader,
        }))
        self.client = self.enterContext(TestClient(api.app))

        now = datetime.now(timezone.utc)
        start = now - timedelta(seconds=55)
        self.metrics.get_connection_pool_snapshot.return_value = ConnectionPoolSnapshot(
            sampled_at=now, capacity=4, active=0, reserved=4, available=0,
        )
        self.metrics.get_order_request_window.return_value = OrderRequestWindow(
            started_at=start, ended_at=now, success_count=0,
            pool_exhausted_count=3, other_error_count=0,
        )
        self.metrics.get_connection_pool_wait_window.return_value = ConnectionPoolWaitWindow(
            started_at=start, ended_at=now, acquired_count=0,
            acquired_wait_seconds=0.0, timeout_count=3, timeout_wait_seconds=0.603,
        )
        self.log_reader.analyze_service_logs.return_value = {
            "service": "order-api", "source_type": "live_snapshot",
            "started_at": start.isoformat(), "ended_at": now.isoformat(),
            "total_lines": 9, "level_counts": {"WARNING": 3, "ERROR": 6},
            "event_counts": {
                "pool_wait_timeout": 3, "connection_pool_exhausted": 3,
                "request_failed": 3,
            },
        }

    def _register(self, service="order-api"):
        response = self.client.post("/incidents", json={
            "affected_service": service, "summary": "Test investigation",
        })
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["incident_id"]

    def _path(self, incident_id):
        return f"/incidents/{incident_id}/workflows/order-agent"

    def _prepare_model(self, *, log_fails=False, suggested_action=None):
        names = (
            ("pool-1", "read_connection_pool"),
            ("requests-1", "read_order_requests"),
            ("wait-1", "read_pool_wait"),
            ("logs-1", "analyze_service_logs"),
        )
        ids = tuple(call_id for call_id, _ in names)
        if log_fails:
            self.log_reader.analyze_service_logs.side_effect = RuntimeError("Sandbox unavailable")
            ids = ids[:-1]
        self.model.decide.side_effect = [
            *(ToolCall(call_id=call_id, name=name, arguments={"service": "order-api"})
              for call_id, name in names),
            FinalDiagnosis(summary="Investigation completed",
                           evidence_call_ids=ids, suggested_action=suggested_action),
        ]

    def _read_saved(self, incident_id, response):
        self.assertEqual(response.status_code, 200, response.text)
        trace = response.json()
        self.assertEqual(trace["incident_id"], incident_id)
        query = self.client.get(f'{self._path(incident_id)}/{trace["agent_run_id"]}')
        self.assertEqual(query.status_code, 200, query.text)
        self.assertEqual(query.json(), trace)
        return trace

    def _stored_count(self):
        with closing(connect()) as conn:
            return conn.execute("SELECT COUNT(*) FROM order_agent_run").fetchone()[0]

    def test_confirmed_investigation_and_saved_trace(self):
        incident = self._register()
        self._prepare_model()
        trace = self._read_saved(incident, self.client.post(self._path(incident)))
        self.assertEqual(trace["status"], "completed")
        self.assertTrue(trace["confirmed"])
        self.assertEqual(trace["validated_skill_ids"], ["f02"])
        self.assertEqual(trace["verified_diagnosis"]["reserved_slots"], 4)
        self.assertEqual(trace["verified_diagnosis"]["pool_exhausted_count"], 3)
        self.assertEqual(len(trace["tool_calls"]), 4)
        self.assertEqual(len(trace["tool_results"]), 4)
        self.assertIsNone(trace["diagnosis"]["suggested_action"])
        self.assertTrue(all(item["error"] is None for item in trace["tool_results"]))
        self.assertEqual(self.model.decide.call_count, 5)
        self.assertEqual(self._stored_count(), 1)

    def test_missing_logs_are_unconfirmed_but_saved(self):
        incident = self._register()
        self._prepare_model(log_fails=True)
        trace = self._read_saved(incident, self.client.post(self._path(incident)))
        self.assertEqual(trace["status"], "completed")
        self.assertFalse(trace["confirmed"])
        self.assertIsNone(trace["verified_diagnosis"])
        self.assertEqual(trace["tool_results"][-1]["error"]["code"], "tool_failed")
        self.assertEqual(self._stored_count(), 1)

    def test_disallowed_action_is_not_confirmed(self):
        incident = self._register()
        self._prepare_model(suggested_action="resume_worker")
        trace = self._read_saved(incident, self.client.post(self._path(incident)))
        self.assertFalse(trace["confirmed"])
        self.assertIsNone(trace["verified_diagnosis"])
        self.assertEqual(trace["diagnosis"]["suggested_action"], "resume_worker")
        self.assertEqual(repository.list_incident_recovery_plans(UUID(incident)), [])

    def test_repeated_investigations_and_cross_incident_lookup(self):
        incident = self._register()
        other = self._register()
        self._prepare_model()
        first = self._read_saved(incident, self.client.post(self._path(incident)))
        self._prepare_model(log_fails=True)
        second = self._read_saved(incident, self.client.post(self._path(incident)))
        self.assertNotEqual(first["agent_run_id"], second["agent_run_id"])
        self.assertTrue(first["confirmed"])
        self.assertFalse(second["confirmed"])
        self.assertEqual(self.client.get(
            f'{self._path(incident)}/{first["agent_run_id"]}'
        ).json(), first)
        self.assertEqual(self.client.get(
            f'{self._path(other)}/{first["agent_run_id"]}'
        ).status_code, 404)
        self.assertEqual(self.client.get(
            f"{self._path(incident)}/{uuid4()}"
        ).status_code, 404)
        self.assertEqual(self._stored_count(), 2)
        self.assertEqual(self.model.decide.call_count, 10)

    def test_unknown_incident_rejected_before_model_call(self):
        response = self.client.post(self._path(uuid4()))
        self.assertEqual(response.status_code, 404)
        self.model.decide.assert_not_called()
        self.assertEqual(self._stored_count(), 0)

    def test_wrong_service_rejected_before_model_call(self):
        response = self.client.post(self._path(self._register("inventory-worker")))
        self.assertEqual(response.status_code, 409)
        self.model.decide.assert_not_called()
        self.assertEqual(self._stored_count(), 0)

    def test_model_unavailable_and_insufficient_balance(self):
        incident = self._register()
        for exc, expected in (
            (ModelUnavailableError("simulated unavailable"), "Order diagnosis model is unavailable"),
            (ModelInsufficientBalanceError("simulated balance"), "Order diagnosis model has insufficient balance"),
        ):
            with self.subTest(error=type(exc).__name__):
                self.model.decide.side_effect = exc
                response = self.client.post(self._path(incident))
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()["detail"], expected)
        self.assertEqual(self._stored_count(), 0)

    def test_invalid_skill_returns_503(self):
        incident = self._register()
        with patch(
            "aegis.apps.ops.application.diagnosis_service._validate_order_skill",
            side_effect=AgentSkillConfigurationError("simulated skill error"),
        ):
            response = self.client.post(self._path(incident))
        self.assertEqual(response.status_code, 503)
        self.model.decide.assert_not_called()
        self.assertEqual(self._stored_count(), 0)

    def test_duplicate_tool_call_is_not_confirmed_and_is_saved(self):
        incident = self._register()
        call = ToolCall(call_id="pool-1", name="read_connection_pool",
                        arguments={"service": "order-api"})
        self.model.decide.side_effect = [call, call]
        trace = self._read_saved(incident, self.client.post(self._path(incident)))
        self.assertEqual(trace["status"], "duplicate_call_id")
        self.assertFalse(trace["confirmed"])
        self.assertIsNone(trace["diagnosis"])
        self.assertEqual(len(trace["tool_calls"]), 1)
        self.assertEqual(len(trace["tool_results"]), 1)

    def test_invalid_uuid_returns_422(self):
        self.assertEqual(self.client.post(self._path("not-a-uuid")).status_code, 422)
        self.model.decide.assert_not_called()
        self.assertEqual(self._stored_count(), 0)
