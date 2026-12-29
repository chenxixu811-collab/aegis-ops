"""F04 post-recovery verification using isolated observations."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from aegis.apps.ops.application import verification_service as verification
from aegis.apps.ops.application.errors import RecoveryPlanNotVerifiableError
from aegis.apps.ops.domain import ConnectionPoolSnapshot, OrderConfigWindow, RecoveryPlan
from aegis.apps.ops.domain.recovery import ORDER_CONFIG_RECOVERY_ACTION
from aegis.harness.state import Run, RunStatus


class F04VerificationTest(TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.plan = RecoveryPlan(uuid4(), uuid4(), "order-api", ORDER_CONFIG_RECOVERY_ACTION,
                                 "Verified F04", "executed")
        self.run = Run(uuid4(), ORDER_CONFIG_RECOVERY_ACTION,
                       self.now - timedelta(seconds=85), RunStatus.SUCCEEDED,
                       self.now - timedelta(seconds=80))
        self.source_run = uuid4()
        self.faulty_at = self.now - timedelta(seconds=110)
        self.rollback_at = self.now - timedelta(seconds=130)
        self.recovered_at = self.now - timedelta(seconds=82)
        self.trace = {
            "confirmed": True, "status": "completed",
            "verified_diagnosis": {
                "faulty_version": 2, "faulty_changed_at": self.faulty_at.isoformat(),
                "rollback_version": 1, "rollback_changed_at": self.rollback_at.isoformat(),
                "verified_at": (self.now - timedelta(seconds=200)).isoformat(),
                "incident_id": str(self.plan.incident_id), "affected_service": "order-api",
            },
        }
        self.enterContext(patch.object(verification, "find_recovery_plan", return_value=self.plan))
        self.run_lookup = self.enterContext(patch.object(verification, "find_recovery_run", return_value=self.run))
        self.enterContext(patch.object(verification, "find_order_config_recovery_source", return_value=self.source_run))
        self.enterContext(patch.object(verification, "find_order_config_multi_agent_recovery_source", return_value=None))
        self.enterContext(patch.object(verification, "find_order_config_agent_trace", return_value=self.trace))
        self.save_result = self.enterContext(patch.object(verification, "save_order_config_recovery_verification"))

        start = self.now - timedelta(seconds=56)
        end = self.now - timedelta(seconds=1)
        self.config = OrderConfigWindow(start, end, 3, True, 0, 0, start)
        self.pool = ConnectionPoolSnapshot(end, 4, 0, 0, 4)
        self.logs = {
            "service": "order-api", "source_type": "live_snapshot",
            "started_at": (self.now - timedelta(seconds=61)).isoformat(),
            "ended_at": end.isoformat(), "event_counts": {"order_dispatched": 1, "request_completed": 2},
        }
        self.history = [
            {"version": 1, "dispatch_target": "inventory-worker", "changed_at": self.rollback_at.isoformat()},
            {"version": 2, "dispatch_target": "unavailable-worker", "changed_at": self.faulty_at.isoformat()},
            {"version": 3, "dispatch_target": "inventory-worker", "changed_at": self.recovered_at.isoformat()},
        ]
        self.metrics, self.config_reader, self.log_reader = Mock(), Mock(), Mock()
        self.metrics.get_order_config_window.return_value = self.config
        self.metrics.get_connection_pool_snapshot.return_value = self.pool
        self.log_reader.analyze_service_logs.return_value = self.logs
        self.config_reader.read_order_config_history.return_value = {"history": self.history}

    def verify(self):
        return verification.verify_order_config_recovery_plan(
            self.plan.plan_id, self.metrics, self.config_reader, self.log_reader,
        )

    def test_recovery_requires_successful_dispatch_and_healthy_evidence(self):
        result = self.verify()
        self.assertEqual(result.outcome, "recovered")
        self.assertTrue(result.history_matches)
        self.assertEqual(result.execution_run_id, self.run.run_id)
        self.assertEqual(result.dispatch_success_count, 1)
        self.save_result.assert_called_once_with(result)

    def test_successful_gets_alone_do_not_prove_recovery(self):
        self.logs["event_counts"] = {"request_completed": 10}
        self.assertEqual(self.verify().outcome, "waiting_for_samples")

    def test_window_crossing_execution_waits(self):
        self.run_lookup.return_value = replace(self.run, finished_at=self.config.started_at)
        self.assertEqual(self.verify().outcome, "waiting_for_samples")

    def test_version_or_timestamp_mismatch_not_recovered(self):
        self.history[-2]["changed_at"] = self.now.isoformat()
        result = self.verify()
        self.assertFalse(result.history_matches)
        self.assertEqual(result.outcome, "not_recovered")

    def test_failed_dispatch_or_unhealthy_pool_not_recovered(self):
        self.logs["event_counts"]["request_failed"] = 1
        self.assertEqual(self.verify().outcome, "not_recovered")
        self.logs["event_counts"].pop("request_failed")
        self.metrics.get_connection_pool_snapshot.return_value = replace(self.pool, reserved=4, available=0)
        self.assertEqual(self.verify().outcome, "not_recovered")

    def test_configuration_errors_not_recovered(self):
        self.metrics.get_order_config_window.return_value = replace(self.config, config_error_count=1)
        self.assertEqual(self.verify().outcome, "not_recovered")

    def test_fixture_or_stale_observations_rejected(self):
        self.logs["source_type"] = "fixture"
        with self.assertRaises(LookupError):
            self.verify()
        self.logs["source_type"] = "live_snapshot"
        self.metrics.get_connection_pool_snapshot.return_value = replace(self.pool, sampled_at=self.now - timedelta(seconds=31))
        with self.assertRaises(LookupError):
            self.verify()

    def test_failed_execution_cannot_be_verified(self):
        self.run_lookup.return_value = replace(self.run, status=RunStatus.FAILED)
        with self.assertRaises(RecoveryPlanNotVerifiableError):
            self.verify()
        self.metrics.get_order_config_window.assert_not_called()


    def test_wrong_execution_operation_cannot_be_verified(self):
        self.run_lookup.return_value = replace(self.run, operation="resume_worker")
        with self.assertRaises(RecoveryPlanNotVerifiableError):
            self.verify()
        self.metrics.get_order_config_window.assert_not_called()
        self.save_result.assert_not_called()
