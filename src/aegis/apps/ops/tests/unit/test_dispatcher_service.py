"""Dispatch only the selected workflow and preserve its authoritative result."""

from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from aegis.apps.ops.application import dispatcher_service
from aegis.apps.ops.application.diagnosis_service import OrderInvestigationResult
from aegis.apps.ops.application.errors import IncidentNotFoundError
from aegis.apps.ops.domain import OrderPoolDiagnosis, RecoveryPlan
from aegis.apps.ops.domain.investigation import RoutedInvestigation
from aegis.apps.ops.domain.routing import IncidentRoute
from aegis.apps.ops.metrics import InvestigationMetricsReader
from aegis.harness.model_client import FinalDiagnosis, ModelUnavailableError
from aegis.harness.runtime import AgentLoopResult


class DispatcherServiceTest(TestCase):
    def setUp(self):
        self.incident_id = uuid4()
        self.now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
        self.metrics = Mock(spec=InvestigationMetricsReader)
        self.factories = {name: Mock(name=name) for name in (
            "backlog_model_factory", "order_model_factory", "f04_model_factory",
            "config_reader_factory", "log_reader_factory",
        )}
        self.router = self.enterContext(patch.object(dispatcher_service, "route_incident"))
        self.backlog = self.enterContext(patch.object(dispatcher_service, "run_backlog_agent"))
        self.order = self.enterContext(patch.object(dispatcher_service, "investigate_order_incident"))
        self.f04 = self.enterContext(patch.object(dispatcher_service, "investigate_f04_multi_agent"))
        self.loop_result = AgentLoopResult("completed", FinalDiagnosis("Examined current evidence"), ())
        self.plan = RecoveryPlan(uuid4(), self.incident_id, "inventory-worker", "resume_worker", "Verified fault")
        self.order_run_id = uuid4()
        self.coordinator_run_id = uuid4()
        self.verified = OrderPoolDiagnosis(self.incident_id, "order-api", 4, 4, 5, 5, 0.21, 5, ("c1",), self.now)

    def set_route(self, target):
        routes = {
            "backlog_agent": ("inventory-worker", ("f01", "f03"), "inventory_service"),
            "order_pool_agent": ("order-api", ("f02",), "pool_exhaustion_signal"),
            "order_config_multi_agent": ("order-api", ("f04",), "configuration_error_signal"),
            "manual_review": ("order-api", (), "no_matching_signal"),
        }
        service, candidates, reason = routes[target]
        route = IncidentRoute(self.incident_id, service, target, candidates, reason, self.now)
        self.router.return_value = route
        return route

    def dispatch(self):
        return dispatcher_service.dispatch_incident(self.incident_id, self.metrics, **self.factories)

    def assert_unused(self, *active):
        for key, factory in self.factories.items():
            if key not in active:
                factory.assert_not_called()

    def setup_order(self, verified=None, status="completed"):
        self.set_route("order_pool_agent")
        self.order.return_value = OrderInvestigationResult(
            self.incident_id, self.order_run_id, replace(self.loop_result, status=status), ("f02",), verified,
        )

    def setup_f04(self, status="completed", confirmed=True):
        self.set_route("order_config_multi_agent")
        self.f04.return_value = {
            "incident_id": str(self.incident_id), "coordinator_run_id": str(self.coordinator_run_id),
            "status": status, "confirmed": confirmed,
        }

    def test_manual_review_has_investigation_id_but_no_model_or_run(self):
        route = self.set_route("manual_review")
        result = self.dispatch()
        self.assertIsInstance(result, RoutedInvestigation)
        self.assertEqual(result.route, route)
        self.assertIsInstance(result.investigation_id, UUID)
        self.assertEqual(result.status, "manual_review")
        self.assertIsNone(result.run_id)
        self.assertIsNone(result.confirmed)
        self.assertIsNone(result.recovery_plan_id)
        self.assertFalse(result.dispatched)
        self.router.assert_called_once_with(self.incident_id, self.metrics)
        self.assert_unused()
        for service in (self.backlog, self.order, self.f04):
            service.assert_not_called()

    def test_backlog_agent_retains_generated_run_id_and_pending_plan(self):
        route = self.set_route("backlog_agent")
        self.backlog.return_value = self.loop_result, self.plan
        result = self.dispatch()
        self.assertEqual(result.route, route)
        self.assertEqual(result.status, "completed")
        self.assertTrue(result.confirmed)
        self.assertTrue(result.dispatched)
        self.assertEqual(result.recovery_plan_id, self.plan.plan_id)
        self.assertNotEqual(result.investigation_id, result.run_id)
        self.assertNotEqual(result.run_id, result.incident_id)
        factory = self.factories["backlog_model_factory"]
        factory.assert_called_once_with()
        self.backlog.assert_called_once_with(self.incident_id, factory.return_value, self.metrics, agent_run_id=result.run_id)
        self.assert_unused("backlog_model_factory")
        self.order.assert_not_called()
        self.f04.assert_not_called()
        self.assertEqual(self.plan.status, "pending_approval")

    def test_backlog_unconfirmed_or_budget_exhausted_does_not_create_plan(self):
        self.set_route("backlog_agent")
        for status in ("completed", "budget_exhausted", "duplicate_call_id"):
            with self.subTest(status=status):
                self.backlog.return_value = replace(self.loop_result, status=status), None
                result = self.dispatch()
                self.assertEqual(result.status, status)
                self.assertFalse(result.confirmed)
                self.assertTrue(result.dispatched)
                self.assertIsNone(result.recovery_plan_id)

    def test_order_uses_authoritative_confirmation_and_run_id(self):
        self.setup_order(verified=self.verified)
        result = self.dispatch()
        self.assertEqual(result.run_id, self.order_run_id)
        self.assertTrue(result.confirmed)
        self.assertEqual(result.status, "completed")
        self.assertIsNone(result.recovery_plan_id)
        model, log = self.factories["order_model_factory"], self.factories["log_reader_factory"]
        model.assert_called_once_with()
        log.assert_called_once_with()
        self.order.assert_called_once_with(self.incident_id, model.return_value, self.metrics, log.return_value)
        self.assert_unused("order_model_factory", "log_reader_factory")
        self.backlog.assert_not_called()
        self.f04.assert_not_called()

    def test_order_routes_are_not_automatically_confirmed(self):
        self.setup_order(verified=None)
        result = self.dispatch()
        self.assertEqual(result.status, "completed")
        self.assertFalse(result.confirmed)
        self.assertIsNone(result.recovery_plan_id)
        self.setup_order(verified=None, status="budget_exhausted")
        exhausted = self.dispatch()
        self.assertEqual(exhausted.status, "budget_exhausted")
        self.assertFalse(exhausted.confirmed)

    def test_f04_uses_coordinator_id_and_lazy_role_factory(self):
        self.setup_f04()
        result = self.dispatch()
        self.assertEqual(result.run_id, self.coordinator_run_id)
        self.assertTrue(result.confirmed)
        self.assertEqual(result.status, "completed")
        self.assertIsNone(result.recovery_plan_id)
        config, log, factory = (self.factories["config_reader_factory"], self.factories["log_reader_factory"],
                                self.factories["f04_model_factory"])
        config.assert_called_once_with()
        log.assert_called_once_with()
        self.f04.assert_called_once_with(self.incident_id, self.metrics, config.return_value, log.return_value,
                                        model_factory=factory)
        # The mocked coordinator never creates a role model: the dispatcher must not do it either.
        self.assert_unused("config_reader_factory", "log_reader_factory")
        self.backlog.assert_not_called()
        self.order.assert_not_called()

    def test_f04_preserves_partial_failed_and_unconfirmed_status(self):
        for status in ("completed", "partial", "failed"):
            with self.subTest(status=status):
                self.setup_f04(status=status, confirmed=False)
                result = self.dispatch()
                self.assertEqual(result.status, status)
                self.assertFalse(result.confirmed)
                self.assertTrue(result.dispatched)
                self.assertEqual(result.run_id, self.coordinator_run_id)
                self.assertIsNone(result.recovery_plan_id)

    def test_order_wrong_incident_result_rejected(self):
        self.setup_order(verified=self.verified)
        self.order.return_value = replace(self.order.return_value, incident_id=uuid4())
        with self.assertRaisesRegex(RuntimeError, "incident mismatch"):
            self.dispatch()

    def test_f04_wrong_incident_result_rejected(self):
        self.setup_f04()
        self.f04.return_value["incident_id"] = str(uuid4())
        with self.assertRaisesRegex(RuntimeError, "incident mismatch"):
            self.dispatch()

    def test_f04_invalid_status_and_confirmation_rejected(self):
        for changes, message in (({"status": "invented"}, "status"), ({"confirmed": 1}, "confirmation"),
                                 ({"confirmed": "true"}, "confirmation")):
            with self.subTest(changes=changes):
                self.setup_f04()
                self.f04.return_value.update(changes)
                with self.assertRaisesRegex(RuntimeError, message):
                    self.dispatch()

    def test_f04_invalid_coordinator_id_rejected(self):
        self.setup_f04()
        self.f04.return_value["coordinator_run_id"] = "not-a-uuid"
        with self.assertRaises(ValueError):
            self.dispatch()

    def test_missing_incident_propagates_without_resource_creation(self):
        self.router.side_effect = IncidentNotFoundError(str(self.incident_id))
        with self.assertRaises(IncidentNotFoundError):
            self.dispatch()
        self.assert_unused()
        self.backlog.assert_not_called()
        self.order.assert_not_called()
        self.f04.assert_not_called()

    def test_model_failure_does_not_fall_back_to_another_workflow(self):
        self.setup_order()
        self.order.side_effect = ModelUnavailableError("provider unavailable")
        with self.assertRaises(ModelUnavailableError):
            self.dispatch()
        self.assert_unused("order_model_factory", "log_reader_factory")
        self.backlog.assert_not_called()
        self.f04.assert_not_called()

    def test_unknown_route_target_is_rejected_without_resources(self):
        self.router.return_value = replace(self.set_route("manual_review"), target="unknown")
        with self.assertRaisesRegex(ValueError, "Unsupported route target"):
            self.dispatch()
        self.assert_unused()
        for service in (self.backlog, self.order, self.f04):
            service.assert_not_called()

    def test_each_attempt_has_distinct_immutable_investigation_id(self):
        self.set_route("manual_review")
        first, second = self.dispatch(), self.dispatch()
        self.assertNotEqual(first.investigation_id, second.investigation_id)
        self.assertEqual(first.incident_id, self.incident_id)
        self.assertEqual(second.incident_id, self.incident_id)
        with self.assertRaises(FrozenInstanceError):
            first.status = "completed"
