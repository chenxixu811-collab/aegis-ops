"""Acceptance tests for opt-in middleware lifecycle and evidence integrity."""

from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock, patch

from pydantic import BaseModel

from aegis.harness.memory import MemoryContext
from aegis.harness.middleware import (
    AgentMiddleware,
    MiddlewareChain,
    MiddlewareContractError,
)
from aegis.harness.model_client import (
    FinalDiagnosis,
    ModelRequest,
    ToolCall,
    ToolDefinition,
    ToolResult,
)
from aegis.harness.runtime import run_agent_loop
from aegis.harness.tools import ToolRegistry


class RecordingMiddleware(AgentMiddleware):
    def __init__(self):
        self.events = []

    def on_event(self, event):
        self.events.append(event)


class StripMemory(AgentMiddleware):
    def prepare_model_request(self, request):
        return replace(request, historical_cases=())


class ServiceArguments(BaseModel):
    service: str


def make_memory(memory_id):
    return MemoryContext(
        memory_id=memory_id,
        category="recovery",
        summary="Historical example",
        observed_at="2026-12-29T10:00:00+00:00",
    )


def make_call(name="observe"):
    return ToolCall(
        call_id="call-1", name=name,
        arguments={"service": "order-api"},
    )


class MiddlewareTest(TestCase):
    def setUp(self):
        self.handler = Mock(return_value={"count": 1})
        self.registry = ToolRegistry()
        self.registry.register_read_only(
            "observe", self.handler,
            description="Read current evidence",
            parameters=ServiceArguments,
            scoped_arguments={"service": "order-api"},
        )
        self.request = ModelRequest(
            "Investigate service", "order-api", self.registry.model_tools(),
            historical_cases=(make_memory("one"), make_memory("two")),
        )

    def test_model_and_tool_event_order_and_checkpoint(self):
        observer = RecordingMiddleware()
        model = Mock()
        model.decide.side_effect = [make_call(), FinalDiagnosis("done", ("call-1",))]
        checkpoint = Mock()
        run = run_agent_loop(
            model, self.registry, self.request,
            middlewares=(observer,), on_checkpoint=checkpoint,
        )
        self.assertEqual(run.status, "completed")
        self.assertEqual(run.tool_results[0].output, {"count": 1})
        self.assertEqual(run.diagnosis.evidence_call_ids, ("call-1",))
        self.assertEqual(
            [(e.phase, e.outcome) for e in observer.events],
            [("model", "started"), ("model", "succeeded"),
             ("tool", "started"), ("tool", "succeeded"),
             ("model", "started"), ("model", "succeeded")],
        )
        self.assertTrue(all(
            e.elapsed_seconds >= 0 for e in observer.events
            if e.elapsed_seconds is not None
        ))
        checkpoint.assert_called_once()
        self.assertEqual(checkpoint.call_args.args[0].tool_results, run.tool_results)

    def test_model_projection_never_mutates_checkpoint_history(self):
        model = Mock()
        model.decide.side_effect = [make_call(), FinalDiagnosis("done", ("call-1",))]
        checkpoint = Mock()
        run_agent_loop(
            model, self.registry, self.request,
            middlewares=(StripMemory(),), on_checkpoint=checkpoint,
        )
        for call in model.decide.call_args_list:
            self.assertEqual(call.args[0].historical_cases, ())
        self.assertEqual(
            checkpoint.call_args.args[0].historical_cases,
            self.request.historical_cases,
        )
        self.assertEqual(len(self.request.historical_cases), 2)

    def test_preparers_run_in_order(self):
        seen = []
        class RemoveFirst(AgentMiddleware):
            def prepare_model_request(self, request):
                seen.append("first")
                return replace(request, historical_cases=request.historical_cases[1:])
        class InspectSecond(AgentMiddleware):
            def prepare_model_request(self, request):
                seen.append("second")
                self_request = request.historical_cases
                if tuple(entry.memory_id for entry in self_request) != ("two",):
                    raise AssertionError("Expected reduced history")
                return request
        projected = MiddlewareChain((RemoveFirst(), InspectSecond())).prepare_model_request(self.request)
        self.assertEqual(seen, ["first", "second"])
        self.assertEqual(len(projected.historical_cases), 1)

    def test_cannot_expand_scope_or_change_incident(self):
        for fields in (
            {"affected_service": "other"},
            {"incident_summary": "changed"},
            {"tools": (ToolDefinition("write", "not allowed", {}),)},
        ):
            class Bad(AgentMiddleware):
                def prepare_model_request(self, request):
                    return replace(request, **fields)
            model = Mock()
            with self.subTest(fields=fields), self.assertRaises(MiddlewareContractError):
                run_agent_loop(model, self.registry, self.request, middlewares=(Bad(),))
            model.decide.assert_not_called()
            self.handler.assert_not_called()

    def test_nested_evidence_mutation_rejected_without_changing_original(self):
        request = replace(
            self.request,
            tool_calls=(make_call(),),
            tool_results=(ToolResult("call-1", {"count": 1}),),
        )
        class Bad(AgentMiddleware):
            def prepare_model_request(self, request):
                request.tool_results[0].output["count"] = True
                return request
        with self.assertRaises(MiddlewareContractError):
            MiddlewareChain((Bad(),)).prepare_model_request(request)
        self.assertIs(type(request.tool_results[0].output["count"]), int)

    def test_history_cannot_be_fabricated_reordered_or_reintroduced(self):
        for cases in (
            (make_memory("fake"),),
            tuple(reversed(self.request.historical_cases)),
            self.request.historical_cases + self.request.historical_cases,
        ):
            class Bad(AgentMiddleware):
                def prepare_model_request(self, request):
                    return replace(request, historical_cases=cases)
            with self.subTest(cases=cases), self.assertRaises(MiddlewareContractError):
                MiddlewareChain((Bad(),)).prepare_model_request(self.request)

    def test_tool_rejection_is_failed_event_and_handler_not_called(self):
        observer = RecordingMiddleware()
        model = Mock()
        model.decide.side_effect = [make_call("unregistered"), FinalDiagnosis("done")]
        run = run_agent_loop(
            model, self.registry, self.request, middlewares=(observer,),
        )
        self.assertEqual(run.tool_results[0].error.code, "tool_not_available")
        self.handler.assert_not_called()
        failed = [e for e in observer.events if e.outcome == "failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0].error_type, "tool_not_available")

    def test_model_error_is_observed_and_preserved(self):
        observer = RecordingMiddleware()
        model = Mock()
        model.decide.side_effect = RuntimeError("private provider message")
        with self.assertRaisesRegex(RuntimeError, "private provider message"):
            run_agent_loop(model, self.registry, self.request, middlewares=(observer,))
        event = observer.events[-1]
        self.assertEqual(event.outcome, "failed")
        self.assertEqual(event.error_type, "RuntimeError")
        self.assertNotIn("private provider message", repr(event))

    def test_observer_failure_does_not_change_execution_or_leak_details(self):
        class BrokenObserver(AgentMiddleware):
            def on_event(self, event):
                raise RuntimeError("private observer detail")
        observer = RecordingMiddleware()
        model = Mock()
        model.decide.return_value = FinalDiagnosis("done")
        with patch("aegis.harness.middleware.logger") as logger:
            run = run_agent_loop(
                model, self.registry, self.request,
                middlewares=(BrokenObserver(), observer),
            )
        self.assertEqual(run.status, "completed")
        self.assertEqual(len(observer.events), 2)
        self.assertEqual(logger.warning.call_count, 2)
        self.assertNotIn("private observer detail", repr(logger.warning.call_args_list))

    def test_no_middleware_keeps_default_behavior(self):
        model = Mock()
        model.decide.return_value = FinalDiagnosis("done")
        result = run_agent_loop(model, self.registry, self.request)
        self.assertEqual(result.status, "completed")
        self.assertEqual(model.decide.call_args.args[0], self.request)
