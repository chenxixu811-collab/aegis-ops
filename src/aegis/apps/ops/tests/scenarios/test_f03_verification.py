from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from aegis.apps.ops import repository
from aegis.apps.ops.adapters.prometheus import PrometheusMetricsReader
from aegis.apps.ops.domain import Incident, RecoveryPlan, WorkerProcessingSnapshot
from aegis.apps.ops.service import verify_recovery_plan
from aegis.harness.state import Run, RunStatus


class F03VerificationTest(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(
            patch.object(repository, "DB_PATH", Path(directory) / "f03.sqlite3")
        )
        repository.init_db()

        incident = Incident(uuid4(), "inventory-worker", "Slow consumption")
        repository.save_incident(incident)
        self.plan = RecoveryPlan(
            plan_id=uuid4(),
            incident_id=incident.incident_id,
            affected_service=incident.affected_service,
            action="restore_worker_processing_config",
            reason="Slow processing with backlog",
            status="executed",
        )
        repository.save_recovery_plan(self.plan)

        finished_at = datetime(2026, 12, 22, 7, 0, tzinfo=timezone.utc)
        self.baseline_at = finished_at + timedelta(seconds=5)
        self.histogram_created_at = (finished_at - timedelta(minutes=1)).timestamp()

        repository.save_run(
            Run(
                run_id=uuid4(),
                operation=self.plan.action,
                status=RunStatus.SUCCEEDED,
                started_at=finished_at - timedelta(seconds=1),
                finished_at=finished_at,
            ),
            plan_id=self.plan.plan_id,
        )

        self.metrics = Mock(spec=PrometheusMetricsReader)
        self.metrics.get_pending_tasks.return_value = 6
        self.metrics.is_consumption_paused.return_value = False

    def snapshot(self, offset_seconds, completed, total_seconds):
        return WorkerProcessingSnapshot(
            sampled_at=self.baseline_at + timedelta(seconds=offset_seconds),
            completed_tasks=completed,
            total_processing_seconds=total_seconds,
            histogram_created_at=self.histogram_created_at,
        )
        
    def test_waits_for_new_completions_and_recovers_with_backlog(self):
        baseline = self.snapshot(0, 35, 14.0)
        self.metrics.get_task_processing_snapshot.side_effect = [
            baseline,
            self.snapshot(5, 35, 14.0),
            self.snapshot(10, 38, 14.03),
        ]

        expected_outcomes = ["waiting_for_samples", "waiting_for_samples", "recovered"]
        for expected in expected_outcomes:
            result = verify_recovery_plan(self.plan.plan_id, self.metrics)
            self.assertEqual(result.outcome, expected)

        self.assertEqual(result.pending_tasks, 6)
        self.assertFalse(result.consumption_paused)
        self.assertEqual(
            repository.find_processing_verification_baseline(self.plan.plan_id),
            baseline,
        )
        history = repository.list_recovery_verifications(self.plan.plan_id)
        self.assertEqual([item.outcome for item in history], expected_outcomes)

    def test_new_completions_can_still_be_slow(self):
        self.metrics.get_task_processing_snapshot.side_effect = [
            self.snapshot(0, 35, 14.0),
            self.snapshot(5, 38, 15.5),
        ]

        first = verify_recovery_plan(self.plan.plan_id, self.metrics)
        second = verify_recovery_plan(self.plan.plan_id, self.metrics)

        self.assertEqual(first.outcome, "waiting_for_samples")
        self.assertEqual(second.outcome, "still_slow")