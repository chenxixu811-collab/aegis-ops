"""HTTP contract for unified investigations with real routing and SQLite."""

from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient

from aegis.apps.ops import api, repository
from aegis.apps.ops.agent.multi_agent.roles import F04_METRICS_AGENT
from aegis.apps.ops.application import dispatcher_service, investigation_service, routing_service
from aegis.apps.ops.application.diagnosis_service import OrderInvestigationResult
from aegis.apps.ops.application.errors import AgentMetricsUnavailableError, AgentSkillConfigurationError
from aegis.apps.ops.domain import ConnectionPoolSnapshot, Incident, OrderConfigWindow, OrderPoolDiagnosis, RecoveryPlan
from aegis.apps.ops.metrics import InvestigationMetricsReader
from aegis.apps.ops.persistence.database import connect
from aegis.harness.model_client import FinalDiagnosis, ModelInsufficientBalanceError, ModelUnavailableError
from aegis.harness.runtime import AgentLoopResult


class RoutedInvestigationHttpTest(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(repository, "DB_PATH", directory / "http.sqlite3"))
        self.enterContext(patch.dict(api.app.dependency_overrides, {}, clear=True))
        self.now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
        for module in (routing_service, investigation_service):
            clock = self.enterContext(patch.object(module, "datetime", wraps=datetime))
            clock.now.return_value = self.now
        self.metrics = Mock(spec=InvestigationMetricsReader)
        self.pool = ConnectionPoolSnapshot(self.now - timedelta(seconds=2), 4, 0, 4, 0)
        self.config = OrderConfigWindow(
            self.now - timedelta(seconds=55), self.now, 2, True, 0, 0,
            self.now - timedelta(seconds=35),
        )
        self.metrics.get_connection_pool_snapshot.return_value = self.pool
        self.metrics.get_order_config_window.return_value = self.config
        self.enterContext(patch.object(api, "metrics_reader", self.metrics))

        # Exercise the actual aggregate FastAPI dependency by default.
        self.providers = {
            name: self.enterContext(patch.object(api, name))
            for name in (
                "get_backlog_model_client", "get_order_model_client",
                "get_f04_multi_agent_model_factory", "get_order_config_reader",
                "get_order_log_reader",
            )
        }
        self.backlog = self.enterContext(patch.object(dispatcher_service, "run_backlog_agent"))
        self.order_agent = self.enterContext(patch.object(dispatcher_service, "investigate_order_incident"))
        self.f04 = self.enterContext(patch.object(dispatcher_service, "investigate_f04_multi_agent"))
        self.loop_result = AgentLoopResult("completed", FinalDiagnosis("Current evidence examined"), ())
        self.client = self.enterContext(TestClient(api.app))
        self.order = self.create_incident("order-api")
        self.worker = self.create_incident("inventory-worker")

    def create_incident(self, service):
        incident = Incident(uuid4(), service, "Investigate service")
        repository.save_incident(incident)
        return incident

    @staticmethod
    def url(incident_id, investigation_id=None):
        base = f"/incidents/{incident_id}/investigations"
        return base if investigation_id is None else f"{base}/{investigation_id}"

    def post(self, incident=None):
        return self.client.post(self.url((incident or self.order).incident_id))

    def successful(self, incident=None):
        response = self.post(incident)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["incident_id"], str((incident or self.order).incident_id))
        UUID(body["investigation_id"])
        self.assertIsNotNone(body["finished_at"])
        self.assertIsNone(body["failure_type"])
        return body

    def healthy_pool(self):
        self.metrics.get_connection_pool_snapshot.return_value = replace(self.pool, reserved=0, available=4)

    def invalid_config(self):
        self.metrics.get_order_config_window.return_value = replace(
            self.config, dispatch_config_valid=False, config_error_count=8, current_version_error_count=7,
        )

    def assert_unused(self, *active):
        for name, provider in self.providers.items():
            if name not in active:
                provider.assert_not_called()

    def assert_no_agents(self):
        for agent in (self.backlog, self.order_agent, self.f04):
            agent.assert_not_called()

    def audit_count(self):
        with closing(connect()) as conn:
            return conn.execute("SELECT COUNT(*) FROM routed_investigation").fetchone()[0]

    def replay(self, body):
        response = self.client.get(self.url(body["incident_id"], body["investigation_id"]))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), body)

    def order_result(self, *, confirmed=False, status="completed"):
        run_id = uuid4()
        verified = None
        if confirmed:
            verified = OrderPoolDiagnosis(
                self.order.incident_id, "order-api", 4, 4, 5, 5, 0.21, 5, ("c1",), self.now,
            )
        self.order_agent.return_value = OrderInvestigationResult(
            self.order.incident_id, run_id, replace(self.loop_result, status=status), ("f02",), verified,
        )
        return run_id

    def assert_failed_response(self, response, status, failure_type):
        self.assertEqual(response.status_code, status, response.text)
        detail = response.json()["detail"]
        self.assertEqual(set(detail), {"code", "investigation_id"})
        self.assertEqual(detail["code"], "investigation_failed")
        investigation_id = UUID(detail["investigation_id"])
        replay = self.client.get(self.url(self.order.incident_id, investigation_id))
        self.assertEqual(replay.status_code, 200, replay.text)
        body = replay.json()
        self.assertEqual(body["status"], "failed")
        self.assertEqual(body["failure_type"], failure_type)
        self.assertIsNone(body["confirmed"])
        self.assertIsNone(body["run_id"])
        self.assertIsNone(body["recovery_plan_id"])
        self.assertFalse(body["dispatched"])
        self.assertIsNotNone(body["finished_at"])
        for output in (response.text, replay.text):
            self.assertNotIn("private upstream detail", output)
        return body

    def test_backlog_http_retains_run_and_pending_plan_without_other_resources(self):
        plan = RecoveryPlan(uuid4(), self.worker.incident_id, "inventory-worker", "resume_worker", "Backlog fault")
        self.backlog.return_value = self.loop_result, plan
        body = self.successful(self.worker)
        self.assertEqual(body["route"]["target"], "backlog_agent")
        self.assertEqual(body["route"]["candidates"], ["f01", "f03"])
        self.assertEqual(body["status"], "completed")
        self.assertTrue(body["confirmed"])
        self.assertTrue(body["dispatched"])
        self.assertEqual(body["recovery_plan_id"], str(plan.plan_id))
        self.assertEqual(body["run_id"], str(self.backlog.call_args.kwargs["agent_run_id"]))
        self.providers["get_backlog_model_client"].assert_called_once_with()
        self.assert_unused("get_backlog_model_client")
        self.metrics.assert_not_called()
        self.assertEqual(self.metrics.mock_calls, [])
        self.order_agent.assert_not_called()
        self.f04.assert_not_called()
        self.replay(body)

    def test_f02_http_confirmed_and_nested_route_snapshot(self):
        run_id = self.order_result(confirmed=True)
        body = self.successful()
        route = body["route"]
        self.assertEqual(route["target"], "order_pool_agent")
        self.assertEqual(route["candidates"], ["f02"])
        self.assertEqual(route["pool_snapshot"]["reserved"], 4)
        self.assertEqual(route["pool_snapshot"]["available"], 0)
        self.assertTrue(route["config_window"]["dispatch_config_valid"])
        self.assertEqual(body["run_id"], str(run_id))
        self.assertEqual(body["status"], "completed")
        self.assertTrue(body["confirmed"])
        self.assertTrue(body["dispatched"])
        self.assertIsNone(body["recovery_plan_id"])
        self.providers["get_order_model_client"].assert_called_once_with()
        self.providers["get_order_log_reader"].assert_called_once_with()
        self.assert_unused("get_order_model_client", "get_order_log_reader")
        self.backlog.assert_not_called()
        self.f04.assert_not_called()
        self.replay(body)

    def test_f02_unconfirmed_and_budget_exhausted_are_valid_http_results(self):
        for status in ("completed", "budget_exhausted"):
            with self.subTest(status=status):
                run_id = self.order_result(status=status)
                body = self.successful()
                self.assertEqual(body["run_id"], str(run_id))
                self.assertEqual(body["status"], status)
                self.assertFalse(body["confirmed"])
                self.assertTrue(body["dispatched"])
                self.replay(body)
        self.assertEqual(self.audit_count(), 2)

    def test_f04_default_role_factory_is_lazy_and_passes_role(self):
        self.healthy_pool()
        self.invalid_config()
        run_id = uuid4()
        role_factory_provider = self.providers["get_f04_multi_agent_model_factory"]
        role_factory = role_factory_provider.return_value

        def coordinate(incident_id, metrics, config, logs, *, model_factory):
            role_factory_provider.assert_not_called()
            self.assertIs(config, self.providers["get_order_config_reader"].return_value)
            self.assertIs(logs, self.providers["get_order_log_reader"].return_value)
            self.assertIs(model_factory(F04_METRICS_AGENT.role), role_factory.return_value)
            role_factory_provider.assert_called_once_with()
            role_factory.assert_called_once_with(F04_METRICS_AGENT.role)
            return {
                "incident_id": str(incident_id), "coordinator_run_id": str(run_id),
                "status": "completed", "confirmed": True,
            }

        self.f04.side_effect = coordinate
        body = self.successful()
        self.assertEqual(body["route"]["target"], "order_config_multi_agent")
        self.assertEqual(body["route"]["candidates"], ["f04"])
        self.assertEqual(body["run_id"], str(run_id))
        self.assertTrue(body["confirmed"])
        self.assertIsNone(body["recovery_plan_id"])
        self.assert_unused("get_f04_multi_agent_model_factory", "get_order_config_reader", "get_order_log_reader")
        self.backlog.assert_not_called()
        self.order_agent.assert_not_called()
        self.replay(body)

    def test_f04_partial_and_failed_coordinator_results_remain_queryable(self):
        self.healthy_pool()
        self.invalid_config()
        for state in ("partial", "failed"):
            with self.subTest(state=state):
                run_id = uuid4()
                self.f04.return_value = {
                    "incident_id": str(self.order.incident_id), "coordinator_run_id": str(run_id),
                    "status": state, "confirmed": False,
                }
                body = self.successful()
                self.assertEqual(body["status"], state)
                self.assertFalse(body["confirmed"])
                self.assertTrue(body["dispatched"])
                self.assertEqual(body["run_id"], str(run_id))
                self.replay(body)
        self.assert_unused("get_order_config_reader", "get_order_log_reader")

    def test_healthy_manual_review_creates_no_resources(self):
        self.healthy_pool()
        body = self.successful()
        self.assertEqual(body["status"], "manual_review")
        self.assertEqual(body["route"]["reason"], "no_matching_signal")
        self.assertFalse(body["dispatched"])
        self.assertIsNone(body["confirmed"])
        self.assertIsNone(body["run_id"])
        self.assertIsNone(body["recovery_plan_id"])
        self.assert_unused()
        self.assert_no_agents()
        self.replay(body)

    def test_conflicting_signals_require_manual_review(self):
        self.invalid_config()
        body = self.successful()
        self.assertEqual(body["status"], "manual_review")
        self.assertEqual(body["route"]["reason"], "multiple_fault_signals")
        self.assertEqual(body["route"]["candidates"], ["f02", "f04"])
        self.assert_unused()
        self.assert_no_agents()

    def test_metrics_unavailable_returns_manual_review_without_private_details(self):
        self.metrics.get_connection_pool_snapshot.side_effect = TimeoutError("private upstream detail")
        body = self.successful()
        self.assertEqual(body["status"], "manual_review")
        self.assertEqual(body["route"]["reason"], "observations_unavailable")
        self.assertEqual(body["route"]["failed_observation"], "pool_snapshot")
        self.assertNotIn("private upstream detail", str(body))
        self.metrics.get_order_config_window.assert_not_called()
        self.assert_unused()
        self.assert_no_agents()
        self.replay(body)

    def test_unsupported_service_returns_manual_review(self):
        incident = self.create_incident("unknown-service")
        body = self.successful(incident)
        self.assertEqual(body["route"]["reason"], "unsupported_service")
        self.assertEqual(body["status"], "manual_review")
        self.assertEqual(self.metrics.mock_calls, [])
        self.assert_unused()
        self.assert_no_agents()

    def test_missing_incident_returns_404_without_audit_or_resource_creation(self):
        response = self.client.post(self.url(uuid4()))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "Incident not found")
        self.assertEqual(self.audit_count(), 0)
        self.assertEqual(self.metrics.mock_calls, [])
        self.assert_unused()
        self.assert_no_agents()

    def test_invalid_uuid_path_returns_422(self):
        response = self.client.post(self.url("invalid-uuid"))
        self.assertEqual(response.status_code, 422)
        response = self.client.get(self.url(self.order.incident_id, "invalid-uuid"))
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.audit_count(), 0)
        self.assert_unused()
        self.assert_no_agents()

    def test_get_replay_does_not_resolve_factory_or_read_metrics(self):
        self.order_result()
        body = self.successful()
        for mock in (self.metrics, self.backlog, self.order_agent, self.f04, *self.providers.values()):
            mock.reset_mock()
        dependency = Mock(side_effect=AssertionError("GET must not initialize investigation dependencies"))
        with patch.dict(api.app.dependency_overrides, {api.get_investigation_factories: dependency}):
            repository.init_db()
            self.replay(body)
        dependency.assert_not_called()
        self.assertEqual(self.metrics.mock_calls, [])
        self.assert_unused()
        self.assert_no_agents()

    def test_get_is_scoped_and_does_not_create_missing_records(self):
        self.healthy_pool()
        body = self.successful()
        investigation_id = body["investigation_id"]
        for incident_id, candidate in (
            (self.worker.incident_id, investigation_id),
            (uuid4(), investigation_id),
            (self.order.incident_id, uuid4()),
        ):
            with self.subTest(incident_id=incident_id, investigation_id=candidate):
                response = self.client.get(self.url(incident_id, candidate))
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.json()["detail"], "Investigation not found")
        self.assertEqual(self.audit_count(), 1)
        self.assert_unused()
        self.assert_no_agents()

    def test_get_exposes_in_progress_record_without_dispatching(self):
        route = routing_service.route_incident(self.order.incident_id, self.metrics)
        investigation_id = uuid4()
        repository.begin_routed_investigation(investigation_id, route)
        self.metrics.reset_mock()
        response = self.client.get(self.url(self.order.incident_id, investigation_id))
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["status"], "in_progress")
        self.assertIsNone(body["finished_at"])
        self.assertIsNone(body["run_id"])
        self.assertFalse(body["dispatched"])
        self.assertEqual(self.metrics.mock_calls, [])
        self.assert_unused()
        self.assert_no_agents()

    def test_each_post_creates_distinct_investigation(self):
        self.healthy_pool()
        first, second = self.successful(), self.successful()
        self.assertNotEqual(first["investigation_id"], second["investigation_id"])
        self.assertEqual(self.audit_count(), 2)
        self.replay(first)
        self.replay(second)

    def test_known_dependency_failures_return_503_with_audit_id(self):
        for error in (
            ModelUnavailableError("private upstream detail"),
            ModelInsufficientBalanceError("private upstream detail"),
            AgentMetricsUnavailableError("private upstream detail"),
            AgentSkillConfigurationError("private upstream detail"),
        ):
            with self.subTest(error=type(error).__name__):
                self.providers["get_order_model_client"].side_effect = error
                self.assert_failed_response(self.post(), 503, type(error).__name__)
        self.assertEqual(self.audit_count(), 4)
        self.assert_unused("get_order_model_client")
        self.assert_no_agents()

    def test_log_reader_http_503_is_sanitized_and_audited(self):
        self.providers["get_order_log_reader"].side_effect = HTTPException(
            status_code=503, detail="private upstream detail",
        )
        self.assert_failed_response(self.post(), 503, "HTTPException")
        self.assert_unused("get_order_model_client", "get_order_log_reader")
        self.assert_no_agents()

    def test_unexpected_failure_returns_500_with_audit_id(self):
        self.order_agent.side_effect = RuntimeError("private upstream detail")
        self.assert_failed_response(self.post(), 500, "RuntimeError")
        self.assert_unused("get_order_model_client", "get_order_log_reader")
        self.backlog.assert_not_called()
        self.f04.assert_not_called()

    def test_aggregate_dependency_can_be_overridden_without_default_providers(self):
        model_factory, log_factory = Mock(), Mock()
        run_id = self.order_result()
        overridden = api.InvestigationFactories(
            backlog_model_factory=Mock(),
            order_model_factory=model_factory,
            f04_model_factory=Mock(),
            config_reader_factory=Mock(),
            log_reader_factory=log_factory,
        )
        with patch.dict(api.app.dependency_overrides, {api.get_investigation_factories: lambda: overridden}):
            body = self.successful()
        self.assertEqual(body["run_id"], str(run_id))
        model_factory.assert_called_once_with()
        log_factory.assert_called_once_with()
        self.order_agent.assert_called_once_with(
            self.order.incident_id, model_factory.return_value, self.metrics, log_factory.return_value,
        )
        self.assert_unused()
        overridden.backlog_model_factory.assert_not_called()
        overridden.f04_model_factory.assert_not_called()
        overridden.config_reader_factory.assert_not_called()

    def test_openapi_exposes_both_routes_without_request_body(self):
        response = self.client.get("/openapi.json")
        self.assertEqual(response.status_code, 200, response.text)
        paths = response.json()["paths"]
        base = "/incidents/{incident_id}/investigations"
        self.assertIn("post", paths[base])
        self.assertNotIn("requestBody", paths[base]["post"])
        self.assertIn("get", paths[base + "/{investigation_id}"])
        self.assert_unused()
        self.assert_no_agents()
