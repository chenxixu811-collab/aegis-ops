"""Independent metric arithmetic and validation tests for routing evaluation."""

from dataclasses import asdict, replace
from unittest import TestCase
from unittest.mock import patch

from aegis.apps.ops.evaluation import routing_metrics
from aegis.apps.ops.evaluation.routing_metrics import (
    ROUTE_TARGETS,
    calculate_routing_metrics,
    evaluate_routing_benchmark,
)
from aegis.apps.ops.evaluation.routing_runner import RoutingCaseResult


class RoutingMetricsTest(TestCase):
    @staticmethod
    def row(case_id, expected, actual, *, latency=1.0, error=None,
            reason_correct=True, candidates_correct=True):
        reasons = {
            "backlog_agent": "inventory_service",
            "order_pool_agent": "pool_exhaustion_signal",
            "order_config_multi_agent": "configuration_error_signal",
            "manual_review": "no_matching_signal",
        }
        candidates = {
            "backlog_agent": ("f01", "f03"),
            "order_pool_agent": ("f02",),
            "order_config_multi_agent": ("f04",),
            "manual_review": (),
        }
        return RoutingCaseResult(
            case_id=case_id,
            description="Metric test case",
            expected_target=expected,
            actual_target=actual,
            expected_reason=reasons[expected],
            actual_reason=(
                reasons.get(actual) if reason_correct else "unsupported_service"
            ),
            expected_candidates=candidates[expected],
            actual_candidates=(
                candidates.get(actual) if candidates_correct else ("f01",)
            ),
            elapsed_ms=latency,
            error_type=error,
        )

    def mixed_rows(self):
        return (
            self.row("1", "manual_review", "manual_review", latency=1),
            self.row("2", "manual_review", "order_pool_agent", latency=2),
            self.row("3", "order_config_multi_agent", "manual_review", latency=3),
            self.row("4", "order_pool_agent", "order_config_multi_agent", latency=4),
            self.row("5", "backlog_agent", "backlog_agent", latency=5),
            self.row("6", "order_config_multi_agent", "order_config_multi_agent",
                     latency=6, reason_correct=False),
            self.row("7", "manual_review", None, latency=7, error="TimeoutError"),
            self.row("8", "order_pool_agent", None, latency=8, error="RuntimeError"),
        )

    def test_default_benchmark_report_matches_fourteen_case_distribution(self):
        report = evaluate_routing_benchmark()
        self.assertEqual(report.total_cases, 14)
        self.assertEqual(report.correct_targets, 14)
        self.assertEqual(report.exact_matches, 14)
        self.assertEqual(report.routing_accuracy, 1.0)
        self.assertEqual(report.exact_match_accuracy, 1.0)
        self.assertEqual(report.manual_review_cases, 10)
        self.assertEqual(report.automatic_route_cases, 4)
        self.assertEqual(report.unsafe_dispatch_count, 0)
        self.assertEqual(report.false_abstention_count, 0)
        self.assertEqual(report.wrong_auto_route_count, 0)
        self.assertEqual(report.unsafe_dispatch_rate, 0.0)
        self.assertEqual(report.false_abstention_rate, 0.0)
        self.assertEqual(report.execution_error_count, 0)
        self.assertEqual(report.execution_error_rate, 0.0)
        for target, count in zip(ROUTE_TARGETS, (1, 2, 1, 10), strict=True):
            self.assertEqual(report.confusion_matrix[target][target], count)
            self.assertEqual(sum(report.confusion_matrix[target].values()), count)

    def test_mixed_predictions_have_correct_independent_denominators(self):
        report = calculate_routing_metrics(self.mixed_rows())
        self.assertEqual(report.total_cases, 8)
        self.assertEqual(report.correct_targets, 3)
        self.assertEqual(report.exact_matches, 2)
        self.assertAlmostEqual(report.routing_accuracy, 3 / 8)
        self.assertAlmostEqual(report.exact_match_accuracy, 2 / 8)
        self.assertEqual(report.manual_review_cases, 3)
        self.assertEqual(report.automatic_route_cases, 5)
        self.assertEqual(report.unsafe_dispatch_count, 1)
        self.assertEqual(report.false_abstention_count, 1)
        self.assertEqual(report.wrong_auto_route_count, 1)
        self.assertAlmostEqual(report.unsafe_dispatch_rate, 1 / 3)
        self.assertAlmostEqual(report.false_abstention_rate, 1 / 5)
        self.assertEqual(report.execution_error_count, 2)
        self.assertEqual(report.execution_error_rate, 2 / 8)

    def test_confusion_matrix_contains_zeros_and_execution_error_column(self):
        report = calculate_routing_metrics(self.mixed_rows())
        expected = {
            "backlog_agent": {
                "backlog_agent": 1, "order_pool_agent": 0,
                "order_config_multi_agent": 0, "manual_review": 0, "execution_error": 0,
            },
            "order_pool_agent": {
                "backlog_agent": 0, "order_pool_agent": 0,
                "order_config_multi_agent": 1, "manual_review": 0, "execution_error": 1,
            },
            "order_config_multi_agent": {
                "backlog_agent": 0, "order_pool_agent": 0,
                "order_config_multi_agent": 1, "manual_review": 1, "execution_error": 0,
            },
            "manual_review": {
                "backlog_agent": 0, "order_pool_agent": 1,
                "order_config_multi_agent": 0, "manual_review": 1, "execution_error": 1,
            },
        }
        self.assertEqual(report.confusion_matrix, expected)
        self.assertEqual(sum(sum(row.values()) for row in expected.values()), report.total_cases)

    def test_correct_route_with_reason_or_candidates_mismatch_is_not_exact(self):
        rows = (
            self.row("1", "order_pool_agent", "order_pool_agent", reason_correct=False),
            self.row("2", "order_config_multi_agent", "order_config_multi_agent",
                     candidates_correct=False),
        )
        report = calculate_routing_metrics(rows)
        self.assertEqual(report.routing_accuracy, 1.0)
        self.assertEqual(report.exact_match_accuracy, 0.0)
        self.assertEqual(report.wrong_auto_route_count, 0)
        self.assertEqual(report.execution_error_count, 0)

    def test_latency_statistics_include_failed_attempts(self):
        report = calculate_routing_metrics(self.mixed_rows())
        self.assertEqual(report.mean_latency_ms, 4.5)
        self.assertEqual(report.p50_latency_ms, 4.5)
        self.assertEqual(report.p95_latency_ms, 8)
        self.assertEqual(report.max_latency_ms, 8)

    def test_p95_uses_nearest_rank_not_max_or_interpolation(self):
        rows = tuple(
            self.row(str(i), "manual_review", "manual_review", latency=float(i))
            for i in range(20, 0, -1)
        )
        report = calculate_routing_metrics(rows)
        self.assertEqual(report.p95_latency_ms, 19.0)
        self.assertEqual(report.max_latency_ms, 20.0)
        self.assertEqual(report.p50_latency_ms, 10.5)
        self.assertEqual(report.mean_latency_ms, 10.5)

    def test_single_zero_latency_sample_is_valid(self):
        report = calculate_routing_metrics((
            self.row("1", "manual_review", "manual_review", latency=0.0),
        ))
        self.assertEqual(report.mean_latency_ms, 0.0)
        self.assertEqual(report.p50_latency_ms, 0.0)
        self.assertEqual(report.p95_latency_ms, 0.0)
        self.assertEqual(report.max_latency_ms, 0.0)

    def test_no_manual_review_samples_yield_undefined_unsafe_dispatch_rate(self):
        report = calculate_routing_metrics((
            self.row("1", "order_pool_agent", "manual_review"),
        ))
        self.assertEqual(report.manual_review_cases, 0)
        self.assertIsNone(report.unsafe_dispatch_rate)
        self.assertEqual(report.false_abstention_rate, 1.0)
        self.assertIsNone(asdict(report)["unsafe_dispatch_rate"])

    def test_no_automatic_route_samples_yield_undefined_false_abstention_rate(self):
        report = calculate_routing_metrics((
            self.row("1", "manual_review", "order_pool_agent"),
        ))
        self.assertEqual(report.automatic_route_cases, 0)
        self.assertIsNone(report.false_abstention_rate)
        self.assertEqual(report.unsafe_dispatch_rate, 1.0)

    def test_execution_error_overrides_stale_prediction_and_does_not_fake_success(self):
        rows = (
            self.row("1", "manual_review", "manual_review", error="RuntimeError"),
            self.row("2", "order_pool_agent", None, error="ValueError"),
        )
        report = calculate_routing_metrics(rows)
        self.assertEqual(report.correct_targets, 0)
        self.assertEqual(report.exact_matches, 0)
        self.assertEqual(report.execution_error_rate, 1.0)
        self.assertEqual(report.unsafe_dispatch_count, 0)
        self.assertEqual(report.false_abstention_count, 0)
        self.assertEqual(report.wrong_auto_route_count, 0)
        self.assertEqual(report.confusion_matrix["manual_review"]["execution_error"], 1)
        self.assertEqual(report.confusion_matrix["manual_review"]["manual_review"], 0)

    def test_empty_results_rejected(self):
        with self.assertRaisesRegex(ValueError, "must not be empty"):
            calculate_routing_metrics(())

    def test_duplicate_case_ids_rejected(self):
        first = self.row("same", "manual_review", "manual_review")
        second = self.row("same", "order_pool_agent", "order_pool_agent")
        with self.assertRaisesRegex(ValueError, "Duplicate evaluation result IDs"):
            calculate_routing_metrics((first, second))

    def test_invalid_expected_or_actual_targets_rejected(self):
        valid = self.row("1", "manual_review", "manual_review")
        for field, value, message in (
            ("expected_target", "unknown", "Invalid expected"),
            ("actual_target", "unknown", "Invalid actual"),
            ("actual_target", None, "Invalid actual"),
        ):
            with self.subTest(field=field, value=value):
                with self.assertRaisesRegex(ValueError, message):
                    calculate_routing_metrics((replace(valid, **{field: value}),))

    def test_invalid_latency_rejected_even_when_execution_failed(self):
        valid = self.row("1", "manual_review", None, error="RuntimeError")
        for latency in (-0.001, float("nan"), float("inf"), float("-inf")):
            with self.subTest(latency=latency):
                with self.assertRaisesRegex(ValueError, "Invalid evaluation latency"):
                    calculate_routing_metrics((replace(valid, elapsed_ms=latency),))

    def test_evaluation_entrypoint_aggregates_runner_results_once(self):
        rows = self.mixed_rows()
        with patch.object(routing_metrics, "run_routing_benchmark", return_value=rows) as runner:
            report = evaluate_routing_benchmark()
        runner.assert_called_once_with()
        self.assertEqual(report, calculate_routing_metrics(rows))
