"""Deterministic acceptance tests for context budgeting. No provider network."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from aegis.apps.ops.agent.model_factory import (
    create_inventory_model_client,
    create_order_config_model_client,
    create_order_config_sub_agent_model,
    create_order_model_client,
)
from aegis.harness.context import (
    ContextBudget,
    ContextBudgetExceeded,
    ContextBudgetMiddleware,
    ContextEngine,
    estimate_json_tokens,
    estimate_model_request,
)
from aegis.harness.deepseek_client import DeepSeekModelClient
from aegis.harness.memory import MemoryContext
from aegis.harness.model_client import (
    FinalDiagnosis, ModelRequest, ToolCall, ToolDefinition, ToolResult,
)
from aegis.harness.runtime import run_agent_loop
from aegis.harness.tools import ToolRegistry


def memory(index, text="Historical recovery " * 10):
    return MemoryContext(
        memory_id=f"case-{index}",
        category="recovery",
        summary=text,
        observed_at="2026-12-29T10:00:00+00:00",
    )


def budget_for(limit):
    return ContextBudget(limit + 20, 10, 10)


def make_request():
    return ModelRequest(
        "Investigate order failure", "order-api",
        (ToolDefinition("read", "Read evidence", {"type": "object"}),),
        historical_cases=(memory(1), memory(2), memory(3)),
    )


class ContextEngineTest(TestCase):
    def test_invalid_budget_rejected(self):
        for values in ((True, 1, 0), (10, 0, 0), (10, 5, 5), (20, 5, -1)):
            with self.subTest(values=values), self.assertRaises(ValueError):
                ContextBudget(*values)

    def test_estimator_counts_utf8_and_serializes_tool_history(self):
        self.assertGreater(estimate_json_tokens("证据"), estimate_json_tokens("ab"))
        req = make_request()
        grown = replace(req,
            tool_calls=(ToolCall(call_id="x", name="read", arguments={}),),
            tool_results=(ToolResult("x", {"result": "a" * 100}),),
        )
        self.assertGreater(estimate_model_request(grown), estimate_model_request(req))

    def test_fitting_request_unchanged(self):
        request = make_request()
        count = estimate_model_request(request)
        projection = ContextEngine(budget_for(count)).project(request)
        self.assertEqual(projection.request, request)
        self.assertEqual(projection.dropped_memory_count, 0)
        self.assertEqual(projection.estimated_input_tokens, count)

    def test_longest_priority_prefix_retained(self):
        request = make_request()
        size = estimate_model_request(replace(request, historical_cases=request.historical_cases[:2]))
        projection = ContextEngine(budget_for(size)).project(request)
        self.assertEqual(projection.request.historical_cases, request.historical_cases[:2])
        self.assertEqual(projection.dropped_memory_count, 1)
        self.assertEqual(projection.estimated_input_tokens, size)
        self.assertGreater(projection.original_estimated_input_tokens, size)
        self.assertEqual(len(request.historical_cases), 3)

    def test_all_optional_history_can_be_removed(self):
        request = make_request()
        mandatory = replace(request, historical_cases=())
        projection = ContextEngine(budget_for(estimate_model_request(mandatory))).project(request)
        self.assertEqual(projection.request, mandatory)
        self.assertEqual(projection.dropped_memory_count, 3)

    def test_mandatory_evidence_overflow_fails_closed(self):
        request = make_request()
        required = estimate_model_request(replace(request, historical_cases=()))
        with self.assertRaises(ContextBudgetExceeded):
            ContextEngine(budget_for(required - 1)).project(request)

    def test_runtime_preserves_current_evidence_on_overflow(self):
        call = ToolCall(call_id="evidence-1", name="read", arguments={})
        result = ToolResult("evidence-1", {"text": "x" * 1000})
        request = replace(make_request(), tool_calls=(call,), tool_results=(result,))
        registry = ToolRegistry()
        model = Mock()
        run = run_agent_loop(
            model, registry, request,
            middlewares=(ContextBudgetMiddleware(ContextEngine(budget_for(50))),),
        )
        self.assertEqual(run.status, "budget_exhausted")
        self.assertIsNone(run.diagnosis)
        self.assertEqual(run.tool_calls, (call,))
        self.assertEqual(run.tool_results, (result,))
        model.decide.assert_not_called()

    def test_runtime_projection_retains_original_checkpoint(self):
        from pydantic import BaseModel

        class Arguments(BaseModel):
            pass

        registry = ToolRegistry()
        registry.register_read_only("read", lambda: {"data": "x" * 100}, description="read",
                                    parameters=Arguments, scoped_arguments={})
        request = replace(make_request(), tools=registry.model_tools())
        model = Mock()
        model.decide.side_effect = [
            ToolCall(call_id="read-1", name="read", arguments={}),
            FinalDiagnosis("done", ("read-1",)),
        ]
        checkpoint = Mock()
        engine = ContextEngine(
            budget_for(1),
            estimator=lambda request: 1 + len(request.historical_cases),
        )
        run = run_agent_loop(model, registry, request,
                             middlewares=(ContextBudgetMiddleware(engine),),
                             on_checkpoint=checkpoint)
        self.assertEqual(run.status, "completed")
        self.assertEqual(run.tool_results[0].output, {"data": "x" * 100})
        self.assertEqual(model.decide.call_count, 2)
        for invocation in model.decide.call_args_list:
            self.assertEqual(invocation.args[0].historical_cases, ())
        self.assertEqual(checkpoint.call_args.args[0].historical_cases, request.historical_cases)

    def test_model_boundary_overflow_also_returns_budget_exhausted(self):
        model = Mock()
        model.decide.side_effect = ContextBudgetExceeded("local budget")
        run = run_agent_loop(model, ToolRegistry(), make_request())
        self.assertEqual(run.status, "budget_exhausted")
        self.assertIsNone(run.diagnosis)

    def test_ops_factories_enable_configurable_budget(self):
        with patch.dict("os.environ", {"AEGIS_CONTEXT_TOKEN_BUDGET": "4096"}):
            for factory in (
                create_inventory_model_client,
                create_order_model_client,
                create_order_config_model_client,
                lambda: create_order_config_sub_agent_model("metrics_agent"),
                lambda: create_order_config_sub_agent_model("change_agent"),
            ):
                self.assertEqual(factory().context_budget.max_estimated_tokens, 4096)


class ProviderContextTest(TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {
            "DEEPSEEK_API_KEY": "test-only",
            "DEEPSEEK_BASE_URL": "http://example.invalid",
            "DEEPSEEK_MODEL": "test-model",
            "DEEPSEEK_TIMEOUT_SECONDS": "10",
            "DEEPSEEK_MAX_RETRIES": "0",
        }))
        self.openai = self.enterContext(patch("aegis.harness.deepseek_client.OpenAI"))
        self.client = self.openai.return_value.__enter__.return_value
        self.client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(
                content=json.dumps({"summary": "done", "evidence_call_ids": ["call-1"],
                                    "suggested_action": None}),
                tool_calls=None,
            ))],
        )
        self.request = replace(make_request(),
            tool_calls=(ToolCall(call_id="call-1", name="read", arguments={}),),
            tool_results=(ToolResult("call-1", {"count": 5}),),
        )

    def test_provider_payload_includes_prompt_and_current_evidence(self):
        model = DeepSeekModelClient(system_prompt="Return JSON.")
        reduced = replace(self.request, historical_cases=())
        model.context_budget = budget_for(model.estimate_input_tokens(reduced))
        result = model.decide(self.request)
        kwargs = self.client.chat.completions.create.call_args.kwargs
        self.assertEqual(result.evidence_call_ids, ("call-1",))
        self.assertEqual(kwargs["max_tokens"], 10)
        self.assertEqual(kwargs["messages"][0]["content"], "Return JSON.")
        self.assertEqual(json.loads(kwargs["messages"][1]["content"])["historical_cases"], [])
        self.assertEqual(kwargs["messages"][2]["tool_calls"][0]["id"], "call-1")
        self.assertEqual(json.loads(kwargs["messages"][3]["content"])["output"], {"count": 5})
        self.assertEqual(len(self.request.historical_cases), 3)

    def test_provider_estimate_includes_prompt_and_offered_schema(self):
        short = DeepSeekModelClient(system_prompt="JSON")
        long = DeepSeekModelClient(system_prompt="JSON " + "x" * 100)
        self.assertGreater(long.estimate_input_tokens(self.request), short.estimate_input_tokens(self.request))
        offered = replace(self.request, tool_calls=(), tool_results=())
        more_schema = replace(offered, tools=offered.tools + (
            ToolDefinition("other", "x" * 100, {"type": "object"}),
        ))
        self.assertGreater(short.estimate_input_tokens(more_schema), short.estimate_input_tokens(offered))

    def test_provider_overflow_does_not_create_sdk_client(self):
        model = DeepSeekModelClient(system_prompt="Return JSON.",
                                    context_budget=budget_for(1))
        with self.assertRaises(ContextBudgetExceeded):
            model.decide(self.request)
        self.openai.assert_not_called()
