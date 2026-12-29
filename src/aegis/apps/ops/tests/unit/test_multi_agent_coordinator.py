"""Coordinator dispatch, budget enforcement and failure isolation."""

from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from aegis.apps.ops.agent.multi_agent.coordinator import run_f04_multi_agent
from aegis.apps.ops.agent.multi_agent.roles import F04_SUB_AGENTS
from aegis.apps.ops.agent.multi_agent.tool_scopes import build_f04_sub_agent_registries
from aegis.apps.ops.domain import ConnectionPoolSnapshot, Incident, OrderConfigWindow
from aegis.harness.model_client import FinalDiagnosis, ToolCall
from aegis.harness.multi_agent.coordinator import run_coordinator
from aegis.harness.multi_agent.evidence import audit_sub_agent_evidence


class MultiAgentCoordinatorTest(TestCase):
    def setUp(self):
        self.incident = Incident(uuid4(), "order-api", "F04 config fault")
        self.metrics, self.config, self.logs = Mock(), Mock(), Mock()
        now = datetime.now(timezone.utc)
        self.metrics.get_connection_pool_snapshot.return_value = ConnectionPoolSnapshot(now, 4, 0, 0, 4)
        self.metrics.get_order_config_window.return_value = OrderConfigWindow(
            now - timedelta(seconds=55), now, 2, False, 3, 3, now - timedelta(seconds=10),
        )
        self.config.read_order_config_history.return_value = {"service": "order-api"}
        self.logs.analyze_service_logs.return_value = {"service": "order-api"}
        self.registries = build_f04_sub_agent_registries(self.incident, self.metrics, self.config, self.logs)
        self.models = {}
        for spec in F04_SUB_AGENTS:
            model = Mock()
            model.decide.side_effect = [
                ToolCall(call_id=f"{i}", name=name, arguments={"service": "order-api"})
                for i, name in enumerate(spec.allowed_tools)
            ] + [FinalDiagnosis("observed", ("0", "1"))]
            self.models[spec.role] = model
        self.factory = Mock(side_effect=self.models.__getitem__)

    def run_business(self):
        return run_f04_multi_agent(self.incident, self.metrics, self.config, self.logs, model_factory=self.factory)

    def run_generic(self, **changes):
        args = dict(incident_id=self.incident.incident_id, incident_summary=self.incident.summary,
                    affected_service="order-api", specs=F04_SUB_AGENTS, registries=self.registries,
                    model_factory=self.factory, max_total_model_turns=6, max_total_tool_calls=4)
        return run_coordinator(**(args | changes))

    def test_full_business_dispatch(self):
        result = self.run_business()
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.incident_id, self.incident.incident_id)
        self.assertGreaterEqual(result.elapsed_seconds, 0)
        self.assertEqual([o.spec for o in result.outcomes], list(F04_SUB_AGENTS))
        self.assertEqual(len({o.task.task_id for o in result.outcomes}), 2)
        self.assertEqual(len({o.run.agent_run_id for o in result.outcomes}), 2)
        for outcome in result.outcomes:
            self.assertEqual(outcome.task.parent_run_id, result.coordinator_run_id)
            self.assertEqual(outcome.run.task, outcome.task)
            self.assertEqual(outcome.task.incident_id, self.incident.incident_id)
            self.assertEqual(outcome.task.affected_service, "order-api")
            self.assertEqual(len(outcome.run.result.tool_results), 2)
            self.assertTrue(all(r.error is None for r in outcome.run.result.tool_results))
            self.assertEqual(self.models[outcome.spec.role].decide.call_count, 3)
        self.assertEqual([c.args[0] for c in self.factory.call_args_list], [s.role for s in F04_SUB_AGENTS])

    def test_parent_budget_rejects_before_dispatch(self):
        for kwargs in ({"max_total_model_turns": 5}, {"max_total_tool_calls": 3}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, "budget exceeded"):
                self.run_generic(**kwargs)
        self.factory.assert_not_called()

    def test_invalid_budget_values(self):
        for value in (float("nan"), float("inf"), True, 6.5, 0, -1):
            for key in ("max_total_model_turns", "max_total_tool_calls"):
                with self.subTest(value=value, key=key), self.assertRaisesRegex(ValueError, "Invalid coordinator budget"):
                    self.run_generic(**{key: value})
        self.factory.assert_not_called()

    def test_roles_and_registry_mismatch_rejected(self):
        for specs in ((), (F04_SUB_AGENTS[0], F04_SUB_AGENTS[0])):
            with self.subTest(specs=specs), self.assertRaisesRegex(ValueError, "Invalid coordinator agent roles"):
                self.run_generic(specs=specs)
        with self.assertRaisesRegex(ValueError, "registry roles mismatch"):
            self.run_generic(registries={})
        a, b = [s.role for s in F04_SUB_AGENTS]
        with self.assertRaisesRegex(ValueError, "Tool permissions mismatch"):
            self.run_generic(registries={a: self.registries[b], b: self.registries[a]})
        self.factory.assert_not_called()

    def test_model_failure_isolated(self):
        first = F04_SUB_AGENTS[0].role
        self.models[first].decide.side_effect = RuntimeError("private provider details")
        result = self.run_business()
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.outcomes[0].error, "RuntimeError")
        self.assertIsNone(result.outcomes[0].run)
        self.assertTrue(result.outcomes[1].completed)
        self.assertEqual(self.factory.call_count, 2)

    def test_factory_failure_and_all_failed(self):
        self.factory.side_effect = ValueError("private details")
        result = self.run_business()
        self.assertEqual(result.status, "failed")
        self.assertEqual([o.error for o in result.outcomes], ["ValueError", "ValueError"])
        self.assertEqual(self.factory.call_count, 2)

    def test_incomplete_child_returns_trace(self):
        first = F04_SUB_AGENTS[0].role
        self.models[first].decide.side_effect = None
        self.models[first].decide.return_value = ToolCall(call_id="same", name="read_connection_pool", arguments={"service": "order-api"})
        result = self.run_business()
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.outcomes[0].run.result.status, "duplicate_call_id")
        self.assertIsNone(result.outcomes[0].error)
        self.assertTrue(result.outcomes[1].completed)

    def test_unsupported_incident_rejected(self):
        self.incident.affected_service = "inventory-worker"
        with self.assertRaisesRegex(ValueError, "only supports order-api"):
            self.run_business()
        self.factory.assert_not_called()

    def test_invalid_time_budgets_rejected(self):
        for value in (0, -1, True, float("nan"), float("inf"), "60"):
            for name in ("max_sub_agent_seconds", "max_total_seconds"):
                with self.subTest(name=name, value=value), self.assertRaisesRegex(ValueError, "Invalid coordinator time budget"):
                    self.run_generic(**{name: value})
        self.factory.assert_not_called()

    def test_child_timeout_does_not_block_other_child(self):
        clock = [0.0]
        def late_model(request):
            clock[0] = 10.0
            return FinalDiagnosis("late")
        self.models[F04_SUB_AGENTS[0].role].decide.side_effect = late_model
        with patch("aegis.harness.runtime.monotonic", side_effect=lambda: clock[0]), patch(
            "aegis.harness.multi_agent.coordinator.monotonic", side_effect=lambda: clock[0]
        ):
            result = self.run_generic(max_sub_agent_seconds=5, max_total_seconds=20)
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.outcomes[0].run.result.status, "timed_out")
        self.assertTrue(result.outcomes[1].completed)
        self.assertEqual(self.factory.call_count, 2)
        report = audit_sub_agent_evidence(result, F04_SUB_AGENTS, "order-api")
        self.assertEqual(report.issue.code, "sub_agent_timed_out")
        self.assertFalse(report.accepted)

    def test_parent_deadline_prevents_starting_next_child(self):
        clock = [0.0]
        def late_model(request):
            clock[0] = 20.0
            return FinalDiagnosis("late")
        self.models[F04_SUB_AGENTS[0].role].decide.side_effect = late_model
        with patch("aegis.harness.runtime.monotonic", side_effect=lambda: clock[0]), patch(
            "aegis.harness.multi_agent.coordinator.monotonic", side_effect=lambda: clock[0]
        ):
            result = self.run_generic(max_sub_agent_seconds=30, max_total_seconds=20)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.outcomes[0].run.result.status, "timed_out")
        self.assertIsNone(result.outcomes[1].run)
        self.assertEqual(result.outcomes[1].error, "CoordinatorDeadlineExceeded")
        self.assertEqual(self.factory.call_count, 1)
        self.models[F04_SUB_AGENTS[1].role].decide.assert_not_called()

    def test_second_child_inherits_remaining_parent_budget(self):
        clock = [0.0]
        first, second = F04_SUB_AGENTS
        decisions = iter([
            ToolCall(call_id=str(i), name=name, arguments={"service": "order-api"})
            for i, name in enumerate(first.allowed_tools)
        ] + [FinalDiagnosis("complete", ("0", "1"))])
        def first_model(request):
            clock[0] += 3.0
            return next(decisions)
        def second_model(request):
            clock[0] += 2.0
            return ToolCall(call_id="late", name=second.allowed_tools[0], arguments={"service": "order-api"})
        self.models[first.role].decide.side_effect = first_model
        self.models[second.role].decide.side_effect = second_model
        with patch("aegis.harness.runtime.monotonic", side_effect=lambda: clock[0]), patch(
            "aegis.harness.multi_agent.coordinator.monotonic", side_effect=lambda: clock[0]
        ):
            result = self.run_generic(max_sub_agent_seconds=10, max_total_seconds=10)
        self.assertTrue(result.outcomes[0].completed)
        self.assertEqual(result.outcomes[1].run.result.status, "timed_out")
        self.assertEqual(result.status, "partial")
        self.config.read_order_config_history.assert_not_called()

    def test_invalid_memory_rejected_before_model_factory_or_tools(self):
        from aegis.harness.memory import MemoryContext

        memory = MemoryContext("f04-recovery:1", "f04", "Verified rollback", "2026-12-28T16:02:08+00:00")
        with self.assertRaisesRegex(ValueError, "Duplicate memory identity"):
            self.run_generic(historical_cases=(memory, memory))
        self.factory.assert_not_called()
        self.metrics.get_order_config_window.assert_not_called()
        self.metrics.get_connection_pool_snapshot.assert_not_called()
        self.config.read_order_config_history.assert_not_called()
        self.logs.analyze_service_logs.assert_not_called()
