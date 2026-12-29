"""Regression tests for the repository split and transaction boundaries."""

import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from aegis.apps.ops import repository
from aegis.apps.ops.domain import Incident, RecoveryPlan, RecoveryVerification
from aegis.apps.ops.persistence import (
    agent_runs,
    database,
    incidents,
    investigations,
    multi_agent_runs,
    recovery_cases,
    recovery_plans,
    runs,
    verification,
)
from aegis.harness.runtime import AgentCheckpoint, AgentLoopResult


class PersistenceStructureTest(TestCase):
    def test_repository_exports_preserve_identity(self):
        modules = (
            database, incidents, recovery_plans, agent_runs,
            multi_agent_runs, runs, recovery_cases, verification, investigations,
        )
        for name in repository.__all__:
            if name == "DB_PATH":
                continue
            with self.subTest(name=name):
                implementations = [
                    getattr(module, name) for module in modules
                    if getattr(getattr(module, name, None), "__module__", None)
                    == module.__name__
                ]
                self.assertEqual(len(implementations), 1)
                self.assertIs(getattr(repository, name), implementations[0])
        self.assertIs(repository.finish_worker_resume, repository.finish_worker_recovery)

    def test_database_path_override_is_shared(self):
        default_path = repository.DB_PATH
        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / "first.sqlite3"
            second = Path(directory) / "second.sqlite3"
            incident = Incident(uuid4(), "inventory-worker", "Test incident")
            with patch.object(repository, "DB_PATH", first):
                repository.init_db()
                incidents.save_incident(incident)
                self.assertEqual(repository.find_incident(incident.incident_id).summary,
                                 incident.summary)
            with patch.object(repository, "DB_PATH", second):
                database.init_db()
                self.assertIsNone(incidents.find_incident(incident.incident_id))
            self.assertTrue(first.is_file())
            self.assertTrue(second.is_file())
        self.assertEqual(repository.DB_PATH, default_path)

    def test_agent_run_and_plan_rollback_together(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(repository, "DB_PATH", Path(directory) / "test.sqlite3"):
                repository.init_db()
                incident = Incident(uuid4(), "inventory-worker", "Test incident")
                repository.save_incident(incident)
                run_id = uuid4()
                checkpoint = AgentCheckpoint(3, 2, (), ())
                repository.save_backlog_agent_checkpoint(
                    incident.incident_id, run_id, checkpoint,
                )
                plan = RecoveryPlan(
                    uuid4(), incident.incident_id, incident.affected_service,
                    "resume_consumption", "Test plan",
                )

                def insert_then_fail(conn, recovery_plan):
                    recovery_plans._insert_recovery_plan(conn, recovery_plan)
                    raise RuntimeError("Simulated transaction failure")

                with patch.object(agent_runs, "_insert_recovery_plan", insert_then_fail):
                    with self.assertRaisesRegex(RuntimeError, "Simulated transaction failure"):
                        repository.save_backlog_agent_run(
                            incident.incident_id,
                            AgentLoopResult("completed", None, ()),
                            agent_run_id=run_id,
                            checkpoint=checkpoint,
                            plan=plan,
                        )

                self.assertEqual(repository.find_backlog_agent_checkpoint(
                    incident.incident_id, run_id,
                ), checkpoint)
                self.assertIsNone(repository.find_recovery_plan(plan.plan_id))
                with closing(database.connect()) as conn:
                    self.assertEqual(conn.execute(
                        "SELECT COUNT(*) FROM recovery_plan_event"
                    ).fetchone()[0], 0)
                    self.assertEqual(conn.execute(
                        "SELECT COUNT(*) FROM backlog_agent_run"
                    ).fetchone()[0], 0)

    def test_verification_rolls_back_when_case_storage_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(repository, "DB_PATH", Path(directory) / "test.sqlite3"):
                repository.init_db()
                result = RecoveryVerification(
                    uuid4(), "inventory-worker", 0, False,
                    "recovered", datetime.now(timezone.utc),
                )

                def fail_after_verification(conn, verification_id):
                    self.assertIsNotNone(conn.execute(
                        "SELECT verification_id FROM recovery_verification WHERE verification_id = ?",
                        (verification_id,),
                    ).fetchone())
                    raise RuntimeError("Simulated case storage failure")

                with patch.object(verification, "_remember_recovery_case", fail_after_verification):
                    with self.assertRaisesRegex(RuntimeError, "Simulated case storage failure"):
                        repository.save_recovery_verification(result)
                self.assertEqual(repository.list_recovery_verifications(result.plan_id), [])
