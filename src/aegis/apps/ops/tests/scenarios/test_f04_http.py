"""F04 recovery HTTP workflow and persisted verification history."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from fastapi.testclient import TestClient

from aegis.apps.ops import api, repository
from aegis.apps.ops.domain import (
    ConnectionPoolSnapshot, Incident, OrderConfigDiagnosis, OrderConfigWindow,
    RecoveryPlan,
)
from aegis.harness.model_client import FinalDiagnosis, ToolCall, ToolResult
from aegis.harness.runtime import AgentLoopResult


class F04HttpTest(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(repository, "DB_PATH", directory / "ops.sqlite3"))
        self.metrics, self.config_reader, self.log_reader, self.order_client = (Mock() for _ in range(4))
        self.enterContext(patch.object(api, "metrics_reader", self.metrics))
        self.enterContext(patch.object(api, "order_client", self.order_client))
        self.enterContext(patch.dict(api.app.dependency_overrides, {
            api.get_order_config_reader: lambda: self.config_reader,
            api.get_order_log_reader: lambda: self.log_reader,
        }))
        self.client = self.enterContext(TestClient(api.app))
        self.now = datetime.now(timezone.utc)
        self.incident = Incident(uuid4(), "order-api", "F04 fault")
        repository.save_incident(self.incident)
        self.run_id = uuid4()
        self.agent_run = AgentLoopResult(
            status="completed", diagnosis=FinalDiagnosis("F04 fault", ("config-1",)),
            tool_calls=(ToolCall(call_id="config-1", name="read_order_config_history", arguments={"service": "order-api"}),),
            tool_results=(ToolResult("config-1", output={"current_version": 2}),),
        )
        self.evidence = OrderConfigDiagnosis(
            self.incident.incident_id, "order-api", 2, self.now - timedelta(seconds=110),
            1, self.now - timedelta(seconds=130), 3, 2, ("config-1",), self.now - timedelta(seconds=90),
        )
        self.plan_url = f"/incidents/{self.incident.incident_id}/workflows/order-config-agent/{self.run_id}/recovery-plan"

    def save_trace(self, verified):
        repository.save_order_config_agent_run(self.incident.incident_id, self.agent_run,
            agent_run_id=self.run_id, validated_skill_ids=("f04",), verified_diagnosis=verified)

    def create_plan(self):
        self.save_trace(self.evidence)
        response = self.client.post(self.plan_url)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "pending_approval")
        return response.json()["plan_id"]

    def prepare_observations(self, plan_id):
        # Shift the execution timestamps only in this isolated test database so
        # the post-execution observation window can be exercised without sleeping.
        run = repository.find_recovery_run(UUID(plan_id))
        started = self.now - timedelta(seconds=85)
        finished = self.now - timedelta(seconds=80)
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("UPDATE harness_run SET started_at=?, finished_at=? WHERE run_id=?",
                         (started.isoformat(), finished.isoformat(), str(run.run_id)))
        start, end = self.now - timedelta(seconds=56), self.now - timedelta(seconds=1)
        self.metrics.get_order_config_window.return_value = OrderConfigWindow(start, end, 3, True, 0, 0, start)
        self.metrics.get_connection_pool_snapshot.return_value = ConnectionPoolSnapshot(end, 4, 0, 0, 4)
        self.log_reader.analyze_service_logs.return_value = {
            "service": "order-api", "source_type": "live_snapshot",
            "started_at": (end - timedelta(seconds=60)).isoformat(), "ended_at": end.isoformat(),
            "event_counts": {"order_dispatched": 1, "request_completed": 2},
        }
        self.config_reader.read_order_config_history.return_value = {"history": [
            {"version": 1, "dispatch_target": "inventory-worker", "changed_at": self.evidence.rollback_changed_at.isoformat()},
            {"version": 2, "dispatch_target": "unavailable-worker", "changed_at": self.evidence.faulty_changed_at.isoformat()},
            {"version": 3, "dispatch_target": "inventory-worker", "changed_at": (self.now - timedelta(seconds=82)).isoformat()},
        ]}

    def test_complete_http_recovery_and_verification_history(self):
        plan_id = self.create_plan()
        base = f"/recovery-plans/{plan_id}"
        duplicate = self.client.post(self.plan_url)
        self.assertEqual(duplicate.json()["plan_id"], plan_id)
        self.assertEqual(self.client.post(base + "/execute").status_code, 409)
        self.assertEqual(self.client.post(base + "/verify-order-config").status_code, 409)
        self.assertEqual(self.client.post(base + "/approve").json()["status"], "approved")
        self.assertEqual(self.client.post(base + "/execute").json()["status"], "executed")
        self.order_client.rollback_config.assert_called_once()
        self.prepare_observations(plan_id)
        self.log_reader.analyze_service_logs.return_value["event_counts"] = {"request_completed": 2}
        waiting = self.client.post(base + "/verify-order-config")
        self.assertEqual(waiting.status_code, 200, waiting.text)
        self.assertEqual(waiting.json()["outcome"], "waiting_for_samples")
        self.log_reader.analyze_service_logs.return_value["event_counts"]["order_dispatched"] = 1
        recovered = self.client.post(base + "/verify-order-config")
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertEqual(recovered.json()["outcome"], "recovered")
        self.metrics.reset_mock()
        self.log_reader.reset_mock()
        self.config_reader.reset_mock()
        history = self.client.get(base + "/order-config-verifications")
        self.assertEqual(history.status_code, 200, history.text)
        self.assertEqual(history.json(), [waiting.json(), recovered.json()])
        self.assertFalse(self.metrics.mock_calls or self.log_reader.mock_calls or self.config_reader.mock_calls)
        repository.init_db()
        results = repository.list_order_config_recovery_verifications(UUID(plan_id))
        self.assertEqual([item.outcome for item in results], ["waiting_for_samples", "recovered"])
        # The same memory store accepts verified Single-Agent recovery cases.
        with closing(sqlite3.connect(repository.DB_PATH)) as conn:
            memory = conn.execute(
                "SELECT c.plan_id, c.execution_run_id, json_extract(v.result_json, '$.outcome') "
                "FROM order_config_recovery_case AS c "
                "JOIN order_config_recovery_verification AS v ON v.verification_id = c.verification_id"
            ).fetchall()
        self.assertEqual(memory, [(plan_id, str(results[-1].execution_run_id), "recovered")])
        cases = repository.list_related_order_config_recovery_cases(
            "order-api", exclude_incident_id=uuid4())
        self.assertEqual(len(cases), 1)
        case = cases[0]
        self.assertEqual(case.source_kind, "single_agent")
        self.assertEqual(case.source_run_id, self.run_id)
        self.assertEqual(case.plan_id, UUID(plan_id))
        self.assertEqual((case.faulty_version, case.rollback_version, case.recovered_version), (2, 1, 3))
        self.assertEqual(repository.find_order_config_recovery_case(case.verification_id), case)
        self.assertEqual(repository.list_order_recovery_verifications(UUID(plan_id)), [])
        with self.assertRaises(ValueError):
            repository.save_order_config_recovery_verification(replace(results[-1], execution_run_id=uuid4()))

    def test_unconfirmed_plan_rejected(self):
        self.save_trace(None)
        self.assertEqual(self.client.post(self.plan_url).status_code, 409)

    def test_wrong_plan_and_missing_plan_rejected(self):
        plan = RecoveryPlan(uuid4(), self.incident.incident_id, "order-api", "release_order_pool_reservations", "F02")
        repository.save_recovery_plan(plan)
        for endpoint, method in (("verify-order-config", self.client.post), ("order-config-verifications", self.client.get)):
            self.assertEqual(method(f"/recovery-plans/{plan.plan_id}/{endpoint}").status_code, 409)
            self.assertEqual(method(f"/recovery-plans/{uuid4()}/{endpoint}").status_code, 404)

    def test_unavailable_evidence_returns_503_without_persistence(self):
        plan_id = self.create_plan()
        base = f"/recovery-plans/{plan_id}"
        self.client.post(base + "/approve")
        self.client.post(base + "/execute")
        self.metrics.get_order_config_window.side_effect = LookupError("Unavailable evidence")
        self.assertEqual(self.client.post(base + "/verify-order-config").status_code, 503)
        self.assertEqual(repository.list_order_config_recovery_verifications(UUID(plan_id)), [])
