"""Offline acceptance tests for multi-strategy routing comparisons."""

from dataclasses import FrozenInstanceError, replace
from unittest import TestCase
from unittest.mock import Mock, patch

from aegis.apps.ops.agent.router import select_incident_route
from aegis.apps.ops.evaluation import routing_comparison
from aegis.apps.ops.evaluation.routing_cases import build_routing_benchmark_cases
from aegis.apps.ops.evaluation.routing_comparison import (
    DEFAULT_ROUTING_STRATEGIES,
    RoutingComparisonReport,
    run_routing_comparison,
)
from aegis.apps.ops.evaluation.routing_strategies import (
    AEGIS_ROUTING_STRATEGY,
    RoutingStrategy,
    evaluate_routing_strategy,
)


class RoutingComparisonTest(TestCase):
    def setUp(self):
        self.cases = build_routing_benchmark_cases()

    def test_default_comparison_preserves_order_and_56_results(self):
        report = run_routing_comparison()
        self.assertIsInstance(report, RoutingComparisonReport)
        self.assertEqual(report.case_ids, tuple(c.case_id for c in self.cases))
        self.assertEqual(report.total_cases, 14)
        self.assertEqual(report.total_strategies, 4)
        self.assertEqual(report.total_evaluations, 56)
        self.assertEqual(
            tuple(r.strategy_id for r in report.strategy_reports),
            ("always_manual", "service_only", "signal_only", "aegis_router"),
        )
        self.assertEqual(
            tuple(r.metrics.correct_targets for r in report.strategy_reports),
            (10, 4, 12, 14),
        )
        for strategy_report in report.strategy_reports:
            self.assertEqual(
                tuple(r.case_id for r in strategy_report.results),
                report.case_ids,
            )
            self.assertEqual(strategy_report.metrics.total_cases, 14)

    def test_default_dataset_built_once_and_shared_by_identity(self):
        with patch.object(
            routing_comparison, "build_routing_benchmark_cases",
            return_value=self.cases,
        ) as builder, patch.object(
            routing_comparison, "evaluate_routing_strategy",
            wraps=evaluate_routing_strategy,
        ) as evaluator:
            report = run_routing_comparison()
        builder.assert_called_once_with()
        self.assertEqual(evaluator.call_count, len(DEFAULT_ROUTING_STRATEGIES))
        for strategy, call in zip(
            DEFAULT_ROUTING_STRATEGIES, evaluator.call_args_list, strict=True,
        ):
            self.assertIs(call.args[0], strategy)
            self.assertIs(call.args[1], self.cases)
        self.assertEqual(report.total_evaluations, 56)

    def test_custom_dataset_and_strategy_order_override_defaults(self):
        cases = (self.cases[2], self.cases[0])
        first = RoutingStrategy("first", "First custom policy", Mock(side_effect=select_incident_route))
        second = RoutingStrategy("second", "Second custom policy", Mock(side_effect=select_incident_route))
        with patch.object(routing_comparison, "build_routing_benchmark_cases") as builder:
            report = run_routing_comparison((second, first), cases)
        builder.assert_not_called()
        self.assertEqual(report.case_ids, ("R003", "R001"))
        self.assertEqual([r.strategy_id for r in report.strategy_reports], ["second", "first"])
        self.assertEqual(report.total_cases, 2)
        self.assertEqual(report.total_strategies, 2)
        self.assertEqual(report.total_evaluations, 4)
        self.assertEqual(first.selector.call_count, 2)
        self.assertEqual(second.selector.call_count, 2)

    def test_explicit_empty_strategies_are_not_replaced_by_defaults(self):
        with patch.object(routing_comparison, "evaluate_routing_strategy") as evaluator:
            with self.assertRaisesRegex(ValueError, "strategies must not be empty"):
                run_routing_comparison((), self.cases)
        evaluator.assert_not_called()

    def test_explicit_empty_cases_are_not_replaced_by_defaults(self):
        with patch.object(routing_comparison, "build_routing_benchmark_cases") as builder, patch.object(
            routing_comparison, "evaluate_routing_strategy"
        ) as evaluator:
            with self.assertRaisesRegex(ValueError, "cases must not be empty"):
                run_routing_comparison((AEGIS_ROUTING_STRATEGY,), ())
        builder.assert_not_called()
        evaluator.assert_not_called()

    def test_duplicate_strategy_ids_rejected_before_any_execution(self):
        first = RoutingStrategy("duplicate", "First", Mock())
        second = RoutingStrategy("duplicate", "Second", Mock())
        with patch.object(routing_comparison, "evaluate_routing_strategy") as evaluator:
            with self.assertRaisesRegex(ValueError, "Duplicate comparison strategy IDs"):
                run_routing_comparison((first, second), self.cases)
        evaluator.assert_not_called()
        first.selector.assert_not_called()
        second.selector.assert_not_called()

    def test_duplicate_case_ids_rejected_before_any_execution(self):
        selector = Mock()
        strategy = RoutingStrategy("candidate", "Custom", selector)
        duplicate = replace(self.cases[1], case_id=self.cases[0].case_id)
        with patch.object(routing_comparison, "evaluate_routing_strategy") as evaluator:
            with self.assertRaisesRegex(ValueError, "Duplicate comparison case IDs"):
                run_routing_comparison((strategy,), (self.cases[0], duplicate))
        evaluator.assert_not_called()
        selector.assert_not_called()

    def test_selector_failures_are_counted_and_other_strategies_continue(self):
        bad = RoutingStrategy("broken", "Failing selector", Mock(side_effect=RuntimeError("simulated")))
        cases = self.cases[:2]
        report = run_routing_comparison((bad, AEGIS_ROUTING_STRATEGY), cases)
        failed, healthy = report.strategy_reports
        self.assertEqual(bad.selector.call_count, 2)
        self.assertEqual(failed.metrics.execution_error_count, 2)
        self.assertEqual(failed.metrics.correct_targets, 0)
        self.assertTrue(all(r.error_type == "RuntimeError" for r in failed.results))
        self.assertEqual(healthy.metrics.execution_error_count, 0)
        self.assertEqual(healthy.metrics.correct_targets, 2)
        self.assertEqual(report.total_evaluations, 4)

    def test_single_strategy_single_case_is_supported(self):
        report = run_routing_comparison((AEGIS_ROUTING_STRATEGY,), self.cases[:1])
        self.assertEqual(report.total_cases, 1)
        self.assertEqual(report.total_strategies, 1)
        self.assertEqual(report.total_evaluations, 1)
        self.assertTrue(report.strategy_reports[0].results[0].passed)

    def test_report_fields_are_frozen_and_ground_truth_is_unchanged(self):
        report = run_routing_comparison(cases=self.cases)
        self.assertEqual(self.cases, build_routing_benchmark_cases())
        for strategy_report in report.strategy_reports:
            self.assertEqual(
                tuple((r.case_id, r.expected_target, r.expected_reason, r.expected_candidates)
                      for r in strategy_report.results),
                tuple((c.case_id, c.expected_target, c.expected_reason, c.expected_candidates)
                      for c in self.cases),
            )
        with self.assertRaises(FrozenInstanceError):
            report.case_ids = ()
        with self.assertRaises(FrozenInstanceError):
            report.strategy_reports = ()
