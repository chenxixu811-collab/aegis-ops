"""F04 trace persistence and separation from F02 recovery evidence."""

import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from aegis.apps.ops import repository
from aegis.apps.ops.domain import Incident, OrderConfigDiagnosis
from aegis.harness.model_client import FinalDiagnosis, ToolCall, ToolResult
from aegis.harness.runtime import AgentLoopResult


class F04TracePersistenceTest(TestCase):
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

    def _save(self, verified=True, **kwargs):
        repository.save_order_config_agent_run(
            kwargs.pop("incident_id", self.incident.incident_id),
            kwargs.pop("run", self.run),
            agent_run_id=kwargs.pop("agent_run_id", self.run_id),
            validated_skill_ids=kwargs.pop("validated_skill_ids", ("f04",)),
            verified_diagnosis=self.verified if verified is True else verified,
            **kwargs,
        )

    def _read(self):
        return repository.find_order_config_agent_trace(self.incident.incident_id, self.run_id)

    def test_save_and_replay_confirmed_trace(self):
        self._save()
        repository.init_db()
        trace = self._read()
        self.assertTrue(trace["confirmed"])
        self.assertEqual(trace["validated_skill_ids"], ["f04"])
        self.assertEqual(trace["verified_diagnosis"]["faulty_version"], 2)
        self.assertEqual(trace["verified_diagnosis"]["rollback_version"], 1)
        self.assertEqual(trace["tool_results"][0]["output"]["current_version"], 2)

    def test_unconfirmed_trace_preserved(self):
        self._save(None)
        trace = self._read()
        self.assertFalse(trace["confirmed"])
        self.assertIsNone(trace["verified_diagnosis"])

    def test_cross_incident_and_f02_trace_are_not_visible(self):
        self._save()
        self.assertIsNone(repository.find_order_config_agent_trace(uuid4(), self.run_id))
        self.assertIsNone(repository.find_order_agent_trace(self.incident.incident_id, self.run_id))

    def test_wrong_skill_or_verified_incident_rejected(self):
        with self.assertRaises(ValueError):
            self._save(validated_skill_ids=("f02",))
        with self.assertRaises(ValueError):
            self._save(replace(self.verified, incident_id=uuid4()))
        self.assertIsNone(self._read())

    def test_missing_incident_rejected(self):
        with self.assertRaises(ValueError):
            self._save(None, incident_id=uuid4())

    def test_run_identity_cannot_be_overwritten(self):
        self._save()
        with self.assertRaises(sqlite3.IntegrityError):
            self._save(None)
        self.assertTrue(self._read()["confirmed"])
