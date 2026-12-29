"""Offline acceptance tests for routing strategy registration and evaluation."""

from dataclasses import FrozenInstanceError, replace
from unittest import TestCase
from unittest.mock import Mock

from aegis.apps.ops.agent.router import select_incident_route
from aegis.apps.ops.evaluation.routing_cases import build_routing_benchmark_cases
from aegis.apps.ops.evaluation.routing_metrics import calculate_routing_metrics
from aegis.apps.ops.evaluation.routing_strategies import (
    AEGIS_ROUTING_STRATEGY,
    RoutingStrategy,
    RoutingStrategyReport,
    evaluate_routing_strategy,
)


class RoutingStrategyTest(TestCase):
    def setUp(self):
        self.cases = build_routing_benchmark_cases()

    def test_aegis_registration_preserves_production_selector_identity(self):
        self.assertEqual(AEGIS_ROUTING_STRATEGY.strategy_id, "aegis_router")
        self.assertIs(AEGIS_ROUTING_STRATEGY.selector, select_incident_route)
        self.assertTrue(AEGIS_ROUTING_STRATEGY.description.strip())

    def test_blank_strategy_id_is_rejected(self):
        for value in ("", "  ", "\t\n"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "Strategy ID"):
                    RoutingStrategy(value, "Description", select_incident_route)

    def test_blank_description_is_rejected(self):
        for value in ("", "  ", "\t\n"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "Strategy description"):
                    RoutingStrategy("candidate", value, select_incident_route)

    def test_non_callable_selector_is_rejected(self):
        for value in (None, 42, "select_incident_route"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(TypeError, "callable"):
                    RoutingStrategy("candidate", "Description", value)

    def test_strategy_and_report_fields_are_frozen(self):
        strategy = AEGIS_ROUTING_STRATEGY
        report = evaluate_routing_strategy(strategy, self.cases[:1])
        with self.assertRaises(FrozenInstanceError):
            strategy.strategy_id = "changed"
        with self.assertRaises(FrozenInstanceError):
            report.results = ()

    def test_default_aegis_report_contains_all_cases_and_metrics(self):
        report = evaluate_routing_strategy(AEGIS_ROUTING_STRATEGY)
        self.assertIsInstance(report, RoutingStrategyReport)
        self.assertEqual(report.strategy_id, AEGIS_ROUTING_STRATEGY.strategy_id)
        self.assertEqual(report.description, AEGIS_ROUTING_STRATEGY.description)
        self.assertIsInstance(report.results, tuple)
        self.assertEqual(
            [item.case_id for item in report.results],
            [case.case_id for case in self.cases],
        )
        self.assertEqual(report.metrics.total_cases, 14)
        self.assertEqual(report.metrics.correct_targets, 14)
        self.assertEqual(report.metrics.exact_matches, 14)
        self.assertEqual(report.metrics.unsafe_dispatch_count, 0)
        self.assertEqual(report.metrics.execution_error_count, 0)
        self.assertEqual(report.metrics, calculate_routing_metrics(report.results))

    def test_custom_selector_receives_same_cases_in_requested_order(self):
        cases = (self.cases[2], self.cases[0], self.cases[1])
        selector = Mock(side_effect=select_incident_route)
        strategy = RoutingStrategy("custom", "Injected selector", selector)
        report = evaluate_routing_strategy(strategy, cases)
        self.assertEqual(report.strategy_id, "custom")
        self.assertEqual(report.description, "Injected selector")
        self.assertEqual(selector.call_count, len(cases))
        self.assertEqual(
            [item.case_id for item in report.results],
            [case.case_id for case in cases],
        )
        for case, call in zip(cases, selector.call_args_list, strict=True):
            self.assertEqual(call.args[0].affected_service, case.affected_service)
            self.assertEqual(call.kwargs, {
                "now": case.evaluated_at,
                "pool": case.pool,
                "config": case.config,
            })
        self.assertEqual(report.metrics.total_cases, 3)

    def test_candidate_strategy_is_scored_without_overwriting_ground_truth(self):
        case = self.cases[1]

        def abstaining_selector(incident, **kwargs):
            return replace(
                select_incident_route(incident, **kwargs),
                target="manual_review",
                candidates=(),
                reason="no_matching_signal",
            )

        strategy = RoutingStrategy("abstain", "Always abstain", abstaining_selector)
        report = evaluate_routing_strategy(strategy, (case,))
        self.assertEqual(report.results[0].expected_target, "order_pool_agent")
        self.assertEqual(report.results[0].actual_target, "manual_review")
        self.assertEqual(report.metrics.correct_targets, 0)
        self.assertEqual(report.metrics.false_abstention_count, 1)
        self.assertEqual(report.metrics.false_abstention_rate, 1.0)
        self.assertEqual(report.metrics.execution_error_count, 0)

    def test_selector_exceptions_are_reported_and_batch_continues(self):
        cases = (self.cases[1], self.cases[3])
        selector = Mock(side_effect=RuntimeError("simulated selector failure"))
        report = evaluate_routing_strategy(
            RoutingStrategy("failing", "Failing selector", selector),
            cases,
        )
        self.assertEqual(selector.call_count, 2)
        self.assertEqual(len(report.results), 2)
        self.assertTrue(all(item.error_type == "RuntimeError" for item in report.results))
        self.assertEqual(report.metrics.execution_error_count, 2)
        self.assertEqual(report.metrics.execution_error_rate, 1.0)
        self.assertEqual(report.metrics.correct_targets, 0)
        self.assertEqual(report.metrics.confusion_matrix["order_pool_agent"]["execution_error"], 1)
        self.assertEqual(report.metrics.confusion_matrix["manual_review"]["execution_error"], 1)

    def test_invalid_dataset_rejected_before_strategy_runs(self):
        selector = Mock()
        strategy = RoutingStrategy("unused", "Never called", selector)
        duplicate = replace(self.cases[1], case_id=self.cases[0].case_id)
        for cases, message in (
            ((), "must not be empty"),
            ((self.cases[0], duplicate), "Duplicate benchmark case IDs"),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    evaluate_routing_strategy(strategy, cases)
        selector.assert_not_called()
