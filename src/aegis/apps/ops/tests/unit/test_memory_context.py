"""Contract and runtime tests for reusable historical memory."""

import json
from dataclasses import FrozenInstanceError, asdict, replace
from unittest import TestCase
from unittest.mock import Mock

from pydantic import BaseModel

from aegis.harness.memory import (
    HistoricalCaseContext,
    MemoryContext,
    MemoryFact,
    deserialize_memory_entry,
)
from aegis.harness.model_client import (
    FinalDiagnosis,
    HistoricalCaseContext as LegacyImport,
    ModelClient,
    ModelRequest,
    ToolCall,
)
from aegis.harness.runtime import run_agent_loop
from aegis.harness.tools import ToolRegistry


class ReadParameters(BaseModel):
    service: str


class MemoryContextTest(TestCase):
    def setUp(self):
        self.memory = MemoryContext(
            memory_id="f04-case-1",
            category="f04",
            summary="A previous configuration rollback was verified.",
            observed_at="2026-12-28T16:02:08+00:00",
            facts=(
                MemoryFact("recovered_version", 3),
                MemoryFact("verified", True),
                MemoryFact("duration", 0.25),
                MemoryFact("optional", None),
                MemoryFact("target", "inventory-worker"),
            ),
        )
        self.legacy = HistoricalCaseContext(
            1, "Backlog", "Worker paused", "resume_consumption",
            "Verified fault", 0, "2026-12-28T16:00:00+00:00",
        )

    def test_legacy_import_preserves_identity(self):
        self.assertIs(LegacyImport, HistoricalCaseContext)

    def test_context_and_facts_are_immutable(self):
        with self.assertRaises(FrozenInstanceError):
            self.memory.summary = "Changed"
        with self.assertRaises(FrozenInstanceError):
            self.memory.facts[0].value = 99

    def test_invalid_fact_is_rejected(self):
        for name, value in (
            (" ", 1), ("x" * 101, 1), ("x", []),
            ("x", {}), ("x", float("nan")), ("x", float("inf")),
            ("x", "a" * 1001),
        ):
            with self.subTest(name=name, value=value):
                with self.assertRaises(ValueError):
                    MemoryFact(name, value)

    def test_invalid_context_is_rejected(self):
        for changes in (
            {"memory_id": ""}, {"category": "x" * 65},
            {"summary": "x" * 2001},
            {"observed_at": "2026-12-28T16:02:08"},
            {"observed_at": "invalid"},
            {"facts": [MemoryFact("x", 1)]},
            {"facts": (MemoryFact("x", 1), MemoryFact("x", 2))},
            {"facts": tuple(MemoryFact(str(i), i) for i in range(17))},
        ):
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    replace(self.memory, **changes)

    def test_generic_json_roundtrip_preserves_fact_types(self):
        decoded = deserialize_memory_entry(json.loads(json.dumps(asdict(self.memory))))
        self.assertEqual(decoded, self.memory)
        self.assertIsInstance(decoded, MemoryContext)
        self.assertIsInstance(decoded.facts, tuple)
        for source, restored in zip(self.memory.facts, decoded.facts, strict=True):
            self.assertIsInstance(restored, MemoryFact)
            self.assertIs(type(restored.value), type(source.value))

    def test_legacy_json_roundtrip(self):
        decoded = deserialize_memory_entry(json.loads(json.dumps(asdict(self.legacy))))
        self.assertIsInstance(decoded, HistoricalCaseContext)
        self.assertEqual(decoded, self.legacy)

    def test_invalid_memory_payload_rejected(self):
        for payload in (
            [], {**asdict(self.memory), "unexpected": True},
            {**asdict(self.memory), "observed_at": "invalid"},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    deserialize_memory_entry(payload)

    def test_runtime_preserves_memory_across_turns_and_resume(self):
        registry = ToolRegistry()
        reader = Mock(return_value=4)
        registry.register_read_only(
            "read_state", reader, description="Read current state",
            parameters=ReadParameters, scoped_arguments={"service": "order-api"},
        )
        model = Mock(spec=ModelClient)
        diagnosis = FinalDiagnosis("Current evidence collected", ("read-1",))
        model.decide.side_effect = [
            ToolCall(call_id="read-1", name="read_state", arguments={"service": "order-api"}),
            diagnosis,
        ]
        memories = (self.legacy, self.memory)
        request = ModelRequest("Investigate", "order-api", (), historical_cases=memories)
        checkpoints = []
        result = run_agent_loop(
            model, registry, request, max_model_turns=3, max_tool_calls=1,
            on_checkpoint=checkpoints.append,
        )
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(checkpoints), 1)
        self.assertEqual(checkpoints[0].historical_cases, memories)
        for call in model.decide.call_args_list:
            self.assertEqual(call.args[0].historical_cases, memories)
        resumed_model = Mock(spec=ModelClient)
        resumed_model.decide.return_value = diagnosis
        resumed = run_agent_loop(
            resumed_model, registry, replace(request, historical_cases=()),
            checkpoint=checkpoints[0],
        )
        self.assertEqual(resumed.status, "completed")
        resumed_request = resumed_model.decide.call_args.args[0]
        self.assertEqual(resumed_request.historical_cases, memories)
        self.assertEqual(resumed_request.tool_results, result.tool_results)
        reader.assert_called_once_with(service="order-api")
