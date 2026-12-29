"""Deterministic memory budget and identity guardrails."""

from dataclasses import replace
from unittest import TestCase
from uuid import uuid4

from aegis.harness.memory import (
    MAX_MEMORY_ENTRIES,
    HistoricalCaseContext,
    MemoryContext,
    MemoryFact,
    validate_memory_snapshot,
)
from aegis.harness.multi_agent.contracts import SubAgentTask


class MemoryGuardrailsTest(TestCase):
    def setUp(self):
        self.memory = MemoryContext(
            "f04-recovery:1", "f04", "Verified rollback",
            "2026-12-28T16:02:08+00:00", (MemoryFact("version", 3),),
        )
        self.legacy = HistoricalCaseContext(
            1, "Backlog", "Worker paused", "resume_consumption", "Verified fault",
            0, "2026-12-28T16:00:00+00:00",
        )

    def test_empty_and_mixed_snapshot_accepted(self):
        validate_memory_snapshot(())
        validate_memory_snapshot((self.memory, self.legacy))
        validate_memory_snapshot((replace(self.memory, memory_id="1"), self.legacy))

    def test_duplicate_identity_rejected_even_when_content_differs(self):
        for entries in (
            (self.memory, replace(self.memory, summary="Other summary")),
            (self.legacy, replace(self.legacy, plan_reason="Other reason")),
        ):
            with self.subTest(entries=entries), self.assertRaisesRegex(ValueError, "Duplicate memory identity"):
                validate_memory_snapshot(entries)

    def test_invalid_container_and_entry_types_rejected(self):
        with self.assertRaisesRegex(ValueError, "tuple"):
            validate_memory_snapshot([self.memory])
        for value in (None, {}, "unstructured"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "Invalid memory entry type"):
                validate_memory_snapshot((value,))

    def test_entry_budget_boundary(self):
        entries = tuple(replace(self.memory, memory_id=f"case-{i}") for i in range(MAX_MEMORY_ENTRIES))
        validate_memory_snapshot(entries)
        with self.assertRaisesRegex(ValueError, "Memory entry limit exceeded"):
            validate_memory_snapshot(entries + (replace(self.memory, memory_id="extra"),))

    def test_byte_budget_counts_utf8_not_characters(self):
        def large_memory(char):
            return replace(self.memory, summary=char * 2000,
                           facts=tuple(MemoryFact(f"fact-{i}", char * 1000) for i in range(16)))
        validate_memory_snapshot((large_memory("a"),))
        with self.assertRaisesRegex(ValueError, "Memory byte budget exceeded"):
            validate_memory_snapshot((large_memory("\u4e2d"),))

    def test_invalid_legacy_memory_rejected(self):
        for changes in ({"case_id": True}, {"case_id": 0}, {"pending_tasks_after": -1},
                        {"pending_tasks_after": False}, {"incident_summary": []}):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "Invalid legacy memory"):
                validate_memory_snapshot((replace(self.legacy, **changes),))

    def test_independent_task_rejects_invalid_snapshot(self):
        task = SubAgentTask(uuid4(), uuid4(), uuid4(), "Investigate", "order-api", (self.memory,))
        self.assertEqual(task.to_model_request().historical_cases, (self.memory,))
        invalid = replace(task, historical_cases=(self.memory, self.memory))
        with self.assertRaisesRegex(ValueError, "Duplicate memory identity"):
            invalid.to_model_request()
