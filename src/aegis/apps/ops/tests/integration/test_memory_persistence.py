"""Memory snapshot integration with SQLite, trace schemas and model transport."""

import json
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from aegis.apps.ops import repository
from aegis.apps.ops.domain import Incident
from aegis.apps.ops.persistence.agent_runs import AgentCheckpointConflictError
from aegis.apps.ops.schemas import BacklogAgentTraceResponse
from aegis.harness.deepseek_client import DeepSeekModelClient
from aegis.harness.memory import HistoricalCaseContext, MemoryContext, MemoryFact
from aegis.harness.model_client import FinalDiagnosis, ModelRequest
from aegis.harness.runtime import AgentCheckpoint, AgentLoopResult


class MemoryPersistenceTest(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(repository, "DB_PATH", Path(directory) / "memory.sqlite3"))
        repository.init_db()
        self.incident = Incident(uuid4(), "inventory-worker", "Test incident")
        repository.save_incident(self.incident)
        self.run_id = uuid4()
        self.memory = MemoryContext(
            "case-2", "f04", "Verified rollback", "2026-12-28T16:02:08+00:00",
            (MemoryFact("version", 3), MemoryFact("verified", True)),
        )
        self.legacy = HistoricalCaseContext(
            1, "Backlog", "Worker paused", "resume_consumption", "Verified fault",
            0, "2026-12-28T16:00:00+00:00",
        )
        self.checkpoint = AgentCheckpoint(3, 2, (), (), (self.legacy, self.memory))
        repository.save_backlog_agent_checkpoint(
            self.incident.incident_id, self.run_id, self.checkpoint,
        )

    def test_mixed_memory_checkpoint_roundtrip(self):
        restored = repository.find_backlog_agent_checkpoint(self.incident.incident_id, self.run_id)
        self.assertEqual(restored, self.checkpoint)
        self.assertIsInstance(restored.historical_cases[0], HistoricalCaseContext)
        self.assertIsInstance(restored.historical_cases[1], MemoryContext)
        self.assertIs(type(restored.historical_cases[1].facts[1].value), bool)

    def test_checkpoint_update_cannot_replace_memory(self):
        attempted = replace(self.checkpoint, remaining_model_turns=2, historical_cases=())
        with self.assertRaises(AgentCheckpointConflictError):
            repository.save_backlog_agent_checkpoint(self.incident.incident_id, self.run_id, attempted)
        self.assertEqual(
            repository.find_backlog_agent_checkpoint(self.incident.incident_id, self.run_id),
            self.checkpoint,
        )
        advanced = replace(self.checkpoint, remaining_model_turns=2)
        repository.save_backlog_agent_checkpoint(self.incident.incident_id, self.run_id, advanced)
        self.assertEqual(repository.find_backlog_agent_checkpoint(self.incident.incident_id, self.run_id), advanced)

    def test_trace_schema_preserves_memory_before_and_after_finalization(self):
        def check_trace(expected_status):
            trace = repository.find_backlog_agent_trace(self.incident.incident_id, self.run_id)
            response = BacklogAgentTraceResponse.model_validate(trace)
            self.assertEqual(response.status, expected_status)
            self.assertEqual(response.historical_cases, [self.legacy, self.memory])
            payload = json.loads(response.model_dump_json())
            self.assertEqual(payload["historical_cases"], json.loads(json.dumps([
                asdict(self.legacy), asdict(self.memory),
            ])))

        check_trace("in_progress")
        repository.save_backlog_agent_run(
            self.incident.incident_id, AgentLoopResult("completed", FinalDiagnosis("Done"), ()),
            agent_run_id=self.run_id, checkpoint=self.checkpoint,
        )
        self.assertIsNone(repository.find_backlog_agent_checkpoint(self.incident.incident_id, self.run_id))
        check_trace("completed")

    def test_deepseek_receives_structured_and_legacy_memory(self):
        with patch.dict("os.environ", {
            "DEEPSEEK_API_KEY": "test-key", "DEEPSEEK_BASE_URL": "http://example.invalid",
            "DEEPSEEK_MODEL": "test-model", "DEEPSEEK_TIMEOUT_SECONDS": "10",
            "DEEPSEEK_MAX_RETRIES": "0",
        }), patch("aegis.harness.deepseek_client.OpenAI") as openai_class:
            client = openai_class.return_value.__enter__.return_value
            client.chat.completions.create.return_value = SimpleNamespace(choices=[
                SimpleNamespace(message=SimpleNamespace(tool_calls=None, content=json.dumps({
                    "summary": "No current evidence", "evidence_call_ids": [], "suggested_action": None,
                }))),
            ])
            model = DeepSeekModelClient(system_prompt="Return JSON.")
            result = model.decide(ModelRequest(
                "Investigate", "order-api", (), historical_cases=self.checkpoint.historical_cases,
            ))
            self.assertIsInstance(result, FinalDiagnosis)
            messages = client.chat.completions.create.call_args.kwargs["messages"]
            data = json.loads(messages[1]["content"])
            self.assertEqual(data["historical_cases"], json.loads(json.dumps([
                asdict(self.legacy), asdict(self.memory),
            ])))
            self.assertEqual(result.evidence_call_ids, ())
