"""Parallel coordinator acceptance: real threads, replay evidence, no API calls."""

from datetime import datetime
from threading import Barrier, Event, get_ident
from unittest import TestCase
from unittest.mock import Mock, patch

from aegis.apps.ops.agent import policy
from aegis.apps.ops.agent.multi_agent.coordinator import run_f04_multi_agent
from aegis.apps.ops.agent.multi_agent.roles import F04_SUB_AGENTS
from aegis.apps.ops.agent.multi_agent.tool_scopes import build_f04_sub_agent_registries
from aegis.apps.ops.agent.multi_agent.verification import verify_f04_multi_agent
from aegis.apps.ops.evaluation.f04_replay import build_f04_replay_cases, build_f04_replay_readers
from aegis.harness.model_client import FinalDiagnosis, ToolCall
from aegis.harness.multi_agent.coordinator import run_coordinator


class RoleModel:
    def __init__(self, spec, first_hook=None, final_hook=None):
        self.spec = spec
        self.first_hook = first_hook
        self.final_hook = final_hook
        self.calls = 0

    def decide(self, request):
        idx = self.calls
        self.calls += 1
        if idx == 0 and self.first_hook:
            self.first_hook()
        if idx < len(self.spec.allowed_tools):
            return ToolCall(
                call_id=f"read-{idx}", name=self.spec.allowed_tools[idx],
                arguments={"service": "order-api"},
            )
        if self.final_hook:
            self.final_hook()
        return FinalDiagnosis("Current observations", ("read-0", "read-1"))


class ParallelCoordinatorTest(TestCase):
    def setUp(self):
        self.case = build_f04_replay_cases()[0]
        self.metrics, self.config, self.logs = build_f04_replay_readers(self.case)
        self.models = {spec.role: RoleModel(spec) for spec in F04_SUB_AGENTS}
        self.factory = Mock(side_effect=self.models.__getitem__)

    def run_f04(self, mode="parallel"):
        return run_f04_multi_agent(
            self.case.incident, self.metrics, self.config, self.logs,
            model_factory=self.factory, execution_mode=mode,
        )

    def generic(self, **changes):
        incident = self.case.incident
        args = dict(
            incident_id=incident.incident_id,
            incident_summary=incident.summary,
            affected_service=incident.affected_service,
            specs=F04_SUB_AGENTS,
            registries=build_f04_sub_agent_registries(
                incident, self.metrics, self.config, self.logs,
            ),
            model_factory=self.factory,
            max_total_model_turns=6, max_total_tool_calls=4,
            execution_mode="parallel",
        )
        return run_coordinator(**(args | changes))

    def verify(self, coordinator):
        with patch.object(policy, "datetime", wraps=datetime) as clock:
            clock.now.return_value = self.case.snapshot_at
            return verify_f04_multi_agent(self.case.incident, coordinator)

    def test_actual_parallel_overlap_and_correct_evidence(self):
        barrier = Barrier(2, timeout=5)
        thread_ids = {}
        for role, model in self.models.items():
            def hook(role=role):
                thread_ids[role] = get_ident()
                barrier.wait()
            model.first_hook = hook
        result = self.run_f04()
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.execution_mode, "parallel")
        self.assertEqual(result.worker_count, 2)
        self.assertEqual(len(set(thread_ids.values())), 2)
        self.assertTrue(self.verify(result).confirmed)
        self.assertEqual(sum(model.calls for model in self.models.values()), 6)
        self.assertEqual(sum(len(o.run.result.tool_results) for o in result.outcomes), 4)
        for outcome in result.outcomes:
            self.assertEqual(
                [call.name for call in outcome.run.result.tool_calls],
                list(outcome.spec.allowed_tools),
            )

    def test_reverse_completion_preserves_spec_order(self):
        change_finished = Event()
        self.models["metrics_agent"].first_hook = lambda: (
            change_finished.wait(5) or self.fail("Change did not finish")
        )
        self.models["change_agent"].final_hook = change_finished.set
        result = self.run_f04()
        self.assertEqual(result.status, "completed")
        self.assertEqual([o.spec.role for o in result.outcomes],
                         [spec.role for spec in F04_SUB_AGENTS])
        self.assertTrue(self.verify(result).confirmed)

    def test_sequential_default_order_and_metadata(self):
        result = self.run_f04("sequential")
        self.assertEqual(result.execution_mode, "sequential")
        self.assertEqual(result.worker_count, 1)
        self.assertTrue(self.verify(result).confirmed)
        self.assertEqual([call.args[0] for call in self.factory.call_args_list],
                         ["metrics_agent", "change_agent"])

    def test_parallel_failure_isolated_but_confirmation_refused(self):
        def fail():
            raise RuntimeError("private details")
        self.models["metrics_agent"].first_hook = fail
        result = self.run_f04()
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.outcomes[0].error, "RuntimeError")
        self.assertTrue(result.outcomes[1].completed)
        verification = self.verify(result)
        self.assertFalse(verification.confirmed)
        self.assertEqual(verification.merge_issue.code, "sub_agent_failed")

    def test_parallel_factory_failure_preserves_other_role(self):
        def factory(role):
            if role == "change_agent":
                raise ValueError("provider failure")
            return self.models[role]
        result = self.generic(model_factory=factory)
        self.assertTrue(result.outcomes[0].completed)
        self.assertEqual(result.outcomes[1].error, "ValueError")
        self.assertFalse(self.verify(result).confirmed)

    def test_single_worker_limit(self):
        result = self.generic(max_workers=1)
        self.assertEqual(result.worker_count, 1)
        self.assertEqual(result.status, "completed")
        self.assertEqual([call.args[0] for call in self.factory.call_args_list],
                         ["metrics_agent", "change_agent"])

    def test_invalid_mode_worker_count_and_aggregate_budgets(self):
        for options in (
            {"execution_mode": "unknown"}, {"max_workers": 0}, {"max_workers": True},
            {"max_workers": 33}, {"max_total_model_turns": 5},
            {"max_total_tool_calls": 3},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.generic(**options)
        self.factory.assert_not_called()

    def test_queued_role_does_not_start_after_parent_deadline(self):
        clock = [0.0]
        def expire():
            clock[0] = 20.0
        self.models["metrics_agent"].first_hook = expire
        with patch("aegis.harness.runtime.monotonic", side_effect=lambda: clock[0]), patch(
            "aegis.harness.multi_agent.coordinator.monotonic", side_effect=lambda: clock[0]
        ):
            result = self.generic(max_workers=1, max_sub_agent_seconds=30,
                                  max_total_seconds=20)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.outcomes[0].run.result.status, "timed_out")
        self.assertEqual(result.outcomes[1].error, "CoordinatorDeadlineExceeded")
        self.assertEqual(self.models["change_agent"].calls, 0)
        self.assertEqual(self.factory.call_count, 1)

    def test_parallel_late_role_never_confirms(self):
        clock = [0.0]
        self.models["metrics_agent"].first_hook = lambda: clock.__setitem__(0, 10.0)
        with patch("aegis.harness.runtime.monotonic", side_effect=lambda: clock[0]), patch(
            "aegis.harness.multi_agent.coordinator.monotonic", side_effect=lambda: clock[0]
        ):
            result = self.generic(max_workers=1, max_sub_agent_seconds=5, max_total_seconds=20)
        self.assertEqual(result.outcomes[0].run.result.status, "timed_out")
        self.assertTrue(result.outcomes[1].completed)
        self.assertFalse(self.verify(result).confirmed)
