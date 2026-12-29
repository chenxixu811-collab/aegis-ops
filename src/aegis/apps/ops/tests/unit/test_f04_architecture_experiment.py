"""Offline acceptance tests for F04 single/multi-agent comparison."""

from unittest import TestCase
from unittest.mock import Mock, patch

from aegis.apps.ops.agent import policy
from aegis.apps.ops.agent.multi_agent import coordinator
from aegis.apps.ops.agent.multi_agent.roles import F04_SUB_AGENTS
from aegis.apps.ops.evaluation import f04_architecture_experiment as experiment
from aegis.apps.ops.evaluation.f04_replay import build_f04_replay_cases
from aegis.harness.model_client import FinalDiagnosis, ToolCall


class F04ArchitectureExperimentTest(TestCase):
    def setUp(self):
        self.cases = build_f04_replay_cases()
        self.single_models = []
        self.multi_models = []

    @staticmethod
    def make_model(names):
        model = Mock()
        ids = tuple(f"call_{i}" for i in range(len(names)))
        model.decide.side_effect = [
            ToolCall(call_id=call_id, name=name, arguments={"service": "order-api"})
            for call_id, name in zip(ids, names, strict=True)
        ] + [FinalDiagnosis("Current observations", ids)]
        return model

    def single_factory(self):
        names = tuple(name for spec in F04_SUB_AGENTS for name in spec.allowed_tools)
        model = self.make_model(names)
        self.single_models.append(model)
        return model

    def multi_factory(self, role):
        spec = next(spec for spec in F04_SUB_AGENTS if spec.role == role)
        model = self.make_model(spec.allowed_tools)
        self.multi_models.append(model)
        return model

    def test_single_agent_confirms_fault_using_four_current_evidence_calls(self):
        result = experiment.evaluate_f04_single_agent(
            self.cases[0], model_factory=self.single_factory,
        )
        self.assertEqual(result.architecture, "single_agent")
        self.assertEqual(result.status, "completed")
        self.assertTrue(result.confirmed)
        self.assertTrue(result.passed)
        self.assertEqual(result.model_calls, 5)
        self.assertEqual(result.tool_reads, 4)
        self.assertEqual(result.cited_evidence_count, 4)
        self.assertIsNone(result.policy_reason)
        self.assertIsNone(result.merge_issue)
        self.assertEqual(result.error_types, ())
        self.assertGreaterEqual(result.elapsed_seconds, 0.0)

    def test_single_agent_health_requires_valid_current_evidence(self):
        result = experiment.evaluate_f04_single_agent(
            self.cases[1], model_factory=self.single_factory,
        )
        self.assertFalse(result.confirmed)
        self.assertTrue(result.passed)
        self.assertEqual(result.policy_reason, "configuration_not_faulty")
        self.assertEqual(result.cited_evidence_count, 4)
        self.assertEqual(result.tool_reads, 4)

    def test_multi_agent_reports_confirmation_and_merged_citations(self):
        result = experiment.evaluate_f04_multi_agent(
            self.cases[0], model_factory=self.multi_factory,
        )
        self.assertEqual(result.architecture, "multi_agent")
        self.assertTrue(result.confirmed)
        self.assertTrue(result.passed)
        self.assertEqual(result.model_calls, 6)
        self.assertEqual(result.tool_reads, 4)
        self.assertEqual(result.cited_evidence_count, 4)
        self.assertEqual(result.error_types, ())

    def test_multi_agent_healthy_case_is_correctly_rejected(self):
        result = experiment.evaluate_f04_multi_agent(
            self.cases[1], model_factory=self.multi_factory,
        )
        self.assertFalse(result.confirmed)
        self.assertTrue(result.passed)
        self.assertEqual(result.policy_reason, "configuration_not_faulty")
        self.assertIsNone(result.merge_issue)
        self.assertEqual(result.cited_evidence_count, 4)

    def test_both_architectures_have_same_call_budgets_and_no_memory(self):
        case = self.cases[0]
        with patch.object(
            experiment, "run_order_config_agent_diagnosis",
            wraps=experiment.run_order_config_agent_diagnosis,
        ) as single_run, patch.object(
            coordinator, "run_coordinator", wraps=coordinator.run_coordinator,
        ) as multi_run:
            experiment.evaluate_f04_single_agent(case, model_factory=self.single_factory)
            experiment.evaluate_f04_multi_agent(case, model_factory=self.multi_factory)
        self.assertEqual(single_run.call_args.kwargs["max_model_turns"], 6)
        self.assertEqual(single_run.call_args.kwargs["max_tool_calls"], 4)
        self.assertEqual(multi_run.call_args.kwargs["max_total_model_turns"], 6)
        self.assertEqual(multi_run.call_args.kwargs["max_total_tool_calls"], 4)
        self.assertEqual(multi_run.call_args.kwargs["historical_cases"], ())
        for model in self.single_models + self.multi_models:
            for call in model.decide.call_args_list:
                self.assertEqual(call.args[0].historical_cases, ())

    def test_single_agent_factory_failure_is_retained_without_private_details(self):
        factory = Mock(side_effect=RuntimeError("private provider detail"))
        result = experiment.evaluate_f04_single_agent(self.cases[0], model_factory=factory)
        self.assertEqual(result.status, "failed")
        self.assertFalse(result.confirmed)
        self.assertFalse(result.passed)
        self.assertEqual(result.error_types, ("RuntimeError",))
        self.assertEqual(result.model_calls, 0)
        self.assertEqual(result.tool_reads, 0)
        self.assertNotIn("private provider detail", repr(result))

    def test_single_agent_model_failure_not_counted_as_correct_healthy_result(self):
        model = Mock()
        model.decide.side_effect = RuntimeError("simulated")
        result = experiment.evaluate_f04_single_agent(
            self.cases[1], model_factory=lambda: model,
        )
        self.assertFalse(result.confirmed)
        self.assertFalse(result.passed)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.model_calls, 1)
        self.assertEqual(result.error_types, ("RuntimeError",))

    def test_missing_current_evidence_cannot_pass_healthy_case(self):
        model = Mock()
        model.decide.return_value = FinalDiagnosis("No evidence", ())
        result = experiment.evaluate_f04_single_agent(
            self.cases[1], model_factory=lambda: model,
        )
        self.assertFalse(result.passed)
        self.assertFalse(result.confirmed)
        self.assertEqual(result.cited_evidence_count, 0)
        self.assertEqual(result.tool_reads, 0)

    def test_multi_agent_failure_records_error_types_and_cannot_pass(self):
        def failing_factory(role):
            model = Mock()
            model.decide.side_effect = RuntimeError("private provider detail")
            return model
        result = experiment.evaluate_f04_multi_agent(
            self.cases[1], model_factory=failing_factory,
        )
        self.assertFalse(result.passed)
        self.assertFalse(result.confirmed)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.error_types, ("RuntimeError", "RuntimeError"))
        self.assertIsNotNone(result.merge_issue)
        self.assertEqual(result.cited_evidence_count, 0)
        self.assertNotIn("private provider detail", repr(result))

    def test_pair_runner_alternates_order_and_preserves_actual_counts(self):
        original_clock = policy.datetime
        results = experiment.run_f04_architecture_experiment(
            single_model_factory=self.single_factory,
            multi_model_factory=self.multi_factory,
        )
        self.assertEqual(
            [(r.case_id, r.architecture) for r in results],
            [("M001", "single_agent"), ("M001", "multi_agent"),
             ("M002", "multi_agent"), ("M002", "single_agent")],
        )
        self.assertTrue(all(r.passed for r in results))
        self.assertEqual(sum(r.model_calls for r in results), 22)
        self.assertEqual(sum(r.tool_reads for r in results), 16)
        self.assertEqual(sum(r.cited_evidence_count for r in results), 16)
        self.assertIs(policy.datetime, original_clock)

    def test_failed_single_architecture_does_not_abort_other_experiments(self):
        results = experiment.run_f04_architecture_experiment(
            single_model_factory=Mock(side_effect=RuntimeError("simulated")),
            multi_model_factory=self.multi_factory,
        )
        self.assertEqual(len(results), 4)
        self.assertEqual([r.passed for r in results], [False, True, True, False])
