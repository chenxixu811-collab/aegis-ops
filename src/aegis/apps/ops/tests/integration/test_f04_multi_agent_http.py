"""Exercise the actual HTTP, Coordinator, verifier and SQLite trace boundary."""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import URLError
from uuid import UUID, uuid4

from fastapi.testclient import TestClient

from aegis.apps.ops import api, repository
from aegis.apps.ops.agent import policy
from aegis.apps.ops.application import recovery_service, verification_service
from aegis.apps.ops.agent.multi_agent.roles import F04_SUB_AGENTS
from aegis.apps.ops.domain import ConnectionPoolSnapshot, Incident, OrderConfigWindow
from aegis.harness.model_client import FinalDiagnosis, ModelTimeoutError, ToolCall


class F04MultiAgentHttpTest(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(repository, "DB_PATH", directory / "ops.sqlite3"))
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.enterContext(patch.object(policy, "datetime", wraps=datetime)).now.return_value = self.now
        self.metrics, self.config, self.logs = Mock(), Mock(), Mock()
        self.window = OrderConfigWindow(self.at(-55), self.now, 2, False, 8, 7, self.at(-35))
        self.metrics.get_order_config_window.return_value = self.window
        self.metrics.get_connection_pool_snapshot.return_value = ConnectionPoolSnapshot(self.at(-2), 4, 0, 0, 4)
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
        self.models = {}
        for spec in F04_SUB_AGENTS:
            model = Mock()
            model.decide.side_effect = [
                ToolCall(call_id=f"call_{i}", name=name, arguments={"service": "order-api"})
                for i, name in enumerate(spec.allowed_tools)
            ] + [FinalDiagnosis("observations", ("call_0", "call_1"))]
            self.models[spec.role] = model
        self.factory = Mock(side_effect=self.models.__getitem__)
        self.enterContext(patch.object(api, "metrics_reader", self.metrics))
        self.enterContext(patch.dict(api.app.dependency_overrides, {
            api.get_f04_multi_agent_model_factory: lambda: self.factory,
            api.get_order_config_reader: lambda: self.config,
            api.get_order_log_reader: lambda: self.logs,
        }))
        self.client = self.enterContext(TestClient(api.app))
        self.incident = Incident(uuid4(), "order-api", "Suspected F04 fault")
        repository.save_incident(self.incident)
        self.path = self.url(self.incident.incident_id)

    def at(self, offset):
        return self.now + timedelta(seconds=offset)

    def iso(self, offset):
        return self.at(offset).isoformat()

    @staticmethod
    def url(incident_id):
        return f"/incidents/{incident_id}/workflows/order-config-multi-agent"

    def investigate(self):
        response = self.client.post(self.path)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_confirmed_http_trace_and_replay_without_model(self):
        trace = self.investigate()
        self.assertEqual(trace["status"], "completed")
        self.assertTrue(trace["confirmed"])
        self.assertEqual(trace["verified_diagnosis"]["rollback_version"], 1)
        outcomes = trace["coordinator"]["outcomes"]
        self.assertEqual(len(outcomes), 2)
        self.assertTrue(all(o["completed"] for o in outcomes))
        self.assertTrue(all(o["task"]["parent_run_id"] == trace["coordinator_run_id"] for o in outcomes))
        ids = trace["merged_run"]["diagnosis"]["evidence_call_ids"]
        self.assertEqual(len(set(ids)), 4)
        self.assertEqual(ids, trace["verified_diagnosis"]["evidence_call_ids"])
        self.assertIsNone(trace["merge_issue"])
        self.assertIsNone(trace["policy_report"]["reason"])
        self.assertEqual(trace["policy_report"]["verified_diagnosis"], trace["verified_diagnosis"])
        self.assertEqual(trace["policy_report"]["evidence_call_ids"], ids)
        for mock in (self.factory, self.metrics, self.config, self.logs, *self.models.values()):
            mock.reset_mock()
        repository.init_db()
        replay = self.client.get(f"{self.path}/{trace['coordinator_run_id']}")
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json(), trace)
        for mock in (self.factory, self.metrics, self.config, self.logs, *self.models.values()):
            self.assertEqual(mock.mock_calls, [])

    def test_unconfirmed_http_trace(self):
        self.metrics.get_order_config_window.return_value = replace(self.window, dispatch_config_valid=True)
        trace = self.investigate()
        self.assertEqual(trace["status"], "completed")
        self.assertFalse(trace["confirmed"])
        self.assertIsNotNone(trace["merged_run"])
        self.assertIsNone(trace["verified_diagnosis"])
        self.assertIsNone(trace["merge_issue"])
        self.assertEqual(trace["policy_report"]["reason"], "configuration_conflict")
        self.assertIsNone(trace["policy_report"]["verified_diagnosis"])
        self.assertEqual(self.client.get(f"{self.path}/{trace['coordinator_run_id']}").json(), trace)

    def test_partial_http_trace(self):
        self.models[F04_SUB_AGENTS[0].role].decide.side_effect = RuntimeError("private details")
        trace = self.investigate()
        self.assertEqual(trace["status"], "partial")
        self.assertFalse(trace["confirmed"])
        self.assertIsNone(trace["merged_run"])
        outcomes = trace["coordinator"]["outcomes"]
        self.assertEqual(outcomes[0]["error"], "RuntimeError")
        self.assertIsNone(outcomes[0]["run"])
        self.assertTrue(outcomes[1]["completed"])

    def test_failed_http_trace(self):
        self.factory.side_effect = RuntimeError("private details")
        trace = self.investigate()
        self.assertEqual(trace["status"], "failed")
        self.assertFalse(trace["confirmed"])
        self.assertIsNone(trace["verified_diagnosis"])
        self.assertTrue(all(o["run"] is None for o in trace["coordinator"]["outcomes"]))

    def test_missing_and_unsupported_incidents(self):
        self.assertEqual(self.client.post(self.url(uuid4())).status_code, 404)
        other = Incident(uuid4(), "inventory-worker", "Not F04")
        repository.save_incident(other)
        self.assertEqual(self.client.post(self.url(other.incident_id)).status_code, 409)
        self.factory.assert_not_called()

    def test_trace_and_single_agent_recovery_isolation(self):
        trace = self.investigate()
        run_id = trace["coordinator_run_id"]
        self.assertEqual(self.client.get(f"{self.path}/{uuid4()}").status_code, 404)
        self.assertEqual(self.client.get(f"{self.url(uuid4())}/{run_id}").status_code, 404)
        single = f"/incidents/{self.incident.incident_id}/workflows/order-config-agent/{run_id}"
        self.assertEqual(self.client.get(single).status_code, 404)
        self.assertIn(self.client.post(f"{single}/recovery-plan").status_code, (404, 409))

    def test_openapi_routes_available(self):
        paths = self.client.get("/openapi.json").json()["paths"]
        base = "/incidents/{incident_id}/workflows/order-config-multi-agent"
        self.assertIn("post", paths[base])
        self.assertIn("get", paths[base + "/{coordinator_run_id}"])

    def test_timed_out_sub_agent_trace_survives_http_and_replay(self):
        self.models[F04_SUB_AGENTS[0].role].decide.side_effect = ModelTimeoutError("provider timeout")
        trace = self.investigate()
        self.assertEqual(trace["status"], "partial")
        self.assertFalse(trace["confirmed"])
        self.assertIsNone(trace["merged_run"])
        outcome = trace["coordinator"]["outcomes"][0]
        self.assertEqual(trace["merge_issue"]["code"], "sub_agent_timed_out")
        self.assertEqual(trace["merge_issue"]["role"], F04_SUB_AGENTS[0].role)
        self.assertIsNone(trace["policy_report"])
        self.assertEqual(outcome["run"]["result"]["status"], "timed_out")
        self.assertFalse(outcome["completed"])
        self.assertEqual(self.client.get(f"{self.path}/{trace['coordinator_run_id']}").json(), trace)


    def test_multi_agent_recovery_http_create_approve_execute(self):
        trace = self.investigate()
        order, worker = Mock(), Mock()
        self.enterContext(patch.object(api, "order_client", order))
        self.enterContext(patch.object(api, "worker_client", worker))
        path = f"{self.path}/{trace['coordinator_run_id']}/recovery-plan"
        created = self.client.post(path)
        self.assertEqual(created.status_code, 200, created.text)
        plan = created.json()
        self.assertEqual(plan["status"], "pending_approval")
        self.assertEqual(self.client.post(path).json(), plan)
        self.assertEqual(
            repository.find_order_config_multi_agent_recovery_source(UUID(plan["plan_id"])),
            UUID(trace["coordinator_run_id"]))
        recovery_path = f"/recovery-plans/{plan['plan_id']}"
        blocked = self.client.post(f"{recovery_path}/execute")
        self.assertEqual(blocked.status_code, 409, blocked.text)
        order.rollback_config.assert_not_called()
        approved = self.client.post(f"{recovery_path}/approve")
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(approved.json()["status"], "approved")
        executed = self.client.post(f"{recovery_path}/execute")
        self.assertEqual(executed.status_code, 200, executed.text)
        self.assertEqual(executed.json()["status"], "executed")
        evidence = trace["verified_diagnosis"]
        order.rollback_config.assert_called_once_with(
            expected_version=evidence["faulty_version"],
            expected_changed_at=evidence["faulty_changed_at"],
            rollback_version=evidence["rollback_version"],
            rollback_changed_at=evidence["rollback_changed_at"],
        )
        self.assertEqual(worker.mock_calls, [])
        self.assertEqual(self.client.post(f"{recovery_path}/execute").status_code, 409)
        self.assertEqual(order.rollback_config.call_count, 1)

    def test_multi_agent_recovery_http_rejects_unconfirmed_and_missing_source(self):
        self.metrics.get_order_config_window.return_value = replace(self.window, dispatch_config_valid=True)
        trace = self.investigate()
        run_id = trace["coordinator_run_id"]
        self.assertFalse(trace["confirmed"])
        self.assertEqual(self.client.post(f"{self.path}/{run_id}/recovery-plan").status_code, 409)
        self.assertEqual(self.client.post(f"{self.path}/{uuid4()}/recovery-plan").status_code, 409)
        self.assertEqual(self.client.post(f"{self.url(uuid4())}/{run_id}/recovery-plan").status_code, 404)
        self.assertEqual(repository.list_incident_recovery_plans(self.incident.incident_id), [])

    def test_multi_agent_recovery_http_rejects_expired_approval(self):
        trace = self.investigate()
        response = self.client.post(f"{self.path}/{trace['coordinator_run_id']}/recovery-plan")
        self.assertEqual(response.status_code, 200, response.text)
        plan_id = response.json()["plan_id"]
        with patch.object(recovery_service, "datetime", wraps=datetime) as clock:
            clock.now.return_value = self.at(121)
            rejected = self.client.post(f"/recovery-plans/{plan_id}/approve")
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertIn("expired", rejected.json()["detail"])
        self.assertEqual(repository.find_recovery_plan(UUID(plan_id)).status, "pending_approval")


    def create_verification_plan(self, trace):
        response = self.client.post(
            f"{self.path}/{trace['coordinator_run_id']}/recovery-plan")
        self.assertEqual(response.status_code, 200, response.text)
        return UUID(response.json()["plan_id"])

    def execute_verification_plan(self, trace):
        plan_id = self.create_verification_plan(trace)
        order = Mock()
        self.enterContext(patch.object(api, "order_client", order))
        self.enterContext(patch.object(api, "worker_client", Mock()))
        base = f"/recovery-plans/{plan_id}"
        approved = self.client.post(base + "/approve")
        self.assertEqual(approved.status_code, 200, approved.text)
        executed = self.client.post(base + "/execute")
        self.assertEqual(executed.status_code, 200, executed.text)
        self.assertEqual(executed.json()["status"], "executed")
        order.rollback_config.assert_called_once()
        return plan_id, order

    def prepare_recovery_observations(self, trace, plan_id, elapsed=180):
        # Use the real persisted execution record, then simulate a later
        # observation clock without sleeping or changing the original diagnosis.
        run = repository.find_recovery_run(plan_id)
        self.assertIsNotNone(run.finished_at)
        checked_at = run.finished_at + timedelta(seconds=elapsed)
        end = checked_at - timedelta(seconds=1)
        start = end - timedelta(seconds=55)
        evidence = trace["verified_diagnosis"]
        self.metrics.get_order_config_window.return_value = OrderConfigWindow(
            start, end, evidence["faulty_version"] + 1, True, 0, 0, start)
        self.metrics.get_connection_pool_snapshot.return_value = ConnectionPoolSnapshot(end, 4, 0, 0, 4)
        self.logs.analyze_service_logs.return_value = {
            "service": "order-api", "source_type": "live_snapshot",
            "started_at": (end - timedelta(seconds=60)).isoformat(),
            "ended_at": end.isoformat(),
            "event_counts": {"order_dispatched": 1, "request_completed": 1},
        }
        self.config.read_order_config_history.return_value = {
            "service": "order-api", "observed_at": end.isoformat(),
            "current_version": evidence["faulty_version"] + 1,
            "history": [
                {"version": evidence["rollback_version"], "dispatch_target": "inventory-worker",
                 "changed_at": evidence["rollback_changed_at"]},
                {"version": evidence["faulty_version"], "dispatch_target": "unavailable-worker",
                 "changed_at": evidence["faulty_changed_at"]},
                {"version": evidence["faulty_version"] + 1, "dispatch_target": "inventory-worker",
                 "changed_at": run.started_at.isoformat()},
            ],
        }
        return checked_at, run

    def verify_at(self, plan_id, checked_at):
        with patch.object(verification_service, "datetime", wraps=datetime) as clock:
            clock.now.return_value = checked_at
            return self.client.post(f"/recovery-plans/{plan_id}/verify-order-config")

    def test_multi_agent_independent_verification_persists_three_outcomes(self):
        trace = self.investigate()
        plan_id, order = self.execute_verification_plan(trace)
        checked_at, run = self.prepare_recovery_observations(trace, plan_id)
        verified_at = datetime.fromisoformat(trace["verified_diagnosis"]["verified_at"])
        self.assertGreater((checked_at - verified_at).total_seconds(), 120)
        self.factory.reset_mock()
        self.logs.analyze_service_logs.return_value["event_counts"] = {"request_completed": 1}
        waiting = self.verify_at(plan_id, checked_at)
        self.assertEqual(waiting.status_code, 200, waiting.text)
        self.assertEqual(waiting.json()["outcome"], "waiting_for_samples")
        self.logs.analyze_service_logs.return_value["event_counts"] = {
            "order_dispatched": 1, "request_failed": 1}
        failed = self.verify_at(plan_id, checked_at)
        self.assertEqual(failed.status_code, 200, failed.text)
        self.assertEqual(failed.json()["outcome"], "not_recovered")
        self.logs.analyze_service_logs.return_value["event_counts"] = {"order_dispatched": 1}
        recovered = self.verify_at(plan_id, checked_at)
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertEqual(recovered.json()["outcome"], "recovered")
        self.assertEqual(recovered.json()["execution_run_id"], str(run.run_id))
        self.assertEqual(recovered.json()["expected_version"], 3)
        self.assertTrue(recovered.json()["history_matches"])
        self.factory.assert_not_called()
        order.rollback_config.assert_called_once()

        for mock in (self.factory, self.metrics, self.config, self.logs):
            mock.reset_mock()
        repository.init_db()
        history = self.client.get(f"/recovery-plans/{plan_id}/order-config-verifications")
        self.assertEqual(history.status_code, 200, history.text)
        self.assertEqual(history.json(), [waiting.json(), failed.json(), recovered.json()])
        for mock in (self.factory, self.metrics, self.config, self.logs):
            self.assertEqual(mock.mock_calls, [])
        results = repository.list_order_config_recovery_verifications(plan_id)
        self.assertEqual([r.outcome for r in results],
                         ["waiting_for_samples", "not_recovered", "recovered"])
        self.assertEqual(repository.list_order_recovery_verifications(plan_id), [])
        with self.assertRaises(ValueError):
            repository.save_order_config_recovery_verification(
                replace(results[-1], execution_run_id=uuid4()))

    def test_multi_agent_verification_waits_for_post_execution_window(self):
        trace = self.investigate()
        plan_id, _ = self.execute_verification_plan(trace)
        checked_at, _ = self.prepare_recovery_observations(trace, plan_id, elapsed=20)
        response = self.verify_at(plan_id, checked_at)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["outcome"], "waiting_for_samples")

    def test_multi_agent_verification_rejects_unexecuted_and_unknown_recovery(self):
        trace = self.investigate()
        plan_id = self.create_verification_plan(trace)
        base = f"/recovery-plans/{plan_id}"
        order = Mock()
        order.rollback_config.side_effect = URLError("simulated connection failure")
        self.enterContext(patch.object(api, "order_client", order))
        self.enterContext(patch.object(api, "worker_client", Mock()))
        self.metrics.reset_mock()
        self.assertEqual(self.client.post(base + "/verify-order-config").status_code, 409)
        self.assertEqual(self.client.post(base + "/approve").status_code, 200)
        self.assertEqual(self.client.post(base + "/verify-order-config").status_code, 409)
        self.assertEqual(self.client.post(base + "/execute").status_code, 502)
        self.assertEqual(self.client.post(base + "/verify-order-config").status_code, 409)
        self.metrics.get_order_config_window.assert_not_called()
        self.assertEqual(repository.list_order_config_recovery_verifications(plan_id), [])

    def test_multi_agent_verification_rejects_missing_and_conflicting_sources(self):
        trace = self.investigate()
        plan_id, _ = self.execute_verification_plan(trace)
        checked_at, _ = self.prepare_recovery_observations(trace, plan_id)
        self.metrics.reset_mock()
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("INSERT INTO order_config_recovery_source VALUES (?, ?, ?)",
                         (str(plan_id), str(self.incident.incident_id), str(uuid4())))
        self.assertEqual(self.verify_at(plan_id, checked_at).status_code, 409)
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("DELETE FROM order_config_recovery_source WHERE plan_id = ?", (str(plan_id),))
            conn.execute("DELETE FROM order_config_multi_agent_recovery_source WHERE plan_id = ?", (str(plan_id),))
        self.assertEqual(self.verify_at(plan_id, checked_at).status_code, 409)
        self.metrics.get_order_config_window.assert_not_called()
        self.assertEqual(repository.list_order_config_recovery_verifications(plan_id), [])

    def test_multi_agent_verification_rejects_inconsistent_historical_policy(self):
        trace = self.investigate()
        plan_id, _ = self.execute_verification_plan(trace)
        checked_at, _ = self.prepare_recovery_observations(trace, plan_id)
        # Corrupt only the temporary SQLite trace after successful execution.
        stored = repository.find_f04_multi_agent_trace(self.incident.incident_id, UUID(trace["coordinator_run_id"]))
        stored["policy_report"]["evidence_call_ids"] = ["fabricated"]
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("UPDATE order_config_multi_agent_run SET trace_json = ? WHERE coordinator_run_id = ?",
                         (json.dumps(stored), trace["coordinator_run_id"]))
        self.metrics.reset_mock()
        response = self.verify_at(plan_id, checked_at)
        self.assertEqual(response.status_code, 409, response.text)
        self.metrics.get_order_config_window.assert_not_called()
        self.assertEqual(repository.list_order_config_recovery_verifications(plan_id), [])

    def test_multi_agent_verification_requires_fresh_observations(self):
        trace = self.investigate()
        plan_id, _ = self.execute_verification_plan(trace)
        checked_at, _ = self.prepare_recovery_observations(trace, plan_id)
        self.metrics.get_connection_pool_snapshot.return_value = ConnectionPoolSnapshot(
            checked_at - timedelta(seconds=31), 4, 0, 0, 4)
        response = self.verify_at(plan_id, checked_at)
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(repository.list_order_config_recovery_verifications(plan_id), [])


    def memory_rows(self):
        with closing(sqlite3.connect(repository.DB_PATH)) as conn:
            return conn.execute(
                "SELECT verification_id, plan_id, execution_run_id "
                "FROM order_config_recovery_case ORDER BY verification_id"
            ).fetchall()

    def verification_rows(self, plan_id):
        with closing(sqlite3.connect(repository.DB_PATH)) as conn:
            return conn.execute(
                "SELECT verification_id, result_json FROM order_config_recovery_verification "
                "WHERE plan_id = ? ORDER BY verification_id", (str(plan_id),)
            ).fetchall()

    def test_f04_memory_automatically_records_recovered_case_once(self):
        trace = self.investigate()
        plan_id, _ = self.execute_verification_plan(trace)
        checked_at, run = self.prepare_recovery_observations(trace, plan_id)
        first = self.verify_at(plan_id, checked_at)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["outcome"], "recovered")
        rows = self.verification_rows(plan_id)
        expected = [(rows[0][0], str(plan_id), str(run.run_id))]
        self.assertEqual(self.memory_rows(), expected)
        second = self.verify_at(plan_id, checked_at)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(len(self.verification_rows(plan_id)), 2)
        repository.init_db()
        self.assertEqual(self.memory_rows(), expected)

    def test_f04_memory_excludes_waiting_and_unsuccessful_verifications(self):
        trace = self.investigate()
        plan_id, _ = self.execute_verification_plan(trace)
        checked_at, _ = self.prepare_recovery_observations(trace, plan_id)
        self.logs.analyze_service_logs.return_value["event_counts"] = {"request_completed": 1}
        waiting = self.verify_at(plan_id, checked_at)
        self.assertEqual(waiting.status_code, 200, waiting.text)
        self.assertEqual(waiting.json()["outcome"], "waiting_for_samples")
        self.logs.analyze_service_logs.return_value["event_counts"] = {
            "order_dispatched": 1, "request_failed": 1}
        failed = self.verify_at(plan_id, checked_at)
        self.assertEqual(failed.status_code, 200, failed.text)
        self.assertEqual(failed.json()["outcome"], "not_recovered")
        rows = self.verification_rows(plan_id)
        self.assertEqual(len(rows), 2)
        for verification_id, _ in rows:
            self.assertFalse(repository.remember_order_config_recovery_case(verification_id))
        self.assertEqual(self.memory_rows(), [])

    def test_f04_memory_manual_backfill_is_idempotent_and_validates_id(self):
        trace = self.investigate()
        plan_id, run_client = self.execute_verification_plan(trace)
        checked_at, run = self.prepare_recovery_observations(trace, plan_id)
        response = self.verify_at(plan_id, checked_at)
        self.assertEqual(response.status_code, 200, response.text)
        verification_id = self.verification_rows(plan_id)[0][0]
        # Simulate an existing successful verification predating the memory index.
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("DELETE FROM order_config_recovery_case WHERE plan_id = ?", (str(plan_id),))
        self.factory.reset_mock()
        self.assertTrue(repository.remember_order_config_recovery_case(verification_id))
        self.assertFalse(repository.remember_order_config_recovery_case(verification_id))
        self.assertFalse(repository.remember_order_config_recovery_case(verification_id + 10000))
        for invalid in (True, 0, -1, "1"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                repository.remember_order_config_recovery_case(invalid)
        self.assertEqual(self.memory_rows(), [(verification_id, str(plan_id), str(run.run_id))])
        self.factory.assert_not_called()
        run_client.rollback_config.assert_called_once()

    def test_f04_memory_rejects_inconsistent_report_and_missing_execution(self):
        trace = self.investigate()
        plan_id, _ = self.execute_verification_plan(trace)
        checked_at, run = self.prepare_recovery_observations(trace, plan_id)
        response = self.verify_at(plan_id, checked_at)
        self.assertEqual(response.status_code, 200, response.text)
        verification_id, raw = self.verification_rows(plan_id)[0]
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("DELETE FROM order_config_recovery_case WHERE plan_id = ?", (str(plan_id),))
        for key, value in (
            ("history_matches", False),
            ("dispatch_success_count", 0),
            ("request_failure_count", 1),
            ("execution_run_id", str(uuid4())),
            ("plan_id", str(uuid4())),
            ("checked_at", (run.finished_at - timedelta(seconds=1)).isoformat()),
        ):
            invalid = json.loads(raw)
            invalid[key] = value
            with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
                conn.execute("UPDATE order_config_recovery_verification SET result_json = ? WHERE verification_id = ?",
                             (json.dumps(invalid), verification_id))
            with self.subTest(key=key):
                self.assertFalse(repository.remember_order_config_recovery_case(verification_id))
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("UPDATE order_config_recovery_verification SET result_json = ? WHERE verification_id = ?",
                         ("{invalid-json", verification_id))
        self.assertFalse(repository.remember_order_config_recovery_case(verification_id))
        self.assertEqual(self.memory_rows(), [])

    def test_f04_memory_rejects_missing_and_conflicting_source_bindings(self):
        trace = self.investigate()
        plan_id, _ = self.execute_verification_plan(trace)
        checked_at, _ = self.prepare_recovery_observations(trace, plan_id)
        response = self.verify_at(plan_id, checked_at)
        self.assertEqual(response.status_code, 200, response.text)
        verification_id = self.verification_rows(plan_id)[0][0]
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("DELETE FROM order_config_recovery_case WHERE plan_id = ?", (str(plan_id),))
            conn.execute("INSERT INTO order_config_recovery_source VALUES (?, ?, ?)",
                         (str(plan_id), str(self.incident.incident_id), str(uuid4())))
        self.assertFalse(repository.remember_order_config_recovery_case(verification_id))
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("DELETE FROM order_config_recovery_source WHERE plan_id = ?", (str(plan_id),))
            conn.execute("DELETE FROM order_config_multi_agent_recovery_source WHERE plan_id = ?", (str(plan_id),))
        self.assertFalse(repository.remember_order_config_recovery_case(verification_id))
        self.assertEqual(self.memory_rows(), [])

    def test_f04_memory_failure_rolls_back_verification_transaction(self):
        trace = self.investigate()
        plan_id, _ = self.execute_verification_plan(trace)
        checked_at, _ = self.prepare_recovery_observations(trace, plan_id)
        # Inject a SQLite failure in the temporary database only.
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("""
                CREATE TRIGGER reject_f04_memory
                BEFORE INSERT ON order_config_recovery_case
                BEGIN
                    SELECT RAISE(ABORT, 'simulated memory insert failure');
                END
            """)
        with patch.object(verification_service, "datetime", wraps=datetime) as clock:
            clock.now.return_value = checked_at
            with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated memory insert failure"):
                verification_service.verify_order_config_recovery_plan(
                    plan_id, self.metrics, self.config, self.logs,
                )
        self.assertEqual(self.verification_rows(plan_id), [])
        self.assertEqual(self.memory_rows(), [])
        self.assertEqual(repository.find_recovery_plan(plan_id).status, "executed")


    def collect_memory_case(self, elapsed=180):
        trace = self.investigate()
        plan_id, _ = self.execute_verification_plan(trace)
        checked_at, run = self.prepare_recovery_observations(trace, plan_id, elapsed=elapsed)
        response = self.verify_at(plan_id, checked_at)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["outcome"], "recovered")
        verification_id = self.verification_rows(plan_id)[0][0]
        return trace, plan_id, run, verification_id

    def collect_multiple_memory_cases(self, elapsed_values):
        # Restore the initial fault observations and model decisions for each
        # independent incident; each recovery still uses the real application.
        original_window = self.metrics.get_order_config_window.return_value
        original_pool = self.metrics.get_connection_pool_snapshot.return_value
        original_config = deepcopy(self.config.read_order_config_history.return_value)
        original_logs = deepcopy(self.logs.analyze_service_logs.return_value)
        records = []
        for index, elapsed in enumerate(elapsed_values):
            self.incident = Incident(uuid4(), "order-api", f"F04 historical case {index}")
            repository.save_incident(self.incident)
            self.path = self.url(self.incident.incident_id)
            self.metrics.get_order_config_window.return_value = original_window
            self.metrics.get_connection_pool_snapshot.return_value = original_pool
            self.config.read_order_config_history.return_value = deepcopy(original_config)
            self.logs.analyze_service_logs.return_value = deepcopy(original_logs)
            for spec in F04_SUB_AGENTS:
                self.models[spec.role].decide.side_effect = [
                    ToolCall(call_id=f"call_{i}", name=name, arguments={"service": "order-api"})
                    for i, name in enumerate(spec.allowed_tools)
                ] + [FinalDiagnosis("observations", ("call_0", "call_1"))]
            records.append(self.collect_memory_case(elapsed=elapsed))
        return records

    def test_f04_memory_retrieval_reconstructs_multi_agent_case(self):
        trace, plan_id, run, verification_id = self.collect_memory_case()
        mocks = (self.factory, self.metrics, self.config, self.logs, *self.models.values())
        for mock in mocks:
            mock.reset_mock()
        repository.init_db()
        case = repository.find_order_config_recovery_case(verification_id)
        self.assertIsNotNone(case)
        self.assertEqual(case.verification_id, verification_id)
        self.assertEqual(case.incident_id, self.incident.incident_id)
        self.assertEqual(case.plan_id, plan_id)
        self.assertEqual(case.execution_run_id, run.run_id)
        self.assertEqual(case.source_kind, "multi_agent")
        self.assertEqual(case.source_run_id, UUID(trace["coordinator_run_id"]))
        self.assertEqual(case.affected_service, "order-api")
        self.assertEqual(case.incident_summary, self.incident.summary)
        self.assertEqual(case.action, "rollback_order_config")
        self.assertEqual((case.faulty_version, case.rollback_version, case.recovered_version), (2, 1, 3))
        self.assertEqual(case.current_version_error_count, 7)
        self.assertEqual(case.log_error_count, 2)
        self.assertEqual(case.dispatch_success_count, 1)
        self.assertIn("Verified F04", case.diagnosis_summary)
        self.assertGreater(case.verified_at, run.finished_at)
        for mock in mocks:
            self.assertEqual(mock.mock_calls, [])

    def test_f04_memory_retrieval_excludes_current_incident_and_other_services(self):
        _, _, _, verification_id = self.collect_memory_case()
        related = repository.list_related_order_config_recovery_cases
        self.assertEqual(related("order-api", exclude_incident_id=self.incident.incident_id), [])
        self.assertEqual(related("inventory-worker", exclude_incident_id=uuid4()), [])
        cases = related("order-api", exclude_incident_id=uuid4())
        self.assertEqual([case.verification_id for case in cases], [verification_id])
        for invalid in (True, 0, -1, 11, "3"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                related("order-api", exclude_incident_id=uuid4(), limit=invalid)

    def test_f04_memory_retrieval_orders_by_verification_time_and_limits_results(self):
        first, newest, middle = self.collect_multiple_memory_cases((180, 360, 240))
        related = repository.list_related_order_config_recovery_cases
        results = related("order-api", exclude_incident_id=uuid4(), limit=3)
        self.assertEqual([case.verification_id for case in results],
                         [newest[3], middle[3], first[3]])
        self.assertEqual([case.verification_id for case in related(
            "order-api", exclude_incident_id=uuid4(), limit=1)], [newest[3]])
        newest_incident_id = UUID(newest[0]["incident_id"])
        self.assertEqual([case.verification_id for case in related(
            "order-api", exclude_incident_id=newest_incident_id, limit=3)], [middle[3], first[3]])

    def test_f04_memory_retrieval_skips_invalid_newer_candidate_before_top_k(self):
        older, newer = self.collect_multiple_memory_cases((180, 360))
        verification_id, raw = self.verification_rows(newer[1])[0]
        invalid = json.loads(raw)
        invalid["expected_version"] = 999
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("UPDATE order_config_recovery_verification SET result_json = ? WHERE verification_id = ?",
                         (json.dumps(invalid), verification_id))
        self.assertIsNone(repository.find_order_config_recovery_case(verification_id))
        cases = repository.list_related_order_config_recovery_cases(
            "order-api", exclude_incident_id=uuid4(), limit=1)
        self.assertEqual([case.verification_id for case in cases], [older[3]])

    def test_f04_memory_retrieval_rejects_missing_or_conflicting_source(self):
        _, plan_id, _, verification_id = self.collect_memory_case()
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("INSERT INTO order_config_recovery_source VALUES (?, ?, ?)",
                         (str(plan_id), str(self.incident.incident_id), str(uuid4())))
        self.assertIsNone(repository.find_order_config_recovery_case(verification_id))
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("DELETE FROM order_config_recovery_source WHERE plan_id = ?", (str(plan_id),))
            conn.execute("DELETE FROM order_config_multi_agent_recovery_source WHERE plan_id = ?", (str(plan_id),))
        self.assertIsNone(repository.find_order_config_recovery_case(verification_id))
        self.assertEqual(repository.list_related_order_config_recovery_cases(
            "order-api", exclude_incident_id=uuid4()), [])

    def test_f04_memory_retrieval_rejects_invalid_ids_and_corrupt_payloads(self):
        _, plan_id, _, verification_id = self.collect_memory_case()
        for invalid in (True, 0, -1, "1"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                repository.find_order_config_recovery_case(invalid)
        self.assertIsNone(repository.find_order_config_recovery_case(verification_id + 10000))
        _, raw = self.verification_rows(plan_id)[0]
        invalid = json.loads(raw)
        invalid["outcome"] = "not_recovered"
        for payload in (json.dumps(invalid), "{invalid-json"):
            with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
                conn.execute("UPDATE order_config_recovery_verification SET result_json = ? WHERE verification_id = ?",
                             (payload, verification_id))
            self.assertIsNone(repository.find_order_config_recovery_case(verification_id))
            self.assertEqual(repository.list_related_order_config_recovery_cases(
                "order-api", exclude_incident_id=uuid4()), [])

    def start_memory_investigation(self, same_incident=False):
        # First create a verified historical recovery using the real application.
        _, _, _, verification_id = self.collect_memory_case()
        case = repository.find_order_config_recovery_case(verification_id)
        self.assertIsNotNone(case)
        # The recovery helper leaves healthy version 3 observations behind.
        policy.datetime.now.return_value = case.verified_at
        self.logs.analyze_service_logs.return_value["config_events"] = []
        if not same_incident:
            self.incident = Incident(uuid4(), "order-api", "New incident after verified recovery")
            repository.save_incident(self.incident)
            self.path = self.url(self.incident.incident_id)
        for spec in F04_SUB_AGENTS:
            model = self.models[spec.role]
            model.reset_mock()
            model.decide.side_effect = [
                ToolCall(call_id=f"call_{i}", name=name, arguments={"service": "order-api"})
                for i, name in enumerate(spec.allowed_tools)
            ] + [FinalDiagnosis("Current observations", ("call_0", "call_1"))]
        return case

    def test_f04_memory_injection_and_healthy_current_evidence(self):
        from aegis.apps.ops.application import memory_service
        from aegis.harness.memory import MemoryContext

        case = self.start_memory_investigation()
        with patch.object(memory_service, "list_related_order_config_recovery_cases",
                          wraps=repository.list_related_order_config_recovery_cases) as reader:
            trace = self.investigate()
        reader.assert_called_once_with("order-api", exclude_incident_id=self.incident.incident_id, limit=3)
        self.assertEqual(trace["status"], "completed")
        self.assertFalse(trace["confirmed"])
        self.assertIsNone(trace["verified_diagnosis"])
        self.assertIsNone(trace["merge_issue"])
        self.assertEqual(trace["policy_report"]["reason"], "configuration_not_faulty")
        expected = memory_service.to_order_config_memory_context(case)
        for spec in F04_SUB_AGENTS:
            requests = [call.args[0] for call in self.models[spec.role].decide.call_args_list]
            self.assertEqual(len(requests), 3)
            for request in requests:
                self.assertEqual(request.historical_cases, (expected,))
                self.assertIsInstance(request.historical_cases[0], MemoryContext)
            self.assertEqual(requests[0].tool_calls, ())
            self.assertEqual(requests[0].tool_results, ())
            self.assertEqual(len(requests[-1].tool_results), 2)
        for outcome in trace["coordinator"]["outcomes"]:
            memories = outcome["task"]["historical_cases"]
            self.assertEqual(len(memories), 1)
            self.assertEqual(memories[0]["memory_id"], expected.memory_id)
            self.assertEqual(memories, outcome["run"]["task"]["historical_cases"])
        rejected = self.client.post(f"{self.path}/{trace['coordinator_run_id']}/recovery-plan")
        self.assertEqual(rejected.status_code, 409, rejected.text)
        # Deleting the source case must not change the historical trace snapshot.
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("DELETE FROM order_config_recovery_case WHERE verification_id = ?", (case.verification_id,))
        self.factory.reset_mock()
        with patch.object(memory_service, "list_related_order_config_recovery_cases") as reader:
            replay = self.client.get(f"{self.path}/{trace['coordinator_run_id']}")
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), trace)
        reader.assert_not_called()
        self.factory.assert_not_called()

    def test_f04_memory_cannot_replace_current_evidence_citations(self):
        case = self.start_memory_investigation()
        spec = F04_SUB_AGENTS[0]
        self.models[spec.role].decide.side_effect = [
            ToolCall(call_id=f"call_{i}", name=name, arguments={"service": "order-api"})
            for i, name in enumerate(spec.allowed_tools)
        ] + [FinalDiagnosis("Old case confirms current fault", ("call_0", f"f04-recovery:{case.verification_id}"))]
        trace = self.investigate()
        self.assertFalse(trace["confirmed"])
        self.assertIsNone(trace["verified_diagnosis"])
        self.assertIsNone(trace["merged_run"])
        self.assertEqual(trace["merge_issue"]["code"], "citation_mismatch")
        self.assertEqual(self.client.post(f"{self.path}/{trace['coordinator_run_id']}/recovery-plan").status_code, 409)

    def test_f04_memory_snapshot_preserved_when_sub_agent_fails(self):
        case = self.start_memory_investigation()
        self.models[F04_SUB_AGENTS[0].role].decide.side_effect = RuntimeError("provider failed")
        trace = self.investigate()
        self.assertEqual(trace["status"], "partial")
        self.assertFalse(trace["confirmed"])
        for outcome in trace["coordinator"]["outcomes"]:
            self.assertEqual(outcome["task"]["historical_cases"][0]["memory_id"], f"f04-recovery:{case.verification_id}")
        self.assertIsNone(trace["coordinator"]["outcomes"][0]["run"])
        self.assertEqual(self.client.get(f"{self.path}/{trace['coordinator_run_id']}").json(), trace)

    def test_f04_memory_does_not_retrieve_own_incident(self):
        self.start_memory_investigation(same_incident=True)
        trace = self.investigate()
        for outcome in trace["coordinator"]["outcomes"]:
            self.assertEqual(outcome["task"]["historical_cases"], [])
        for model in self.models.values():
            for call in model.decide.call_args_list:
                self.assertEqual(call.args[0].historical_cases, ())

    def test_f04_memory_empty_context_and_legacy_trace_compatibility(self):
        trace = self.investigate()
        self.assertTrue(trace["confirmed"])
        for outcome in trace["coordinator"]["outcomes"]:
            self.assertEqual(outcome["task"]["historical_cases"], [])
            self.assertEqual(outcome["run"]["task"]["historical_cases"], [])
        legacy = deepcopy(trace)
        for outcome in legacy["coordinator"]["outcomes"]:
            del outcome["task"]["historical_cases"]
            del outcome["run"]["task"]["historical_cases"]
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("UPDATE order_config_multi_agent_run SET trace_json = ? WHERE coordinator_run_id = ?",
                         (json.dumps(legacy), trace["coordinator_run_id"]))
        replay = self.client.get(f"{self.path}/{trace['coordinator_run_id']}")
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), trace)

    def test_f04_memory_collision_guardrail_persists_and_blocks_plan(self):
        case = self.start_memory_investigation()
        memory_id = f"f04-recovery:{case.verification_id}"
        first = F04_SUB_AGENTS[0]
        self.models[first.role].decide.side_effect = [
            ToolCall(call_id=memory_id, name=first.allowed_tools[0], arguments={"service": "order-api"}),
            ToolCall(call_id="current-2", name=first.allowed_tools[1], arguments={"service": "order-api"}),
            FinalDiagnosis("Observed actual tools", (memory_id, "current-2")),
        ]
        trace = self.investigate()
        self.assertFalse(trace["confirmed"])
        self.assertEqual(trace["merge_issue"]["code"], "memory_evidence_collision")
        self.assertIsNone(trace["merged_run"])
        self.assertEqual(self.client.post(f"{self.path}/{trace['coordinator_run_id']}/recovery-plan").status_code, 409)
        self.assertEqual(self.client.get(f"{self.path}/{trace['coordinator_run_id']}").json(), trace)

    def test_f04_memory_lifecycle_reuses_case_and_stores_new_verified_recovery(self):
        first, second = self.collect_multiple_memory_cases((180, 360))
        first_trace, _, _, first_id = first
        second_trace, _, _, second_id = second
        self.assertNotEqual(first_id, second_id)
        self.assertTrue(first_trace["confirmed"])
        self.assertTrue(second_trace["confirmed"])
        for outcome in first_trace["coordinator"]["outcomes"]:
            self.assertEqual(outcome["task"]["historical_cases"], [])
        for outcome in second_trace["coordinator"]["outcomes"]:
            self.assertEqual([item["memory_id"] for item in outcome["task"]["historical_cases"]],
                             [f"f04-recovery:{first_id}"])
        from aegis.apps.ops.application.memory_service import load_order_config_memory
        future_incident = Incident(uuid4(), "order-api", "Future independent investigation")
        self.assertEqual([item.memory_id for item in load_order_config_memory(future_incident)],
                         [f"f04-recovery:{second_id}", f"f04-recovery:{first_id}"])
        # A new recovered case cannot retroactively modify the previous task context.
        replay = self.client.get(f"{self.url(first_trace['incident_id'])}/{first_trace['coordinator_run_id']}")
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), first_trace)
