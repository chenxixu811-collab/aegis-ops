"""Verify delegated runtime isolation without making live model requests."""

from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from pydantic import BaseModel

from aegis.apps.ops.agent.model_factory import create_order_config_sub_agent_model
from aegis.apps.ops.agent.multi_agent.roles import F04_CHANGE_AGENT, F04_METRICS_AGENT
from aegis.harness.model_client import FinalDiagnosis, ModelTimeoutError, ToolCall
from aegis.harness.multi_agent.contracts import SubAgentSpec, SubAgentTask
from aegis.harness.multi_agent.runtime import run_sub_agent
from aegis.harness.tools import ToolRegistry


class ReadArguments(BaseModel):
    service: str


class SubAgentRuntimeTest(TestCase):
    def setUp(self):
        self.task = SubAgentTask(uuid4(), uuid4(), uuid4(), "configuration failure", "order-api")
        self.spec = SubAgentSpec("reader", ("read",), 3, 2)
        self.registry = ToolRegistry()
        self.handler = Mock(return_value={"value": 1})
        self.registry.register_read_only(
            "read", self.handler, description="Read evidence", parameters=ReadArguments,
            scoped_arguments={"service": "order-api"},
        )

    @staticmethod
    def call(call_id="one", name="read", service="order-api"):
        return ToolCall(call_id=call_id, name=name, arguments={"service": service})

    def test_completed_run_and_context_isolation(self):
        model = Mock()
        model.decide.side_effect = [self.call(), FinalDiagnosis("observed", ("one",))] * 2
        first = run_sub_agent(self.task, self.spec, model, self.registry)
        second = run_sub_agent(replace(self.task, task_id=uuid4()), self.spec, model, self.registry)
        self.assertTrue(first.completed and second.completed)
        self.assertNotEqual(first.agent_run_id, second.agent_run_id)
        self.assertEqual(first.parent_run_id, second.parent_run_id)
        self.assertGreaterEqual(first.elapsed_seconds, 0)
        requests = [call.args[0] for call in model.decide.call_args_list]
        for request in (requests[0], requests[2]):
            self.assertEqual(request.tool_calls, ())
            self.assertEqual(request.tool_results, ())
            self.assertEqual(request.historical_cases, ())
            self.assertEqual(tuple(tool.name for tool in request.tools), ("read",))
        self.assertEqual(requests[1].tool_results[0].output, {"value": 1})
        self.assertEqual(requests[3].tool_results[0].call_id, "one")
        self.assertEqual(self.handler.call_count, 2)

    def test_permission_mismatch_prevents_model_execution(self):
        model = Mock()
        for allowed in (("read", "missing"), ("missing",)):
            with self.subTest(allowed=allowed), self.assertRaisesRegex(ValueError, "permissions mismatch"):
                run_sub_agent(self.task, replace(self.spec, allowed_tools=allowed), model, self.registry)
        empty_registry = ToolRegistry()
        with self.assertRaisesRegex(ValueError, "permissions mismatch"):
            run_sub_agent(self.task, self.spec, model, empty_registry)
        model.decide.assert_not_called()
        self.handler.assert_not_called()

    def test_unauthorized_and_cross_service_calls_blocked(self):
        write = Mock()
        self.registry.register("write", write)
        model = Mock()
        model.decide.side_effect = [self.call("one", "write"), self.call("two", service="other"), FinalDiagnosis("no evidence")]
        result = run_sub_agent(self.task, self.spec, model, self.registry)
        self.assertEqual([r.error.code for r in result.result.tool_results], ["tool_not_available", "out_of_scope"])
        write.assert_not_called()
        self.handler.assert_not_called()

    def test_tool_budget_enforced(self):
        model = Mock()
        model.decide.side_effect = [self.call("one"), self.call("two"), self.call("three")]
        result = run_sub_agent(self.task, self.spec, model, self.registry)
        self.assertEqual(result.result.status, "budget_exhausted")
        self.assertFalse(result.completed)
        self.assertEqual(self.handler.call_count, 2)
        self.assertEqual(model.decide.call_count, 3)

    def test_model_turn_budget_enforced(self):
        model = Mock()
        model.decide.return_value = self.call()
        result = run_sub_agent(self.task, replace(self.spec, max_model_turns=1), model, self.registry)
        self.assertEqual(result.result.status, "budget_exhausted")
        model.decide.assert_called_once()
        self.handler.assert_called_once()

    def test_duplicate_call_id_rejected(self):
        model = Mock()
        model.decide.return_value = self.call()
        result = run_sub_agent(self.task, self.spec, model, self.registry)
        self.assertEqual(result.result.status, "duplicate_call_id")
        self.assertFalse(result.completed)
        self.handler.assert_called_once()

    def test_suggested_recovery_not_treated_as_completed(self):
        model = Mock()
        model.decide.return_value = FinalDiagnosis("unsafe", suggested_action="rollback")
        result = run_sub_agent(self.task, self.spec, model, self.registry)
        self.assertFalse(result.completed)
        self.handler.assert_not_called()

    def test_factory_prompts_and_action_permissions(self):
        metrics = create_order_config_sub_agent_model(F04_METRICS_AGENT.role)
        changes = create_order_config_sub_agent_model(F04_CHANGE_AGENT.role)
        self.assertNotEqual(metrics.system_prompt, changes.system_prompt)
        for model, own, other in ((metrics, F04_METRICS_AGENT, F04_CHANGE_AGENT), (changes, F04_CHANGE_AGENT, F04_METRICS_AGENT)):
            self.assertIn("json", model.system_prompt.lower())
            self.assertEqual(model.allowed_actions, frozenset())
            for name in own.allowed_tools:
                self.assertIn(name, model.system_prompt)
            for name in other.allowed_tools:
                self.assertNotIn(name, model.system_prompt)
        with self.assertRaisesRegex(ValueError, "Unsupported sub-agent role"):
            create_order_config_sub_agent_model("unknown")

    def test_expired_deadline_stops_before_model(self):
        model = Mock()
        with patch("aegis.harness.runtime.monotonic", return_value=10.0):
            run = run_sub_agent(self.task, self.spec, model, self.registry, deadline=10.0)
        self.assertEqual(run.result.status, "timed_out")
        self.assertFalse(run.completed)
        model.decide.assert_not_called()
        self.handler.assert_not_called()

    def test_late_model_decisions_are_discarded(self):
        for decision in (self.call(), FinalDiagnosis("late diagnosis")):
            with self.subTest(decision=decision):
                model = Mock()
                model.decide.return_value = decision
                with patch("aegis.harness.runtime.monotonic", side_effect=[9.0, 10.0]):
                    run = run_sub_agent(self.task, self.spec, model, self.registry, deadline=10.0)
                self.assertEqual(run.result.status, "timed_out")
                self.assertIsNone(run.result.diagnosis)
                self.assertEqual(run.result.tool_calls, ())
        self.handler.assert_not_called()

    def test_tool_return_after_deadline_retains_evidence(self):
        model = Mock()
        model.decide.return_value = self.call()
        with patch("aegis.harness.runtime.monotonic", side_effect=[1.0, 2.0, 3.0, 10.0]):
            run = run_sub_agent(self.task, self.spec, model, self.registry, deadline=10.0)
        self.assertEqual(run.result.status, "timed_out")
        self.assertEqual(len(run.result.tool_calls), 1)
        self.assertEqual(run.result.tool_results[0].output, {"value": 1})
        model.decide.assert_called_once()
        self.handler.assert_called_once()

    def test_provider_timeout_retains_previous_evidence(self):
        model = Mock()
        model.decide.side_effect = [self.call(), ModelTimeoutError("provider timeout")]
        with patch("aegis.harness.runtime.monotonic", return_value=1.0):
            run = run_sub_agent(self.task, self.spec, model, self.registry, deadline=10.0)
        self.assertEqual(run.result.status, "timed_out")
        self.assertEqual(len(run.result.tool_results), 1)
        self.assertIsNone(run.result.diagnosis)
        self.assertEqual(model.decide.call_count, 2)

    def test_without_deadline_preserves_legacy_timeout_exception(self):
        model = Mock()
        model.decide.side_effect = ModelTimeoutError("provider timeout")
        with self.assertRaises(ModelTimeoutError):
            run_sub_agent(self.task, self.spec, model, self.registry)
