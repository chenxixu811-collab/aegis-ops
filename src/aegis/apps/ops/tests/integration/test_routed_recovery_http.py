"""Unified recovery proposal through real HTTP, source validation and SQLite."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from fastapi.testclient import TestClient

from aegis.apps.ops import api, repository
from aegis.apps.ops.agent import policy
from aegis.apps.ops.agent.multi_agent.roles import F04_SUB_AGENTS
from aegis.apps.ops.application import recovery_service, routing_service
from aegis.apps.ops.domain import ConnectionPoolSnapshot, Incident, OrderConfigWindow, OrderPoolDiagnosis, RecoveryPlan
from aegis.apps.ops.domain.investigation import RoutedInvestigation
from aegis.apps.ops.domain.recovery import ORDER_CONFIG_RECOVERY_ACTION, ORDER_POOL_RECOVERY_ACTION
from aegis.apps.ops.domain.routing import IncidentRoute
from aegis.harness.model_client import FinalDiagnosis, ToolCall, ToolResult
from aegis.harness.runtime import AgentCheckpoint, AgentLoopResult


class RoutedRecoveryHttpTest(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(repository, "DB_PATH", directory / "routed-recovery.sqlite3"))
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        for module in (policy, routing_service):
            clock = self.enterContext(patch.object(module, "datetime", wraps=datetime))
            clock.now.return_value = self.now
        self.clock = self.enterContext(patch.object(recovery_service, "datetime", wraps=datetime))
        self.clock.now.return_value = self.now
        self.metrics, self.config, self.logs = Mock(), Mock(), Mock()
        self.worker_client, self.order_client = Mock(), Mock()
        self.enterContext(patch.multiple(
            api, metrics_reader=self.metrics, worker_client=self.worker_client,
            order_client=self.order_client,
        ))
        self.backlog_factory, self.order_factory, self.f04_factory = Mock(), Mock(), Mock()
        self.config_factory = Mock(return_value=self.config)
        self.log_factory = Mock(return_value=self.logs)
        factories = api.InvestigationFactories(
            self.backlog_factory, self.order_factory, self.f04_factory,
            self.config_factory, self.log_factory,
        )
        self.factory_dependency = Mock(return_value=factories)
        self.enterContext(patch.dict(api.app.dependency_overrides, {
            api.get_investigation_factories: lambda: self.factory_dependency(),
        }, clear=True))
        self.client = self.enterContext(TestClient(api.app))
        self.order = self.create_incident("order-api")
        self.worker = self.create_incident("inventory-worker")

    def at(self, offset):
        return self.now + timedelta(seconds=offset)

    def iso(self, offset):
        return self.at(offset).isoformat()

    def create_incident(self, service):
        incident = Incident(uuid4(), service, "Investigate service fault")
        repository.save_incident(incident)
        return incident

    @staticmethod
    def investigation_url(incident_id, investigation_id=None):
        base = f"/incidents/{incident_id}/investigations"
        return base if investigation_id is None else f"{base}/{investigation_id}"

    def propose(self, record, incident_id=None):
        return self.client.post(
            self.investigation_url(incident_id or record.incident_id, record.investigation_id)
            + "/recovery-plan"
        )

    def save_investigation(self, incident, target, *, run_id=None, status="completed",
                           confirmed=True, plan_id=None, failure_type=None):
        candidates, reason = {
            "backlog_agent": (("f01", "f03"), "inventory_service"),
            "order_pool_agent": (("f02",), "pool_exhaustion_signal"),
            "order_config_multi_agent": (("f04",), "configuration_error_signal"),
            "manual_review": ((), "no_matching_signal"),
        }[target]
        route = IncidentRoute(incident.incident_id, incident.affected_service,
                              target, candidates, reason, self.now)
        record = RoutedInvestigation(uuid4(), route, "in_progress")
        repository.begin_routed_investigation(record.investigation_id, route)
        if status != "in_progress":
            record = replace(
                record, status=status, run_id=run_id, confirmed=confirmed,
                recovery_plan_id=plan_id, failure_type=failure_type, finished_at=self.now,
            )
            repository.finish_routed_investigation(record)
        return record

    def save_backlog_run(self, plan, *, incident=None, status="completed"):
        incident = incident or self.worker
        run_id = uuid4()
        checkpoint = AgentCheckpoint(3, 2, (), ())
        repository.save_backlog_agent_checkpoint(incident.incident_id, run_id, checkpoint)
        repository.save_backlog_agent_run(
            incident.incident_id, AgentLoopResult(status, FinalDiagnosis("Backlog evidence"), ()),
            agent_run_id=run_id, checkpoint=checkpoint, plan=plan,
            validated_skill_ids=("f03",) if plan and plan.action == "restore_worker_processing_config" else ("f01",),
        )
        return run_id

    def seed_backlog(self, action="resume_worker"):
        plan = RecoveryPlan(uuid4(), self.worker.incident_id, "inventory-worker", action, "Verified worker fault")
        run_id = self.save_backlog_run(plan)
        record = self.save_investigation(
            self.worker, "backlog_agent", run_id=run_id, plan_id=plan.plan_id,
        )
        return record, plan

    def save_f02_run(self, *, incident=None, confirmed=True, age=0):
        incident = incident or self.order
        ids = ("pool", "requests", "wait", "logs")
        names = ("read_connection_pool", "read_order_requests", "read_pool_wait", "analyze_service_logs")
        run = AgentLoopResult(
            status="completed", diagnosis=FinalDiagnosis("Pool evidence", ids),
            tool_calls=tuple(ToolCall(call_id=i, name=n, arguments={"service": "order-api"})
                             for i, n in zip(ids, names)),
            tool_results=tuple(ToolResult(call_id=i, output={}) for i in ids),
        )
        verified = OrderPoolDiagnosis(
            incident.incident_id, "order-api", 4, 4, 5, 5, 0.21, 5, ids, self.at(-age),
        ) if confirmed else None
        run_id = uuid4()
        repository.save_order_agent_run(
            incident.incident_id, run, agent_run_id=run_id,
            validated_skill_ids=("f02",), verified_diagnosis=verified,
        )
        return run_id

    def seed_f02(self, **kwargs):
        run_id = self.save_f02_run(**kwargs)
        return self.save_investigation(self.order, "order_pool_agent", run_id=run_id)

    def seed_f04(self):
        # Actual unified HTTP investigation; real coordinator, mock model and readers.
        self.metrics.get_order_config_window.return_value = OrderConfigWindow(
            self.at(-55), self.now, 2, False, 8, 7, self.at(-35),
        )
        self.metrics.get_connection_pool_snapshot.return_value = ConnectionPoolSnapshot(
            self.at(-2), 4, 0, 0, 4,
        )
        self.config.read_order_config_history.return_value = {
            "service": "order-api", "observed_at": self.iso(-3), "current_version": 2,
            "history": [
                {"version": 1, "dispatch_target": "inventory-worker", "changed_at": self.iso(-100)},
                {"version": 2, "dispatch_target": "unavailable-worker", "changed_at": self.iso(-40)},
            ],
        }
        self.logs.analyze_service_logs.return_value = {
            "service": "order-api", "source_type": "live_snapshot", "started_at": self.iso(-55),
            "ended_at": self.iso(0), "event_counts": {"invalid_dispatch_target": 2},
            "config_events": [
                {"event": "invalid_dispatch_target", "timestamp": self.iso(offset),
                 "config_version": 2, "dispatch_target": "unavailable-worker"}
                for offset in (-25, -10)
            ],
        }
        models = {}
        for spec in F04_SUB_AGENTS:
            model = Mock()
            model.decide.side_effect = [
                ToolCall(call_id=f"call_{i}", name=name, arguments={"service": "order-api"})
                for i, name in enumerate(spec.allowed_tools)
            ] + [FinalDiagnosis("observations", ("call_0", "call_1"))]
            models[spec.role] = model
        self.f04_factory.side_effect = models.__getitem__
        response = self.client.post(self.investigation_url(self.order.incident_id))
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["route"]["target"], "order_config_multi_agent")
        self.assertEqual(body["status"], "completed")
        self.assertTrue(body["confirmed"], body)
        record = repository.find_routed_investigation(self.order.incident_id, UUID(body["investigation_id"]))
        for mock in (self.factory_dependency, self.backlog_factory, self.order_factory, self.f04_factory,
                     self.config_factory, self.log_factory, self.metrics, self.config, self.logs, *models.values()):
            mock.reset_mock()
        return record

    def assert_no_live_resources(self):
        for mock in (self.factory_dependency, self.backlog_factory, self.order_factory,
                     self.f04_factory, self.config_factory, self.log_factory,
                     self.metrics, self.config, self.logs, self.worker_client, self.order_client):
            self.assertEqual(mock.mock_calls, [], repr(mock))

    def assert_pending(self, response, record, action):
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["incident_id"], str(record.incident_id))
        self.assertEqual(body["action"], action)
        self.assertEqual(body["status"], "pending_approval")
        plan_id = UUID(body["plan_id"])
        self.assertIsNone(repository.find_recovery_run(plan_id))
        self.assertEqual(repository.find_routed_investigation(record.incident_id, record.investigation_id), record)
        return plan_id

    def assert_rejected(self, response, detail=None):
        self.assertEqual(response.status_code, 409, response.text)
        if detail:
            self.assertIn(detail, response.json()["detail"])
        self.assert_no_live_resources()

    def test_backlog_f01_and_f03_reuse_existing_plan_without_duplicates(self):
        for action in ("resume_worker", "restore_worker_processing_config"):
            with self.subTest(action=action):
                record, original = self.seed_backlog(action)
                plan_id = self.assert_pending(self.propose(record), record, action)
                self.assertEqual(plan_id, original.plan_id)
                self.assertEqual(self.propose(record).json()["plan_id"], str(plan_id))
        self.assertEqual(len(repository.list_incident_recovery_plans(self.worker.incident_id)), 2)
        self.assert_no_live_resources()

    def test_backlog_returns_current_plan_status_without_reapproval(self):
        record, plan = self.seed_backlog()
        self.assertEqual(self.client.post(f"/recovery-plans/{plan.plan_id}/approve").status_code, 200)
        response = self.propose(record)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["plan_id"], str(plan.plan_id))
        self.assertEqual(response.json()["status"], "approved")
        self.assertIsNone(repository.find_recovery_run(plan.plan_id))
        self.assert_no_live_resources()

    def test_backlog_missing_plan_id_is_rejected(self):
        record = self.save_investigation(self.worker, "backlog_agent", run_id=uuid4())
        self.assert_rejected(self.propose(record), "no recovery plan")

    def test_backlog_wrong_run_plan_association_is_rejected(self):
        record, plan = self.seed_backlog()
        wrong_run = self.save_backlog_run(None)
        invalid = self.save_investigation(
            self.worker, "backlog_agent", run_id=wrong_run, plan_id=plan.plan_id,
        )
        self.assert_rejected(self.propose(invalid), "Invalid backlog recovery source")
        self.assertEqual(repository.list_incident_recovery_plans(self.worker.incident_id), [plan])

    def test_backlog_missing_trace_is_rejected(self):
        record, plan = self.seed_backlog()
        invalid = self.save_investigation(
            self.worker, "backlog_agent", run_id=uuid4(), plan_id=plan.plan_id,
        )
        self.assert_rejected(self.propose(invalid), "Invalid backlog recovery source")

    def test_backlog_plan_action_outside_allowlist_is_rejected(self):
        record, _ = self.seed_backlog("unsupported_action")
        self.assert_rejected(self.propose(record), "Invalid backlog recovery plan")

    def test_f02_proposal_is_idempotent_and_bound_to_original_trace(self):
        record = self.seed_f02()
        plan_id = self.assert_pending(self.propose(record), record, ORDER_POOL_RECOVERY_ACTION)
        self.assertEqual(repository.find_order_recovery_source(plan_id), record.run_id)
        self.assertEqual(self.propose(record).json()["plan_id"], str(plan_id))
        self.assertEqual(len(repository.list_incident_recovery_plans(self.order.incident_id)), 1)
        self.assert_no_live_resources()

    def test_f02_rejects_expired_evidence_even_if_investigation_confirmed(self):
        record = self.seed_f02(age=121)
        self.assert_rejected(self.propose(record), "expired")
        self.assertEqual(repository.list_incident_recovery_plans(self.order.incident_id), [])

    def test_f02_rejects_unconfirmed_underlying_trace_even_if_audit_confirmed(self):
        record = self.seed_f02(confirmed=False)
        self.assert_rejected(self.propose(record), "confirmed F02")
        self.assertEqual(repository.list_incident_recovery_plans(self.order.incident_id), [])

    def test_f02_rejects_trace_from_different_incident(self):
        other = self.create_incident("order-api")
        record = self.seed_f02(incident=other)
        self.assert_rejected(self.propose(record), "confirmed F02")
        self.assertEqual(repository.list_incident_recovery_plans(self.order.incident_id), [])

    def test_f02_rejects_missing_source_trace(self):
        record = self.save_investigation(self.order, "order_pool_agent", run_id=uuid4())
        self.assert_rejected(self.propose(record), "confirmed F02")
        self.assertEqual(repository.list_incident_recovery_plans(self.order.incident_id), [])

    def test_f04_real_coordinator_trace_creates_idempotent_pending_plan(self):
        record = self.seed_f04()
        plan_id = self.assert_pending(self.propose(record), record, ORDER_CONFIG_RECOVERY_ACTION)
        self.assertEqual(repository.find_order_config_multi_agent_recovery_source(plan_id), record.run_id)
        self.assertIsNone(repository.find_order_config_recovery_source(plan_id))
        self.assertEqual(self.propose(record).json()["plan_id"], str(plan_id))
        self.assertEqual(len(repository.list_incident_recovery_plans(self.order.incident_id)), 1)
        self.assert_no_live_resources()

    def test_f04_expired_multi_agent_evidence_is_rejected(self):
        record = self.seed_f04()
        self.clock.now.return_value = self.at(121)
        self.assert_rejected(self.propose(record), "expired")
        self.assertEqual(repository.list_incident_recovery_plans(self.order.incident_id), [])

    def test_f04_missing_coordinator_source_is_rejected(self):
        record = self.save_investigation(
            self.order, "order_config_multi_agent", run_id=uuid4(),
        )
        self.assert_rejected(self.propose(record), "confirmed F04")
        self.assertEqual(repository.list_incident_recovery_plans(self.order.incident_id), [])

    def test_nonconfirmed_and_incomplete_investigations_are_rejected(self):
        for status in ("completed", "partial", "failed", "budget_exhausted", "timed_out", "duplicate_call_id"):
            with self.subTest(status=status):
                record = self.save_investigation(
                    self.order, "order_pool_agent", run_id=uuid4(), status=status, confirmed=False,
                )
                self.assert_rejected(self.propose(record), "completed and confirmed")
        record = self.save_investigation(
            self.order, "order_pool_agent", status="failed", confirmed=None, failure_type="RuntimeError",
        )
        self.assert_rejected(self.propose(record), "completed and confirmed")
        record = self.save_investigation(self.order, "order_pool_agent", status="in_progress")
        self.assert_rejected(self.propose(record), "completed and confirmed")
        self.assertEqual(repository.list_incident_recovery_plans(self.order.incident_id), [])

    def test_manual_review_never_proposes_recovery(self):
        record = self.save_investigation(self.order, "manual_review", status="manual_review", confirmed=None)
        self.assert_rejected(self.propose(record), "completed and confirmed")
        self.assertEqual(repository.list_incident_recovery_plans(self.order.incident_id), [])

    def test_route_service_scope_mismatch_is_rejected(self):
        record = self.save_investigation(self.worker, "order_pool_agent", run_id=uuid4())
        self.assert_rejected(self.propose(record), "does not support recovery")
        self.assertEqual(repository.list_incident_recovery_plans(self.worker.incident_id), [])

    def test_missing_and_cross_incident_investigation_return_404(self):
        record = self.seed_f02()
        for incident_id, investigation_id in (
            (self.order.incident_id, uuid4()),
            (self.worker.incident_id, record.investigation_id),
            (uuid4(), record.investigation_id),
        ):
            response = self.client.post(self.investigation_url(incident_id, investigation_id) + "/recovery-plan")
            self.assertEqual(response.status_code, 404, response.text)
            self.assertEqual(response.json()["detail"], "Investigation not found")
        self.assertEqual(repository.list_incident_recovery_plans(self.order.incident_id), [])
        self.assert_no_live_resources()

    def test_unapproved_recovery_still_blocked_for_f02(self):
        record = self.seed_f02()
        plan_id = self.assert_pending(self.propose(record), record, ORDER_POOL_RECOVERY_ACTION)
        blocked = self.client.post(f"/recovery-plans/{plan_id}/execute")
        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertIsNone(repository.find_recovery_run(plan_id))
        self.assertEqual(repository.find_recovery_plan(plan_id).status, "pending_approval")
        self.assert_no_live_resources()

    def test_unapproved_recovery_still_blocked_for_f04(self):
        record = self.seed_f04()
        plan_id = self.assert_pending(self.propose(record), record, ORDER_CONFIG_RECOVERY_ACTION)
        blocked = self.client.post(f"/recovery-plans/{plan_id}/execute")
        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertIsNone(repository.find_recovery_run(plan_id))
        self.assertEqual(repository.find_recovery_plan(plan_id).status, "pending_approval")
        self.assert_no_live_resources()
