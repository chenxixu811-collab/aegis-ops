from unittest import TestCase
from unittest.mock import Mock
from uuid import uuid4

from aegis.apps.ops.agent.tools import build_incident_tool_registry
from aegis.apps.ops.domain import Incident
from aegis.apps.ops.metrics import MetricsReader
from aegis.harness.model_client import (
    FinalDiagnosis,
    ModelClient,
    ModelRequest,
    ToolCall,
)
from aegis.harness.runtime import run_agent_loop


class FixedModelClient:
    def decide(self, request: ModelRequest) -> ToolCall:
        return ToolCall(
            call_id="call-1",
            name="read_pending_tasks",
            arguments={"service": request.affected_service},
        )


class AgentContractTest(TestCase):
    def setUp(self):
        self.incident = Incident(
            incident_id=uuid4(),
            affected_service="inventory-worker",
            summary="Inventory backlog is above threshold",
        )
        self.metrics = Mock(spec=MetricsReader)
        self.metrics.get_pending_tasks.return_value = 6
        self.metrics.is_consumption_paused.return_value = True
        self.registry = build_incident_tool_registry(self.incident, self.metrics)
        
    def test_fixed_model_requests_pending_tasks(self):
        model: ModelClient = FixedModelClient()
        request = ModelRequest(
            incident_summary="Inventory backlog",
            affected_service="inventory-worker",
            tools=(),
        )

        call = model.decide(request)

        self.assertIsInstance(call, ToolCall)
        self.assertEqual(call.call_id, "call-1")
        self.assertEqual(call.name, "read_pending_tasks")
        self.assertEqual(call.arguments, {"service": "inventory-worker"})
        
    def test_executes_read_only_tools_for_incident_service(self):
        self.assertEqual(
            {tool.name for tool in self.registry.model_tools()},
            {"read_pending_tasks", "read_consumption_paused"},
        )

        cases = [
            ("pending-1", "read_pending_tasks", 6),
            ("paused-1", "read_consumption_paused", True),
        ]
        for call_id, name, expected in cases:
            with self.subTest(tool=name):
                call = ToolCall(
                    call_id=call_id,
                    name=name,
                    arguments={"service": "inventory-worker"},
                )
                result = self.registry.execute_model_call(call)

                self.assertEqual(result.call_id, call_id)
                self.assertIsNone(result.error)
                self.assertEqual(result.output, expected)

        self.metrics.get_pending_tasks.assert_called_once_with(
            service="inventory-worker"
        )
        self.metrics.is_consumption_paused.assert_called_once_with(
            service="inventory-worker"
        )
    
    def test_rejects_invalid_calls_without_reading_metrics(self):
        restore = Mock()
        self.registry.register("resume_worker", restore)

        cases = [
            ("read_pending_tasks", {}, "invalid_arguments"),
            (
                "read_pending_tasks",
                {"service": "order-api"},
                "out_of_scope",
            ),
            ("unknown_tool", {}, "tool_not_available"),
            ("resume_worker", {}, "tool_not_available"),
        ]
        for name, arguments, expected_code in cases:
            with self.subTest(tool=name, arguments=arguments):
                call = ToolCall(
                    call_id="rejected-1",
                    name=name,
                    arguments=arguments,
                )
                result = self.registry.execute_model_call(call)

                self.assertEqual(result.call_id, call.call_id)
                self.assertIsNotNone(result.error)
                self.assertEqual(result.error.code, expected_code)

        self.metrics.get_pending_tasks.assert_not_called()
        self.metrics.is_consumption_paused.assert_not_called()
        restore.assert_not_called()
    
    def test_agent_loop_passes_tool_results_to_next_model_turn(self):
        model = Mock(spec=ModelClient)
        diagnosis = FinalDiagnosis(
            summary="There are 6 pending tasks and consumption is paused.",
            evidence_call_ids=("call-1", "call-2"),
        )
        model.decide.side_effect = [
            ToolCall(
                call_id="call-1",
                name="read_pending_tasks",
                arguments={"service": "inventory-worker"},
            ),
            ToolCall(
                call_id="call-2",
                name="read_consumption_paused",
                arguments={"service": "inventory-worker"},
            ),
            diagnosis,
        ]

        request = ModelRequest(
            incident_summary="Inventory backlog",
            affected_service="inventory-worker",
            tools=(),
        )
        result = run_agent_loop(
            model, self.registry, request,
            max_model_turns=3, max_tool_calls=2,
        )

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.diagnosis, diagnosis)
        self.assertEqual(model.decide.call_count, 3)

        requests = [call.args[0] for call in model.decide.call_args_list]
        self.assertEqual(requests[0].tool_results, ())
        self.assertEqual(requests[1].tool_results, result.tool_results[:1])
        self.assertEqual(requests[2].tool_results, result.tool_results)
        self.assertEqual(
            [(item.call_id, item.output) for item in result.tool_results],
            [("call-1", 6), ("call-2", True)],
        )

    def test_agent_loop_stops_at_its_limits(self):
        request = ModelRequest(
            incident_summary="Inventory backlog",
            affected_service="inventory-worker",
            tools=(),
        )
        first_call = ToolCall(
            call_id="call-1",
            name="read_pending_tasks",
            arguments={"service": "inventory-worker"},
        )
        second_call = ToolCall(
            call_id="call-2",
            name="read_consumption_paused",
            arguments={"service": "inventory-worker"},
        )

        cases = [
            (1, 2, second_call, "budget_exhausted", 1),
            (3, 1, second_call, "budget_exhausted", 2),
            (3, 2, first_call, "duplicate_call_id", 2),
        ]

        for turns, calls, next_call, expected_status, expected_turns in cases:
            with self.subTest(turns=turns, calls=calls, status=expected_status):
                self.metrics.reset_mock()
                model = Mock(spec=ModelClient)
                model.decide.side_effect = [first_call, next_call]

                result = run_agent_loop(
                    model, self.registry, request,
                    max_model_turns=turns, max_tool_calls=calls,
                )

                self.assertEqual(result.status, expected_status)
                self.assertIsNone(result.diagnosis)
                self.assertEqual(model.decide.call_count, expected_turns)
                self.assertEqual(len(result.tool_results), 1)
                self.assertEqual(result.tool_calls, (first_call,))
                self.assertEqual(result.tool_results[0].call_id, first_call.call_id)
                self.metrics.get_pending_tasks.assert_called_once_with(
                    service="inventory-worker"
                )
                self.metrics.is_consumption_paused.assert_not_called()
