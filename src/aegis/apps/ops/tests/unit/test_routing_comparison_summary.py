"""Acceptance tests for automation metrics and comparison JSON reporting."""

from contextlib import redirect_stdout
from dataclasses import asdict, replace
from io import StringIO
import json
from unittest import TestCase
from unittest.mock import patch

from aegis.apps.ops.evaluation import routing_comparison
from aegis.apps.ops.evaluation.routing_comparison import (
    build_routing_comparison_summary,
    run_routing_comparison,
)
from aegis.apps.ops.evaluation.routing_metrics import calculate_routing_metrics
from aegis.apps.ops.evaluation.routing_runner import RoutingCaseResult


class RoutingComparisonSummaryTest(TestCase):
    @staticmethod
    def row(case_id, expected, actual, *, error=None, reason_correct=True):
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
            description="Offline metric sample",
            expected_target=expected,
            actual_target=actual,
            expected_reason=reasons[expected],
            actual_reason=reasons.get(actual) if reason_correct else "unsupported_service",
            expected_candidates=candidates[expected],
            actual_candidates=candidates.get(actual),
            elapsed_ms=1.0,
            error_type=error,
        )

    def test_four_strategies_automation_metrics_match_expected_counts_and_rates(self):
        report = run_routing_comparison()
        expected = {
            "always_manual": (0, 0, 14, 0.0, None, 0.0, 1.0),
            "service_only": (13, 3, 1, 13 / 14, 3 / 13, 3 / 4, 1 / 14),
            "signal_only": (6, 4, 8, 6 / 14, 4 / 6, 1.0, 8 / 14),
            "aegis_router": (4, 4, 10, 4 / 14, 1.0, 1.0, 10 / 14),
        }
        for item in report.strategy_reports:
            with self.subTest(strategy=item.strategy_id):
                m = item.metrics
                self.assertEqual(
                    (m.actual_auto_dispatch_count, m.correct_auto_dispatch_count,
                     m.actual_manual_review_count, m.automation_coverage,
                     m.dispatch_precision, m.automation_recall, m.manual_review_rate),
                    expected[item.strategy_id],
                )

    def test_mixed_predictions_use_distinct_denominators(self):
        rows = (
            self.row("1", "manual_review", "manual_review"),
            self.row("2", "manual_review", "order_pool_agent"),
            self.row("3", "order_config_multi_agent", "manual_review"),
            self.row("4", "order_pool_agent", "order_config_multi_agent"),
            self.row("5", "backlog_agent", "backlog_agent"),
            self.row("6", "order_config_multi_agent", "order_config_multi_agent", reason_correct=False),
            self.row("7", "manual_review", None, error="TimeoutError"),
            self.row("8", "order_pool_agent", None, error="RuntimeError"),
        )
        m = calculate_routing_metrics(rows)
        self.assertEqual(m.automatic_route_cases, 5)
        self.assertEqual(m.actual_auto_dispatch_count, 4)
        self.assertEqual(m.correct_auto_dispatch_count, 2)
        self.assertEqual(m.actual_manual_review_count, 2)
        self.assertEqual(m.execution_error_count, 2)
        self.assertEqual(m.automation_coverage, 4 / 8)
        self.assertEqual(m.dispatch_precision, 2 / 4)
        self.assertEqual(m.automation_recall, 2 / 5)
        self.assertEqual(m.manual_review_rate, 2 / 8)
        self.assertEqual(m.actual_auto_dispatch_count + m.actual_manual_review_count
                         + m.execution_error_count, m.total_cases)
        self.assertAlmostEqual(m.automation_coverage + m.manual_review_rate
                               + m.execution_error_rate, 1.0)

    def test_no_auto_dispatch_gives_undefined_precision(self):
        m = calculate_routing_metrics((
            self.row("1", "order_pool_agent", "manual_review"),
        ))
        self.assertEqual(m.automation_coverage, 0.0)
        self.assertIsNone(m.dispatch_precision)
        self.assertEqual(m.automation_recall, 0.0)
        self.assertEqual(m.manual_review_rate, 1.0)

    def test_no_expected_auto_dispatch_gives_undefined_recall(self):
        m = calculate_routing_metrics((
            self.row("1", "manual_review", "order_pool_agent"),
        ))
        self.assertIsNone(m.automation_recall)
        self.assertEqual(m.dispatch_precision, 0.0)
        self.assertEqual(m.automation_coverage, 1.0)
        self.assertEqual(m.manual_review_rate, 0.0)

    def test_execution_error_overrides_stale_actual_route(self):
        rows = (
            self.row("1", "order_pool_agent", "order_pool_agent", error="RuntimeError"),
            self.row("2", "manual_review", "manual_review", error="TimeoutError"),
        )
        m = calculate_routing_metrics(rows)
        self.assertEqual(m.execution_error_count, 2)
        self.assertEqual(m.actual_auto_dispatch_count, 0)
        self.assertEqual(m.actual_manual_review_count, 0)
        self.assertEqual(m.correct_auto_dispatch_count, 0)
        self.assertEqual(m.automation_coverage, 0.0)
        self.assertEqual(m.manual_review_rate, 0.0)
        self.assertIsNone(m.dispatch_precision)
        self.assertEqual(m.automation_recall, 0.0)

    def test_correct_target_counts_even_if_reason_does_not_match(self):
        m = calculate_routing_metrics((
            self.row("1", "order_config_multi_agent", "order_config_multi_agent", reason_correct=False),
        ))
        self.assertEqual(m.exact_matches, 0)
        self.assertEqual(m.correct_auto_dispatch_count, 1)
        self.assertEqual(m.dispatch_precision, 1.0)
        self.assertEqual(m.automation_recall, 1.0)

    def test_summary_contains_metadata_and_all_metric_fields(self):
        report = run_routing_comparison()
        summary = build_routing_comparison_summary(report)
        self.assertEqual(summary["total_cases"], 14)
        self.assertEqual(summary["total_strategies"], 4)
        self.assertEqual(summary["total_evaluations"], 56)
        self.assertEqual(summary["case_ids"], list(report.case_ids))
        for item, row in zip(report.strategy_reports, summary["strategies"], strict=True):
            self.assertEqual(row, {
                "strategy_id": item.strategy_id,
                "description": item.description,
                **asdict(item.metrics),
            })
            self.assertNotIn("results", row)
            self.assertEqual(len(item.results), 14)

    def test_summary_serialization_does_not_mutate_original_report(self):
        report = run_routing_comparison()
        summary = build_routing_comparison_summary(report)
        summary["case_ids"].clear()
        summary["strategies"][0]["confusion_matrix"]["manual_review"]["manual_review"] = 0
        self.assertEqual(len(report.case_ids), 14)
        self.assertEqual(report.strategy_reports[0].metrics.confusion_matrix["manual_review"]["manual_review"], 10)
        self.assertEqual(report.total_evaluations, 56)

    def test_summary_round_trips_strict_json_with_null_precision(self):
        summary = build_routing_comparison_summary(run_routing_comparison())
        decoded = json.loads(json.dumps(summary, allow_nan=False))
        self.assertEqual(decoded, summary)
        self.assertIsNone(decoded["strategies"][0]["dispatch_precision"])

    def test_cli_prints_one_json_report_without_reexecuting_experiment(self):
        report = run_routing_comparison()
        expected = build_routing_comparison_summary(report)
        stdout = StringIO()
        with patch.object(routing_comparison, "run_routing_comparison", return_value=report) as runner:
            with redirect_stdout(stdout):
                routing_comparison.main()
        runner.assert_called_once_with()
        self.assertEqual(json.loads(stdout.getvalue()), expected)
