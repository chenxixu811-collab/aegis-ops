"""Contracts for independently scoped F04 sub-agents."""

from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from uuid import uuid4

from aegis.apps.ops.agent.multi_agent.roles import F04_CHANGE_AGENT, F04_METRICS_AGENT, F04_SUB_AGENTS
from aegis.harness.model_client import FinalDiagnosis, ToolCall
from aegis.harness.multi_agent.contracts import SubAgentRun, SubAgentSpec, SubAgentTask
from aegis.harness.runtime import AgentLoopResult


class MultiAgentContractsTest(TestCase):
    def setUp(self):
        self.spec = SubAgentSpec("reader", ("read_state",), 3, 2)
        self.task = SubAgentTask(uuid4(), uuid4(), uuid4(), "Test incident", "order-api")
        now = datetime.now(timezone.utc)
        self.run = SubAgentRun(uuid4(), self.task, self.spec, now, now + timedelta(seconds=2),
                               AgentLoopResult("completed", FinalDiagnosis("Observed"), ()))

    def test_invalid_role_and_tool_permissions(self):
        for changes in ({"role": " "}, {"allowed_tools": ()}, {"allowed_tools": ("",)},
                        {"allowed_tools": ("x", "x")}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(self.spec, **changes)

    def test_invalid_budgets(self):
        for changes in ({"max_model_turns": 0}, {"max_tool_calls": -1},
                        {"max_model_turns": True}, {"max_tool_calls": 2.5}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(self.spec, **changes)

    def test_task_builds_independent_empty_context(self):
        first, second = self.task.to_model_request(), self.task.to_model_request()
        self.assertIsNot(first, second)
        changed = replace(first, tool_calls=(ToolCall(call_id="c1", name="read_state", arguments={}),))
        self.assertEqual(len(changed.tool_calls), 1)
        self.assertEqual(second.tool_calls, ())
        self.assertEqual(second.tool_results, ())
        self.assertEqual(second.historical_cases, ())
        self.assertEqual(second.tools, ())
        self.assertEqual(second.affected_service, self.task.affected_service)

    def test_role_and_task_are_frozen(self):
        with self.assertRaises(FrozenInstanceError):
            self.spec.max_tool_calls = 100
        with self.assertRaises(FrozenInstanceError):
            self.task.affected_service = "inventory-worker"

    def test_run_parent_elapsed_and_completion(self):
        self.assertEqual(self.run.parent_run_id, self.task.parent_run_id)
        self.assertEqual(self.run.elapsed_seconds, 2)
        self.assertTrue(self.run.completed)
        for result in (AgentLoopResult("budget_exhausted", None, ()),
                       AgentLoopResult("duplicate_call_id", None, ()),
                       AgentLoopResult("completed", FinalDiagnosis("Unsafe", suggested_action="rollback_order_config"), ())):
            self.assertFalse(replace(self.run, result=result).completed)

    def test_f04_roles_partition_tools_and_budgets(self):
        self.assertEqual(F04_SUB_AGENTS, (F04_METRICS_AGENT, F04_CHANGE_AGENT))
        self.assertEqual(set(F04_METRICS_AGENT.allowed_tools), {"read_order_config_metrics", "read_connection_pool"})
        self.assertEqual(set(F04_CHANGE_AGENT.allowed_tools), {"read_order_config_history", "analyze_service_logs"})
        self.assertTrue(set(F04_METRICS_AGENT.allowed_tools).isdisjoint(F04_CHANGE_AGENT.allowed_tools))
        self.assertEqual(sum(role.max_model_turns for role in F04_SUB_AGENTS), 6)
        self.assertEqual(sum(role.max_tool_calls for role in F04_SUB_AGENTS), 4)
