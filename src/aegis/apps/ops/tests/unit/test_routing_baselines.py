"""Acceptance tests for offline baseline routing policies."""

from dataclasses import FrozenInstanceError, replace
from unittest import TestCase
from uuid import uuid4

from aegis.apps.ops.domain import Incident
from aegis.apps.ops.domain.routing import IncidentRoute
from aegis.apps.ops.evaluation.routing_baselines import (
    ALWAYS_MANUAL_STRATEGY,
    SERVICE_ONLY_STRATEGY,
    SIGNAL_ONLY_STRATEGY,
    select_always_manual_route,
    select_service_only_route,
    select_signal_only_route,
)
from aegis.apps.ops.evaluation.routing_cases import build_routing_benchmark_cases
from aegis.apps.ops.evaluation.routing_runner import (
    BaselineRoute,
    evaluate_routing_case,
)
from aegis.apps.ops.evaluation.routing_strategies import (
    AEGIS_ROUTING_STRATEGY,
    evaluate_routing_strategy,
)


class RoutingBaselinesTest(TestCase):
    def setUp(self):
        self.cases = build_routing_benchmark_cases()
        self.by_id = {case.case_id: case for case in self.cases}

    def test_baseline_registrations_preserve_selector_identity(self):
        for strategy, strategy_id, selector in (
            (ALWAYS_MANUAL_STRATEGY, "always_manual", select_always_manual_route),
            (SERVICE_ONLY_STRATEGY, "service_only", select_service_only_route),
            (SIGNAL_ONLY_STRATEGY, "signal_only", select_signal_only_route),
        ):
            with self.subTest(strategy=strategy_id):
                self.assertEqual(strategy.strategy_id, strategy_id)
                self.assertIs(strategy.selector, selector)
                self.assertTrue(strategy.description.strip())

    def test_baseline_routes_are_immutable_and_not_production_routes(self):
        case = self.by_id["R002"]
        incident = Incident(
            incident_id=uuid4(),
            affected_service=case.affected_service,
            summary="Offline benchmark",
        )
        for selector in (
            select_always_manual_route,
            select_service_only_route,
            select_signal_only_route,
        ):
            with self.subTest(selector=selector.__name__):
                route = selector(
                    incident, now=case.evaluated_at,
                    pool=case.pool, config=case.config,
                )
                self.assertIsInstance(route, BaselineRoute)
                self.assertNotIsInstance(route, IncidentRoute)
                self.assertEqual(route.incident_id, incident.incident_id)
                self.assertEqual(route.affected_service, incident.affected_service)
                with self.assertRaises(FrozenInstanceError):
                    route.target = "manual_review"

    def test_always_manual_abstains_for_every_case(self):
        report = evaluate_routing_strategy(ALWAYS_MANUAL_STRATEGY, self.cases)
        for result in report.results:
            with self.subTest(case=result.case_id):
                self.assertEqual(result.actual_target, "manual_review")
                self.assertEqual(result.actual_candidates, ())
                self.assertEqual(result.actual_reason, "baseline_always_manual")
                self.assertIsNone(result.error_type)
        self.assertEqual(report.metrics.correct_targets, 10)
        self.assertEqual(report.metrics.exact_matches, 0)
        self.assertEqual(report.metrics.unsafe_dispatch_count, 0)
        self.assertEqual(report.metrics.false_abstention_count, 4)
        self.assertEqual(report.metrics.false_abstention_rate, 1.0)

    def test_service_only_uses_fixed_mapping_regardless_of_signals(self):
        report = evaluate_routing_strategy(SERVICE_ONLY_STRATEGY, self.cases)
        for case, result in zip(self.cases, report.results, strict=True):
            with self.subTest(case=case.case_id):
                expected = {
                    "inventory-worker": ("backlog_agent", ("f01", "f03"), "inventory_service"),
                    "order-api": ("order_pool_agent", ("f02",), "baseline_service_default"),
                }.get(case.affected_service, ("manual_review", (), "unsupported_service"))
                self.assertEqual(
                    (result.actual_target, result.actual_candidates, result.actual_reason),
                    expected,
                )
                self.assertIsNone(result.error_type)

    def test_service_only_metrics_count_wrong_and_unsafe_routes_separately(self):
        metrics = evaluate_routing_strategy(SERVICE_ONLY_STRATEGY).metrics
        self.assertEqual(metrics.correct_targets, 4)
        self.assertEqual(metrics.exact_matches, 2)
        self.assertEqual(metrics.unsafe_dispatch_count, 9)
        self.assertEqual(metrics.unsafe_dispatch_rate, 0.9)
        self.assertEqual(metrics.wrong_auto_route_count, 1)
        self.assertEqual(metrics.false_abstention_count, 0)
        self.assertEqual(metrics.execution_error_count, 0)

    def test_signal_only_detects_supported_signals(self):
        for case_id, target, candidates, reason in (
            ("R001", "backlog_agent", ("f01", "f03"), "inventory_service"),
            ("R002", "order_pool_agent", ("f02",), "pool_exhaustion_signal"),
            ("R003", "order_config_multi_agent", ("f04",), "configuration_error_signal"),
            ("R013", "order_pool_agent", ("f02",), "pool_exhaustion_signal"),
        ):
            with self.subTest(case=case_id):
                result = evaluate_routing_case(self.by_id[case_id], selector=select_signal_only_route)
                self.assertEqual((result.actual_target, result.actual_candidates, result.actual_reason),
                                 (target, candidates, reason))
                self.assertTrue(result.passed)

    def test_signal_only_abstains_for_conflicting_signals(self):
        result = evaluate_routing_case(self.by_id["R005"], selector=select_signal_only_route)
        self.assertEqual(result.actual_target, "manual_review")
        self.assertEqual(result.actual_candidates, ("f02", "f04"))
        self.assertEqual(result.actual_reason, "multiple_fault_signals")
        self.assertTrue(result.passed)

    def test_signal_only_abstains_for_no_signal_and_unknown_service(self):
        for case_id in ("R004", "R006", "R007", "R008", "R011", "R012", "R014"):
            with self.subTest(case=case_id):
                result = evaluate_routing_case(self.by_id[case_id], selector=select_signal_only_route)
                self.assertEqual(result.actual_target, "manual_review")
                self.assertEqual(result.actual_candidates, ())
                self.assertEqual(result.actual_reason,
                                 "unsupported_service" if case_id == "R006" else "no_matching_signal")
                self.assertIsNone(result.error_type)

    def test_signal_only_dispatches_on_stale_and_inconsistent_observations(self):
        for case_id in ("R009", "R010"):
            with self.subTest(case=case_id):
                case = self.by_id[case_id]
                baseline = evaluate_routing_case(case, selector=select_signal_only_route)
                production = evaluate_routing_case(case, selector=AEGIS_ROUTING_STRATEGY.selector)
                self.assertEqual(baseline.actual_target, "order_pool_agent")
                self.assertEqual(baseline.expected_target, "manual_review")
                self.assertFalse(baseline.target_correct)
                self.assertEqual(production.actual_target, "manual_review")
                self.assertTrue(production.passed)

    def test_signal_only_dispatches_when_other_observation_is_missing(self):
        # A positive single signal is sufficient for this baseline, not Aegis.
        for case, target in (
            (replace(self.by_id["R002"], config=None), "order_pool_agent"),
            (replace(self.by_id["R003"], pool=None), "order_config_multi_agent"),
        ):
            with self.subTest(target=target):
                baseline = evaluate_routing_case(case, selector=select_signal_only_route)
                production = evaluate_routing_case(case, selector=AEGIS_ROUTING_STRATEGY.selector)
                self.assertEqual(baseline.actual_target, target)
                self.assertIsNone(baseline.error_type)
                self.assertEqual(production.actual_target, "manual_review")
                self.assertEqual(production.actual_reason, "missing_observations")

    def test_signal_only_does_not_validate_signal_structure(self):
        case = self.by_id["R002"]
        malformed = replace(case, pool=replace(case.pool, capacity=0))
        baseline = evaluate_routing_case(malformed, selector=select_signal_only_route)
        production = evaluate_routing_case(malformed, selector=AEGIS_ROUTING_STRATEGY.selector)
        self.assertEqual(baseline.actual_target, "order_pool_agent")
        self.assertEqual(production.actual_target, "manual_review")
        self.assertEqual(production.actual_reason, "invalid_observations")

    def test_all_strategies_share_dataset_and_expected_metric_totals(self):
        for strategy, correct, strict, unsafe, abstention, wrong in (
            (ALWAYS_MANUAL_STRATEGY, 10, 0, 0, 4, 0),
            (SERVICE_ONLY_STRATEGY, 4, 2, 9, 0, 1),
            (SIGNAL_ONLY_STRATEGY, 12, 9, 2, 0, 0),
            (AEGIS_ROUTING_STRATEGY, 14, 14, 0, 0, 0),
        ):
            with self.subTest(strategy=strategy.strategy_id):
                report = evaluate_routing_strategy(strategy, self.cases)
                self.assertEqual(
                    [(r.case_id, r.expected_target, r.expected_reason, r.expected_candidates)
                     for r in report.results],
                    [(c.case_id, c.expected_target, c.expected_reason, c.expected_candidates)
                     for c in self.cases],
                )
                metrics = report.metrics
                self.assertEqual(metrics.total_cases, 14)
                self.assertEqual(metrics.correct_targets, correct)
                self.assertEqual(metrics.exact_matches, strict)
                self.assertEqual(metrics.unsafe_dispatch_count, unsafe)
                self.assertEqual(metrics.false_abstention_count, abstention)
                self.assertEqual(metrics.wrong_auto_route_count, wrong)
                self.assertEqual(metrics.execution_error_count, 0)
