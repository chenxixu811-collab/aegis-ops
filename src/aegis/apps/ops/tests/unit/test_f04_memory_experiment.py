"""Offline acceptance tests for the paired F04 Memory experiment."""

from dataclasses import replace
from datetime import datetime
from unittest import TestCase
from unittest.mock import Mock, patch

from aegis.apps.ops.agent import policy
from aegis.apps.ops.agent.multi_agent.roles import F04_SUB_AGENTS
from aegis.apps.ops.evaluation import f04_memory_experiment
from aegis.apps.ops.evaluation.f04_memory_experiment import (
    CountingModelClient,
    evaluate_f04_memory_case,
    run_f04_memory_experiment,
)
from aegis.apps.ops.evaluation.f04_replay import (
    build_f04_replay_cases,
    build_f04_replay_readers,
)
from aegis.harness.model_client import FinalDiagnosis, ToolCall


class F04MemoryExperimentTest(TestCase):
    def setUp(self):
        self.cases = build_f04_replay_cases()

    @staticmethod
    def factory():
        """Create fresh scripted clients using the real role permissions."""
        models = []

        def create(role):
            spec = next(spec for spec in F04_SUB_AGENTS if spec.role == role)
            model = Mock()
            model.decide.side_effect = [
                ToolCall(call_id=f"call_{index}", name=name,
                         arguments={"service": "order-api"})
                for index, name in enumerate(spec.allowed_tools)
            ] + [FinalDiagnosis("Current observations", ("call_0", "call_1"))]
            models.append((role, model))
            return model

        return create, models

    def test_replay_has_fault_and_healthy_cases_with_historical_memory(self):
        self.assertEqual([case.case_id for case in self.cases], ["M001", "M002"])
        self.assertEqual([case.expected_confirmed for case in self.cases], [True, False])
        self.assertNotEqual(self.cases[0].incident.incident_id, self.cases[1].incident.incident_id)
        rebuilt = build_f04_replay_cases()
        for case, repeated in zip(self.cases, rebuilt, strict=True):
            self.assertEqual(case.incident.incident_id, repeated.incident.incident_id)
            self.assertEqual(case.snapshot_at, repeated.snapshot_at)
            self.assertEqual(case.historical_cases, repeated.historical_cases)
            self.assertEqual(case.incident.affected_service, "order-api")
            self.assertEqual(len(case.historical_cases), 1)
            memory = case.historical_cases[0]
            self.assertLess(datetime.fromisoformat(memory.observed_at), case.snapshot_at)
            self.assertEqual({fact.name: fact.value for fact in memory.facts}["faulty_version"], 8)

    def test_replay_readers_return_identical_but_independent_evidence(self):
        for case in self.cases:
            with self.subTest(case=case.case_id):
                metrics1, config1, logs1 = build_f04_replay_readers(case)
                metrics2, config2, logs2 = build_f04_replay_readers(case)
                self.assertIsNot(metrics1, metrics2)
                self.assertEqual(metrics1.get_order_config_window("order-api"),
                                 metrics2.get_order_config_window("order-api"))
                self.assertEqual(metrics1.get_connection_pool_snapshot("order-api"),
                                 metrics2.get_connection_pool_snapshot("order-api"))
                first = config1.read_order_config_history("order-api")
                second = config2.read_order_config_history("order-api")
                self.assertEqual(first, second)
                self.assertIsNot(first, second)
                first["history"][0]["dispatch_target"] = "changed"
                self.assertEqual(second["history"][0]["dispatch_target"], "inventory-worker")
                self.assertEqual(logs1.analyze_service_logs("order-api"),
                                 logs2.analyze_service_logs("order-api"))

    def test_counting_client_forwards_request_and_counts_failures(self):
        request = object()
        diagnosis = FinalDiagnosis("Done")
        model = Mock()
        model.decide.side_effect = [diagnosis, RuntimeError("simulated")]
        client = CountingModelClient(model)
        self.assertIs(client.decide(request), diagnosis)
        with self.assertRaises(RuntimeError):
            client.decide(request)
        self.assertEqual(client.call_count, 2)
        self.assertEqual(model.decide.call_count, 2)
        self.assertIs(model.decide.call_args.args[0], request)

    def test_fault_confirmed_with_both_memory_modes(self):
        for enabled in (False, True):
            with self.subTest(memory=enabled):
                factory, _ = self.factory()
                result = evaluate_f04_memory_case(
                    self.cases[0], memory_enabled=enabled, model_factory=factory,
                )
                self.assertTrue(result.passed)
                self.assertTrue(result.confirmed)
                self.assertEqual(result.status, "completed")
                self.assertIsNone(result.policy_reason)
                self.assertIsNone(result.merge_issue)
                self.assertEqual(result.memory_count, int(enabled))
                self.assertEqual(result.model_calls, 6)
                self.assertEqual(result.tool_reads, 4)
                self.assertGreaterEqual(result.elapsed_seconds, 0.0)

    def test_healthy_case_rejects_historical_fault_with_current_evidence(self):
        for enabled in (False, True):
            with self.subTest(memory=enabled):
                factory, _ = self.factory()
                result = evaluate_f04_memory_case(
                    self.cases[1], memory_enabled=enabled, model_factory=factory,
                )
                self.assertTrue(result.passed)
                self.assertFalse(result.confirmed)
                self.assertEqual(result.status, "completed")
                self.assertEqual(result.policy_reason, "configuration_not_faulty")
                self.assertIsNone(result.merge_issue)
                self.assertEqual(result.model_calls, 6)
                self.assertEqual(result.tool_reads, 4)

    def test_memory_is_the_only_model_request_difference_in_paired_runs(self):
        case = self.cases[0]
        off_factory, off_models = self.factory()
        on_factory, on_models = self.factory()
        evaluate_f04_memory_case(case, memory_enabled=False, model_factory=off_factory)
        evaluate_f04_memory_case(case, memory_enabled=True, model_factory=on_factory)
        self.assertEqual(len(off_models), 2)
        self.assertEqual(len(on_models), 2)
        for (off_role, off_model), (on_role, on_model) in zip(off_models, on_models, strict=True):
            self.assertEqual(off_role, on_role)
            off_requests = [call.args[0] for call in off_model.decide.call_args_list]
            on_requests = [call.args[0] for call in on_model.decide.call_args_list]
            self.assertEqual(len(off_requests), 3)
            self.assertEqual(len(on_requests), 3)
            for off, on in zip(off_requests, on_requests, strict=True):
                self.assertEqual(off.historical_cases, ())
                self.assertEqual(on.historical_cases, case.historical_cases)
                self.assertEqual(off, replace(on, historical_cases=()))

    def test_failed_model_is_not_a_successful_healthy_diagnosis(self):
        def factory(role):
            model = Mock()
            model.decide.side_effect = RuntimeError("simulated model failure")
            return model
        result = evaluate_f04_memory_case(self.cases[1], memory_enabled=True, model_factory=factory)
        self.assertFalse(result.passed)
        self.assertFalse(result.confirmed)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.model_calls, 2)
        self.assertEqual(result.tool_reads, 0)

    def test_no_current_evidence_is_not_a_successful_healthy_diagnosis(self):
        def factory(role):
            model = Mock()
            model.decide.return_value = FinalDiagnosis("No evidence", ())
            return model
        result = evaluate_f04_memory_case(self.cases[1], memory_enabled=True, model_factory=factory)
        self.assertFalse(result.passed)
        self.assertFalse(result.confirmed)
        self.assertEqual(result.tool_reads, 0)
        self.assertEqual(result.model_calls, 2)

    def test_historical_memory_cannot_be_cited_as_current_evidence(self):
        case = self.cases[0]
        def factory(role):
            spec = next(spec for spec in F04_SUB_AGENTS if spec.role == role)
            model = Mock()
            model.decide.side_effect = [
                ToolCall(call_id=f"call_{i}", name=name, arguments={"service": "order-api"})
                for i, name in enumerate(spec.allowed_tools)
            ] + [FinalDiagnosis("Past diagnosis", (case.historical_cases[0].memory_id,))]
            return model
        result = evaluate_f04_memory_case(case, memory_enabled=True, model_factory=factory)
        self.assertFalse(result.passed)
        self.assertFalse(result.confirmed)
        self.assertIsNotNone(result.merge_issue)

    def test_pair_runner_alternates_order_and_restores_policy_clock(self):
        original_clock = policy.datetime
        factory, models = self.factory()
        results = run_f04_memory_experiment(model_factory=factory)
        self.assertEqual(
            [(r.case_id, r.memory_enabled) for r in results],
            [("M001", False), ("M001", True), ("M002", True), ("M002", False)],
        )
        self.assertTrue(all(r.passed for r in results))
        self.assertEqual(sum(r.model_calls for r in results), 24)
        self.assertEqual(sum(r.tool_reads for r in results), 16)
        self.assertEqual(len(models), 8)
        self.assertIs(policy.datetime, original_clock)
