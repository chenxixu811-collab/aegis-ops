"""Offline approval, execution and independent verification tests for F02."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4, UUID

from fastapi.testclient import TestClient

from aegis.apps.ops import api, repository
from aegis.apps.ops.adapters.order_api import OrderApiClient
from aegis.apps.ops.application import recovery_service, verification_service
from aegis.apps.ops.domain import (
    Incident, RecoveryPlan, OrderPoolDiagnosis, ConnectionPoolSnapshot,
    OrderRequestWindow, ConnectionPoolWaitWindow,
)
from aegis.apps.ops.domain.recovery import ORDER_POOL_RECOVERY_ACTION
from aegis.apps.ops.simulation.connection_pool import SimulatedConnectionPool
from aegis.apps.ops.simulation import order_api
from aegis.harness.model_client import FinalDiagnosis, ToolCall, ToolResult
from aegis.harness.runtime import AgentLoopResult
from aegis.harness.state import RunStatus


class F02RecoveryTest(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(repository, "DB_PATH", directory / "ops.sqlite3"))
        self.pool = SimulatedConnectionPool()
        self.pool.set_reserved_slots(4)
        self.adapter = Mock(spec=OrderApiClient)
        self.adapter.release_pool_reservations.side_effect = self.pool.release_reserved_slots
        self.worker = Mock()
        self.metrics = Mock()
        self.enterContext(patch.multiple(
            api, order_client=self.adapter, worker_client=self.worker, metrics_reader=self.metrics,
        ))
        self.client = self.enterContext(TestClient(api.app))
        self.incident = Incident(uuid4(), "order-api", "Test F02 recovery")
        repository.save_incident(self.incident)
        self.run_id = self._seed()

    def _seed(self, *, confirmed=True, age=0):
        now = datetime.now(timezone.utc) - timedelta(seconds=age)
        ids = ("pool", "requests", "wait", "logs")
        names = ("read_connection_pool", "read_order_requests", "read_pool_wait", "analyze_service_logs")
        run = AgentLoopResult(
            status="completed",
            diagnosis=FinalDiagnosis("Pool fault evidence", ids),
            tool_calls=tuple(ToolCall(call_id=i, name=n, arguments={"service": "order-api"})
                             for i,n in zip(ids,names)),
            tool_results=tuple(ToolResult(call_id=i, output={}) for i in ids),
        )
        verified = OrderPoolDiagnosis(
            self.incident.incident_id, "order-api", 4, 4, 5, 5, 0.21, 5, ids, now,
        ) if confirmed else None
        run_id = uuid4()
        repository.save_order_agent_run(
            self.incident.incident_id, run, agent_run_id=run_id,
            validated_skill_ids=("f02",), verified_diagnosis=verified,
        )
        return run_id

    def _propose(self, run_id=None, incident_id=None):
        i = self.incident.incident_id if incident_id is None else incident_id
        r = self.run_id if run_id is None else run_id
        return self.client.post(f"/incidents/{i}/workflows/order-agent/{r}/recovery-plan")

    def _plan(self):
        r = self._propose()
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["status"], "pending_approval")
        self.assertEqual(body["action"], ORDER_POOL_RECOVERY_ACTION)
        return body["plan_id"]

    def _approve(self, plan):
        r = self.client.post(f"/recovery-plans/{plan}/approve")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "approved")
        return r

    def _execute(self, plan):
        return self.client.post(f"/recovery-plans/{plan}/execute")

    def _metrics_at(self, end, *, success=3, failures=0, reserved=0):
        start = end - timedelta(seconds=55)
        self.metrics.get_connection_pool_snapshot.return_value = ConnectionPoolSnapshot(
            end, 4, 0, reserved, 4-reserved,
        )
        self.metrics.get_order_request_window.return_value = OrderRequestWindow(
            start, end, success, failures, 0,
        )
        self.metrics.get_connection_pool_wait_window.return_value = ConnectionPoolWaitWindow(
            start, end, success, success*0.001, failures, failures*0.21,
        )

    def test_approval_execution_verified_recovery_and_audit(self):
        plan = self._plan()
        self.assertEqual(self._propose().json()["plan_id"], plan)
        self.assertEqual(repository.find_order_recovery_source(UUID(plan)), self.run_id)
        self.assertEqual(self._execute(plan).status_code, 409)
        self.adapter.release_pool_reservations.assert_not_called()
        self.assertEqual(self.pool.snapshot()["reserved"], 4)
        self._approve(plan)
        response = self._execute(plan)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "executed")
        self.assertEqual(self.pool.snapshot()["reserved"], 0)
        self.adapter.release_pool_reservations.assert_called_once_with(
            expected_capacity=4, expected_reserved_slots=4,
        )
        self.assertEqual(self._execute(plan).status_code, 409)
        self.adapter.release_pool_reservations.assert_called_once()
        self.assertEqual(self.worker.mock_calls, [])
        run = repository.find_recovery_run(UUID(plan))
        self.assertEqual(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(run.operation, ORDER_POOL_RECOVERY_ACTION)
        events = repository.list_incident_plan_events(self.incident.incident_id)
        self.assertEqual([v.event_type for v in events], [
            "plan_created", "plan_approved", "execution_started", "execution_succeeded",
        ])
        self.assertEqual(self.client.post(f"/recovery-plans/{plan}/verify").status_code, 409)

        self._metrics_at(run.finished_at + timedelta(seconds=1))
        with patch.object(verification_service, "datetime", wraps=datetime) as clock:
            clock.now.return_value = run.finished_at + timedelta(seconds=2)
            early = self.client.post(f"/recovery-plans/{plan}/verify-order")
        self.assertEqual(early.status_code, 200, early.text)
        self.assertEqual(early.json()["outcome"], "waiting_for_samples")

        end = run.finished_at + timedelta(seconds=65)
        with patch.object(verification_service, "datetime", wraps=datetime) as clock:
            clock.now.return_value = end + timedelta(seconds=1)
            self._metrics_at(end, success=0)
            no_traffic = self.client.post(f"/recovery-plans/{plan}/verify-order")
            self.assertEqual(no_traffic.json()["outcome"], "waiting_for_samples")
            self._metrics_at(end, failures=1)
            failed = self.client.post(f"/recovery-plans/{plan}/verify-order")
            self.assertEqual(failed.json()["outcome"], "not_recovered")
            self._metrics_at(end)
            verified = self.client.post(f"/recovery-plans/{plan}/verify-order")
            self.assertEqual(verified.status_code, 200, verified.text)
            self.assertEqual(verified.json()["outcome"], "recovered")
            self.assertEqual(verified.json()["requests"]["success_count"], 3)

        records = self.client.get(f"/recovery-plans/{plan}/order-verifications")
        self.assertEqual(records.status_code, 200, records.text)
        self.assertEqual([r["outcome"] for r in records.json()], [
            "waiting_for_samples", "waiting_for_samples", "not_recovered", "recovered",
        ])
        self.assertEqual(repository.list_recovery_verifications(UUID(plan)), [])

    def test_reject_unconfirmed_stale_and_cross_incident_sources(self):
        self.assertEqual(self._propose(self._seed(confirmed=False)).status_code, 409)
        self.assertEqual(self._propose(self._seed(age=121)).status_code, 409)
        other = Incident(uuid4(), "order-api", "Other incident")
        repository.save_incident(other)
        self.assertEqual(self._propose(incident_id=other.incident_id).status_code, 409)
        self.assertEqual(self._propose(uuid4()).status_code, 409)
        self.assertEqual(repository.list_incident_recovery_plans(self.incident.incident_id), [])
        self.adapter.release_pool_reservations.assert_not_called()

    def test_second_confirmed_run_cannot_create_second_plan_for_same_incident(self):
        first = self._plan()
        self.assertEqual(self._propose(self._seed()).status_code, 409)
        self.assertEqual(self._propose().json()["plan_id"], first)

    def test_expired_plan_cannot_execute_after_approval(self):
        plan = self._plan()
        self._approve(plan)
        with patch.object(recovery_service, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now(timezone.utc) + timedelta(seconds=121)
            response = self._execute(plan)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(repository.find_recovery_plan(UUID(plan)).status, "approved")
        self.adapter.release_pool_reservations.assert_not_called()

    def test_changed_pool_is_not_released_and_result_is_unknown(self):
        plan = self._plan()
        self._approve(plan)
        self.pool.set_reserved_slots(2)
        response = self._execute(plan)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(self.pool.snapshot()["reserved"], 2)
        self.assertEqual(repository.find_recovery_plan(UUID(plan)).status, "execution_unknown")
        self.assertEqual(self.client.post(f"/recovery-plans/{plan}/verify-order").status_code, 409)
        self.assertEqual(self._execute(plan).status_code, 409)
        self.adapter.release_pool_reservations.assert_called_once()

    def test_unbound_plan_rejected_even_if_approved(self):
        plan = RecoveryPlan(uuid4(), self.incident.incident_id, "order-api",
                            ORDER_POOL_RECOVERY_ACTION, "No trace binding")
        repository.save_recovery_plan(plan)
        self._approve(str(plan.plan_id))
        self.assertEqual(self._execute(str(plan.plan_id)).status_code, 409)
        self.adapter.release_pool_reservations.assert_not_called()

    def test_simulation_compare_and_release_endpoint(self):
        # No business database or real Docker involved; do not start Order API lifespan.
        with patch.object(order_api, "connection_pool", self.pool):
            client = TestClient(order_api.app)
            bad = client.put("/simulation/connection-pool/recovery", json={
                "expected_capacity": 4, "expected_reserved_slots": 3,
            })
            self.assertEqual(bad.status_code, 409)
            self.assertEqual(self.pool.snapshot()["reserved"], 4)
            body = {"expected_capacity": 4, "expected_reserved_slots": 4}
            ok = client.put("/simulation/connection-pool/recovery", json=body)
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual(ok.json()["reserved"], 0)
            self.assertEqual(client.put("/simulation/connection-pool/recovery", json=body).status_code, 409)
