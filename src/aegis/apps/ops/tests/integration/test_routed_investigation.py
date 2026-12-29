"""Unified investigation audit through real SQLite and controlled Agent dependencies."""

from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from sqlite3 import IntegrityError
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from aegis.apps.ops import repository
from aegis.apps.ops.application import dispatcher_service, investigation_service, routing_service
from aegis.apps.ops.application.diagnosis_service import OrderInvestigationResult
from aegis.apps.ops.application.errors import IncidentNotFoundError
from aegis.apps.ops.application.investigation_service import RoutedInvestigationFailedError
from aegis.apps.ops.domain import ConnectionPoolSnapshot, Incident, OrderConfigWindow, RecoveryPlan
from aegis.apps.ops.domain.investigation import RoutedInvestigation
from aegis.apps.ops.metrics import InvestigationMetricsReader
from aegis.apps.ops.persistence.database import connect
from aegis.harness.model_client import FinalDiagnosis, ModelUnavailableError
from aegis.harness.runtime import AgentLoopResult


class RoutedInvestigationTest(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(repository, "DB_PATH", directory / "investigations.sqlite3"))
        repository.init_db()
        self.now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
        for module in (routing_service, investigation_service):
            clock = self.enterContext(patch.object(module, "datetime", wraps=datetime))
            clock.now.return_value = self.now
        self.order = Incident(uuid4(), "order-api", "Investigate order errors")
        self.worker = Incident(uuid4(), "inventory-worker", "Investigate backlog")
        for incident in (self.order, self.worker):
            repository.save_incident(incident)
        self.metrics = Mock(spec=InvestigationMetricsReader)
        self.pool = ConnectionPoolSnapshot(self.now - timedelta(seconds=2), 4, 0, 4, 0)
        self.config = OrderConfigWindow(
            self.now - timedelta(seconds=55), self.now, 2, True, 0, 0,
            self.now - timedelta(seconds=35),
        )
        self.metrics.get_connection_pool_snapshot.return_value = self.pool
        self.metrics.get_order_config_window.return_value = self.config
        self.factories = {name: Mock(name=name) for name in (
            "backlog_model_factory", "order_model_factory", "f04_model_factory",
            "config_reader_factory", "log_reader_factory",
        )}
        self.loop_result = AgentLoopResult("completed", FinalDiagnosis("Examined current evidence"), ())
        self.backlog = self.enterContext(patch.object(dispatcher_service, "run_backlog_agent"))
        self.order_agent = self.enterContext(patch.object(dispatcher_service, "investigate_order_incident"))
        self.f04 = self.enterContext(patch.object(dispatcher_service, "investigate_f04_multi_agent"))

    def begin(self, incident=None):
        incident = incident or self.order
        route = routing_service.route_incident(incident.incident_id, self.metrics)
        result = RoutedInvestigation(uuid4(), route, "in_progress")
        repository.begin_routed_investigation(result.investigation_id, route)
        return result

    def read(self, result):
        return repository.find_routed_investigation(result.incident_id, result.investigation_id)

    def investigate(self, incident=None):
        return investigation_service.investigate_incident(
            (incident or self.order).incident_id, self.metrics, **self.factories,
        )

    def investigation_ids(self):
        with closing(connect()) as conn:
            return [row[0] for row in conn.execute("SELECT investigation_id FROM routed_investigation")]

    def assert_unused(self, *active):
        for name, factory in self.factories.items():
            if name not in active:
                factory.assert_not_called()

    def test_begin_roundtrips_route_snapshot_and_nested_metrics(self):
        started = self.begin()
        self.assertEqual(started.route.target, "order_pool_agent")
        self.assertEqual(self.read(started), started)
        self.assertEqual(self.read(started).route.pool_snapshot, self.pool)
        self.assertEqual(self.read(started).route.config_window, self.config)
        self.assertFalse(self.read(started).dispatched)

    def test_lookup_is_scoped_to_incident_and_investigation(self):
        started = self.begin()
        self.assertIsNone(repository.find_routed_investigation(self.worker.incident_id, started.investigation_id))
        self.assertIsNone(repository.find_routed_investigation(self.order.incident_id, uuid4()))

    def test_begin_rejects_missing_incident_and_wrong_service(self):
        route = routing_service.route_incident(self.order.incident_id, self.metrics)
        for invalid in (replace(route, incident_id=uuid4()), replace(route, affected_service="inventory-worker")):
            with self.subTest(route=invalid):
                with self.assertRaisesRegex(ValueError, "scope mismatch"):
                    repository.begin_routed_investigation(uuid4(), invalid)
        self.assertEqual(self.investigation_ids(), [])

    def test_duplicate_begin_cannot_overwrite_original(self):
        started = self.begin()
        with self.assertRaises(IntegrityError):
            repository.begin_routed_investigation(started.investigation_id, started.route)
        self.assertEqual(self.read(started), started)

    def test_completed_result_roundtrips_with_run_and_confirmation(self):
        started = self.begin()
        finished = replace(started, status="completed", run_id=uuid4(), confirmed=True, finished_at=self.now)
        repository.finish_routed_investigation(finished)
        self.assertEqual(self.read(started), finished)
        self.assertTrue(self.read(started).dispatched)

    def test_finalized_record_cannot_be_finished_again(self):
        started = self.begin()
        finished = replace(started, status="completed", run_id=uuid4(), confirmed=False, finished_at=self.now)
        repository.finish_routed_investigation(finished)
        with self.assertRaises(ValueError):
            repository.finish_routed_investigation(replace(finished, confirmed=True))
        self.assertEqual(self.read(started), finished)

    def test_route_snapshot_cannot_be_changed_on_finish(self):
        started = self.begin()
        changed = replace(started.route, evaluated_at=self.now + timedelta(seconds=1))
        finished = replace(started, route=changed, status="completed", run_id=uuid4(),
                           confirmed=False, finished_at=self.now)
        with self.assertRaises(ValueError):
            repository.finish_routed_investigation(finished)
        self.assertEqual(self.read(started), started)

    def test_invalid_agent_terminal_results_leave_record_in_progress(self):
        started = self.begin()
        valid = replace(started, status="completed", run_id=uuid4(), confirmed=True, finished_at=self.now)
        for changes in (
            {"status": "in_progress"}, {"finished_at": None},
            {"finished_at": self.now.replace(tzinfo=None)}, {"run_id": None},
            {"confirmed": None}, {"confirmed": 1}, {"status": "partial"},
            {"recovery_plan_id": uuid4()}, {"failure_type": "ModelUnavailableError"},
        ):
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    repository.finish_routed_investigation(replace(valid, **changes))
                self.assertEqual(self.read(started), started)

    def test_manual_review_persists_without_agent_dependencies(self):
        self.metrics.get_connection_pool_snapshot.return_value = replace(self.pool, reserved=0, available=4)
        result = self.investigate()
        self.assertEqual(result.status, "manual_review")
        self.assertEqual(result.route.reason, "no_matching_signal")
        self.assertEqual(result.finished_at, self.now)
        self.assertIsNone(result.confirmed)
        self.assertEqual(self.read(result), result)
        self.assert_unused()
        for agent in (self.backlog, self.order_agent, self.f04):
            agent.assert_not_called()

    def test_manual_record_rejects_agent_fields(self):
        self.metrics.get_connection_pool_snapshot.return_value = replace(self.pool, reserved=0, available=4)
        started = self.begin()
        valid = replace(started, status="manual_review", finished_at=self.now)
        for changes in (
            {"run_id": uuid4()}, {"confirmed": False}, {"recovery_plan_id": uuid4()},
            {"failure_type": "RuntimeError"}, {"status": "completed"},
        ):
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    repository.finish_routed_investigation(replace(valid, **changes))
                self.assertEqual(self.read(started), started)
        repository.finish_routed_investigation(valid)
        self.assertEqual(self.read(started), valid)

    def test_backlog_route_is_committed_before_model_creation(self):
        from uuid import UUID

        plan = RecoveryPlan(uuid4(), self.worker.incident_id, "inventory-worker", "resume_worker", "Verified backlog")
        self.backlog.return_value = self.loop_result, plan

        def create_model():
            ids = self.investigation_ids()
            self.assertEqual(len(ids), 1)
            started = repository.find_routed_investigation(self.worker.incident_id, UUID(ids[0]))
            self.assertEqual(started.status, "in_progress")
            self.assertEqual(started.route.target, "backlog_agent")
            self.assertIsNone(started.run_id)
            return Mock()

        self.factories["backlog_model_factory"].side_effect = create_model
        result = self.investigate(self.worker)
        self.assertEqual(result.status, "completed")
        self.assertTrue(result.confirmed)
        self.assertEqual(result.recovery_plan_id, plan.plan_id)
        self.assertEqual(result.run_id, self.backlog.call_args.kwargs["agent_run_id"])
        self.assertEqual(self.read(result), result)
        self.assert_unused("backlog_model_factory")
        self.order_agent.assert_not_called()
        self.f04.assert_not_called()

    def test_order_unconfirmed_result_preserves_authoritative_run(self):
        run_id = uuid4()
        self.order_agent.return_value = OrderInvestigationResult(
            self.order.incident_id, run_id, self.loop_result, ("f02",), None,
        )
        result = self.investigate()
        self.assertEqual(result.status, "completed")
        self.assertFalse(result.confirmed)
        self.assertEqual(result.run_id, run_id)
        self.assertEqual(self.read(result), result)
        self.assert_unused("order_model_factory", "log_reader_factory")

    def test_f04_partial_result_preserves_coordinator_run(self):
        self.metrics.get_connection_pool_snapshot.return_value = replace(self.pool, reserved=0, available=4)
        self.metrics.get_order_config_window.return_value = replace(
            self.config, dispatch_config_valid=False, config_error_count=8, current_version_error_count=7,
        )
        run_id = uuid4()
        self.f04.return_value = {
            "incident_id": str(self.order.incident_id), "coordinator_run_id": str(run_id),
            "status": "partial", "confirmed": False,
        }
        result = self.investigate()
        self.assertEqual(result.route.target, "order_config_multi_agent")
        self.assertEqual(result.status, "partial")
        self.assertFalse(result.confirmed)
        self.assertEqual(result.run_id, run_id)
        self.assertEqual(self.read(result), result)
        self.assert_unused("config_reader_factory", "log_reader_factory")

    def test_exception_persists_sanitized_failure_and_does_not_fallback(self):
        error = ModelUnavailableError("private provider detail")
        self.factories["order_model_factory"].side_effect = error
        with self.assertRaises(RoutedInvestigationFailedError) as raised:
            self.investigate()
        self.assertIs(raised.exception.__cause__, error)
        result = repository.find_routed_investigation(self.order.incident_id, raised.exception.investigation_id)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.failure_type, "ModelUnavailableError")
        self.assertEqual(result.finished_at, self.now)
        self.assertIsNone(result.run_id)
        self.assertIsNone(result.confirmed)
        self.assertNotIn("private provider detail", repr(result))
        self.assertNotIn("private provider detail", str(raised.exception))
        self.assert_unused("order_model_factory")
        for agent in (self.backlog, self.order_agent, self.f04):
            agent.assert_not_called()

    def test_unknown_incident_does_not_create_audit_or_dependencies(self):
        with self.assertRaises(IncidentNotFoundError):
            investigation_service.investigate_incident(uuid4(), self.metrics, **self.factories)
        self.assertEqual(self.investigation_ids(), [])
        self.assert_unused()
        self.assertEqual(self.metrics.mock_calls, [])

    def test_begin_failure_prevents_agent_execution(self):
        with patch.object(investigation_service, "begin_routed_investigation", side_effect=RuntimeError("write failed")):
            with patch.object(investigation_service, "finish_routed_investigation") as finish:
                with self.assertRaisesRegex(RuntimeError, "write failed"):
                    self.investigate()
                finish.assert_not_called()
        self.assertEqual(self.investigation_ids(), [])
        self.assert_unused()
        self.order_agent.assert_not_called()

    def test_finalization_failure_does_not_retry_agent_or_claim_success(self):
        from uuid import UUID

        self.order_agent.return_value = OrderInvestigationResult(
            self.order.incident_id, uuid4(), self.loop_result, ("f02",), None,
        )
        with patch.object(investigation_service, "finish_routed_investigation", side_effect=RuntimeError("finish failed")):
            with self.assertRaisesRegex(RuntimeError, "finish failed"):
                self.investigate()
        self.order_agent.assert_called_once()
        ids = self.investigation_ids()
        self.assertEqual(len(ids), 1)
        result = repository.find_routed_investigation(self.order.incident_id, UUID(ids[0]))
        self.assertEqual(result.status, "in_progress")
        self.assertIsNone(result.finished_at)
