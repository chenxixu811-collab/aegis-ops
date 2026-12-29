"""F04 recovery planning, without real model calls or simulation changes."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import URLError
from uuid import uuid4

from aegis.apps.ops import repository
from aegis.apps.ops.application.errors import (
    IncidentNotFoundError, RecoveryNotNeededError,
    RecoveryPlanNotFoundError, RecoveryPlanNotPendingError,
    RecoveryExecutionUnknownError, RecoveryPlanNotExecutableError,
)
from aegis.apps.ops.application.recovery_service import (
    approve_recovery_plan, execute_recovery_plan, propose_order_config_recovery,
)
from aegis.apps.ops.domain import Incident, OrderConfigDiagnosis, RecoveryPlan
from aegis.apps.ops.domain.recovery import ORDER_CONFIG_RECOVERY_ACTION
from aegis.harness.model_client import FinalDiagnosis, ToolCall, ToolResult
from aegis.harness.runtime import AgentLoopResult


class F04RecoveryPlanTest(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(repository, "DB_PATH", directory / "ops.sqlite3"))
        repository.init_db()
        self.incident = Incident(uuid4(), "order-api", "Configuration fault")
        repository.save_incident(self.incident)
        self.run_id = uuid4()
        self.run = AgentLoopResult(
            status="completed",
            diagnosis=FinalDiagnosis("Configuration fault", ("config-1",)),
            tool_calls=(ToolCall(call_id="config-1", name="read_order_config_history",
                                 arguments={"service": "order-api"}),),
            tool_results=(ToolResult("config-1", output={"current_version": 2}),),
        )
        now = datetime.now(timezone.utc)
        self.verified = OrderConfigDiagnosis(
            incident_id=self.incident.incident_id, affected_service="order-api",
            faulty_version=2, faulty_changed_at=now - timedelta(seconds=20),
            rollback_version=1, rollback_changed_at=now - timedelta(seconds=60),
            current_version_error_count=3, log_error_count=2,
            evidence_call_ids=("config-1",), verified_at=now,
        )

    def save_trace(self, verified, run_id=None):
        repository.save_order_config_agent_run(
            self.incident.incident_id, self.run,
            agent_run_id=run_id or self.run_id, validated_skill_ids=("f04",),
            verified_diagnosis=verified,
        )

    def propose(self, run_id=None):
        return propose_order_config_recovery(self.incident.incident_id, run_id or self.run_id)

    def assert_no_plans(self):
        self.assertEqual(repository.list_incident_recovery_plans(self.incident.incident_id), [])

    def test_plan_pending_and_bound_to_source(self):
        self.save_trace(self.verified)
        plan = self.propose()
        self.assertEqual(plan.status, "pending_approval")
        self.assertEqual(plan.action, ORDER_CONFIG_RECOVERY_ACTION)
        self.assertEqual(repository.find_recovery_plan(plan.plan_id), plan)
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            row = conn.execute("SELECT agent_run_id FROM order_config_recovery_source WHERE plan_id = ?",
                               (str(plan.plan_id),)).fetchone()
        self.assertEqual(row, (str(self.run_id),))
        self.assertIsNone(repository.find_order_recovery_source(plan.plan_id))

    def test_concurrent_duplicate_proposals_are_idempotent(self):
        self.save_trace(self.verified)
        with ThreadPoolExecutor(max_workers=2) as pool:
            plans = list(pool.map(lambda _: self.propose(), range(2)))
        self.assertEqual(plans[0], plans[1])
        self.assertEqual(len(repository.list_incident_recovery_plans(self.incident.incident_id)), 1)

    def test_new_trace_can_propose_new_plan(self):
        self.save_trace(self.verified)
        first = self.propose()
        second_run = uuid4()
        self.save_trace(self.verified, second_run)
        self.assertNotEqual(first.plan_id, self.propose(second_run).plan_id)

    def test_unconfirmed_or_missing_trace_rejected(self):
        with self.assertRaises(RecoveryNotNeededError):
            self.propose()
        self.save_trace(None)
        with self.assertRaises(RecoveryNotNeededError):
            self.propose()
        self.assert_no_plans()

    def test_expired_and_future_diagnoses_rejected(self):
        for offset in (-121, 30):
            with self.subTest(offset=offset):
                run_id = uuid4()
                self.save_trace(replace(self.verified, verified_at=datetime.now(timezone.utc)
                                        + timedelta(seconds=offset)), run_id)
                with self.assertRaises(RecoveryNotNeededError):
                    self.propose(run_id)
        self.assert_no_plans()

    def test_invalid_versions_and_missing_errors_rejected(self):
        for changes in ({"rollback_version": 2}, {"log_error_count": 0},
                        {"current_version_error_count": 0}):
            with self.subTest(changes=changes):
                run_id = uuid4()
                self.save_trace(replace(self.verified, **changes), run_id)
                with self.assertRaises(RecoveryNotNeededError):
                    self.propose(run_id)
        self.assert_no_plans()

    def test_cross_incident_and_unsupported_service_rejected(self):
        self.save_trace(self.verified)
        other = Incident(uuid4(), "order-api", "Other incident")
        worker = Incident(uuid4(), "inventory-worker", "Worker incident")
        repository.save_incident(other)
        repository.save_incident(worker)
        for incident in (other, worker):
            with self.assertRaises(RecoveryNotNeededError):
                propose_order_config_recovery(incident.incident_id, self.run_id)
        with self.assertRaises(IncidentNotFoundError):
            propose_order_config_recovery(uuid4(), self.run_id)

    def test_repository_rejects_wrong_action_and_unconfirmed_source(self):
        self.save_trace(None)
        plan = RecoveryPlan(uuid4(), self.incident.incident_id, "order-api",
                            ORDER_CONFIG_RECOVERY_ACTION, "test")
        with self.assertRaises(ValueError):
            repository.save_order_config_recovery_plan(plan, self.run_id)
        with self.assertRaises(ValueError):
            repository.save_order_config_recovery_plan(replace(plan, action="resume_worker"), self.run_id)
        self.assert_no_plans()

    def test_failed_source_insert_rolls_back_plan_and_event(self):
        self.save_trace(self.verified)
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("""CREATE TRIGGER reject_source BEFORE INSERT ON order_config_recovery_source
                          BEGIN SELECT RAISE(ABORT, 'test failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.propose()
        self.assert_no_plans()
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM recovery_plan_event").fetchone()[0], 0)

    def test_approval_transitions_and_records_event_once(self):
        self.save_trace(self.verified)
        plan = self.propose()
        self.assertEqual(repository.find_order_config_recovery_source(plan.plan_id), self.run_id)
        approved = approve_recovery_plan(plan.plan_id)
        self.assertEqual(approved.status, "approved")
        self.assertEqual(repository.find_recovery_plan(plan.plan_id), approved)
        with self.assertRaises(RecoveryPlanNotPendingError):
            approve_recovery_plan(plan.plan_id)
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            events = conn.execute("SELECT event_type FROM recovery_plan_event WHERE plan_id = ? ORDER BY event_id",
                                  (str(plan.plan_id),)).fetchall()
        self.assertEqual(events, [("plan_created",), ("plan_approved",)])

    def test_approval_rechecks_freshness(self):
        self.save_trace(self.verified)
        plan = self.propose()
        with patch("aegis.apps.ops.application.recovery_service.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.verified.verified_at + timedelta(seconds=121)
            with self.assertRaisesRegex(RecoveryPlanNotPendingError, "expired"):
                approve_recovery_plan(plan.plan_id)
        self.assertEqual(repository.find_recovery_plan(plan.plan_id).status, "pending_approval")

    def test_approval_rejects_missing_source_and_wrong_service(self):
        for service in ("order-api", "inventory-worker"):
            with self.subTest(service=service):
                plan = RecoveryPlan(uuid4(), self.incident.incident_id, service,
                                    ORDER_CONFIG_RECOVERY_ACTION, "test")
                repository.save_recovery_plan(plan)
                with self.assertRaises(RecoveryPlanNotPendingError):
                    approve_recovery_plan(plan.plan_id)
                self.assertEqual(repository.find_recovery_plan(plan.plan_id).status, "pending_approval")
        with self.assertRaises(RecoveryPlanNotFoundError):
            approve_recovery_plan(uuid4())

    def test_approval_rejects_cross_incident_source(self):
        self.save_trace(self.verified)
        other = Incident(uuid4(), "order-api", "Other incident")
        repository.save_incident(other)
        plan = RecoveryPlan(uuid4(), other.incident_id, "order-api", ORDER_CONFIG_RECOVERY_ACTION, "test")
        repository.save_recovery_plan(plan)
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("INSERT INTO order_config_recovery_source VALUES (?, ?, ?)",
                         (str(plan.plan_id), str(other.incident_id), str(self.run_id)))
        with self.assertRaises(RecoveryPlanNotPendingError):
            approve_recovery_plan(plan.plan_id)
        self.assertEqual(repository.find_recovery_plan(plan.plan_id).status, "pending_approval")

    def test_concurrent_approval_has_one_winner(self):
        self.save_trace(self.verified)
        plan = self.propose()

        def approve_once(_):
            try:
                return approve_recovery_plan(plan.plan_id).status
            except RecoveryPlanNotPendingError:
                return "rejected"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(approve_once, range(2)))
        self.assertCountEqual(results, ["approved", "rejected"])

    def test_f04_cannot_claim_legacy_executor(self):
        self.save_trace(self.verified)
        plan = approve_recovery_plan(self.propose().plan_id)
        for claim in (repository.claim_worker_recovery, repository.claim_order_recovery):
            _, claimed = claim(plan.plan_id)
            self.assertFalse(claimed)
        self.assertEqual(repository.find_recovery_plan(plan.plan_id).status, "approved")

    def test_executor_uses_verified_versions_and_records_run(self):
        self.save_trace(self.verified)
        plan = approve_recovery_plan(self.propose().plan_id)
        worker, order = Mock(), Mock()
        evidence = repository.find_order_config_agent_trace(self.incident.incident_id, self.run_id)["verified_diagnosis"]
        done = execute_recovery_plan(plan.plan_id, worker, order)
        self.assertEqual(done.status, "executed")
        order.rollback_config.assert_called_once_with(
            expected_version=2, expected_changed_at=evidence["faulty_changed_at"],
            rollback_version=1, rollback_changed_at=evidence["rollback_changed_at"],
        )
        self.assertFalse(worker.mock_calls)
        run = repository.find_recovery_run(plan.plan_id)
        self.assertEqual(run.operation, ORDER_CONFIG_RECOVERY_ACTION)
        self.assertEqual(run.status.value, "succeeded")
        with self.assertRaises(RecoveryPlanNotExecutableError):
            execute_recovery_plan(plan.plan_id, worker, order)
        self.assertEqual(order.rollback_config.call_count, 1)

    def test_executor_blocks_unapproved_and_missing_adapter(self):
        self.save_trace(self.verified)
        plan = self.propose()
        worker, order = Mock(), Mock()
        with self.assertRaises(RecoveryPlanNotExecutableError):
            execute_recovery_plan(plan.plan_id, worker, order)
        order.rollback_config.assert_not_called()
        approve_recovery_plan(plan.plan_id)
        with self.assertRaises(RecoveryPlanNotExecutableError):
            execute_recovery_plan(plan.plan_id, worker)
        self.assertEqual(repository.find_recovery_plan(plan.plan_id).status, "approved")

    def test_executor_rechecks_freshness_after_approval(self):
        self.save_trace(self.verified)
        plan = approve_recovery_plan(self.propose().plan_id)
        order = Mock()
        with patch("aegis.apps.ops.application.recovery_service.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.verified.verified_at + timedelta(seconds=121)
            with self.assertRaisesRegex(RecoveryPlanNotExecutableError, "expired"):
                execute_recovery_plan(plan.plan_id, Mock(), order)
        order.rollback_config.assert_not_called()
        self.assertEqual(repository.find_recovery_plan(plan.plan_id).status, "approved")

    def test_executor_records_unknown_on_unconfirmed_recovery(self):
        self.save_trace(self.verified)
        plan = approve_recovery_plan(self.propose().plan_id)
        order = Mock()
        order.rollback_config.side_effect = URLError("simulated connection failure")
        with self.assertRaises(RecoveryExecutionUnknownError):
            execute_recovery_plan(plan.plan_id, Mock(), order)
        self.assertEqual(repository.find_recovery_plan(plan.plan_id).status, "execution_unknown")
        self.assertEqual(repository.find_recovery_run(plan.plan_id).status.value, "failed")
        with self.assertRaises(RecoveryPlanNotExecutableError):
            execute_recovery_plan(plan.plan_id, Mock(), order)
        self.assertEqual(order.rollback_config.call_count, 1)

    def test_executor_blocks_invalid_revision_timestamps_before_claim(self):
        self.save_trace(replace(self.verified, rollback_changed_at=self.verified.verified_at))
        plan = approve_recovery_plan(self.propose().plan_id)
        order = Mock()
        with self.assertRaisesRegex(RecoveryPlanNotExecutableError, "timestamps"):
            execute_recovery_plan(plan.plan_id, Mock(), order)
        order.rollback_config.assert_not_called()
        self.assertEqual(repository.find_recovery_plan(plan.plan_id).status, "approved")
