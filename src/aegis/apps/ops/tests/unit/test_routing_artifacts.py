"""Acceptance tests for complete offline routing experiment artifacts."""

from dataclasses import FrozenInstanceError, asdict
from datetime import datetime, timedelta, timezone
import json
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from aegis.apps.ops.evaluation import routing_artifacts
from aegis.apps.ops.evaluation.routing_artifacts import (
    ROUTING_EXPERIMENT_SCHEMA_VERSION,
    RoutingExperimentArtifact,
    build_routing_experiment_payload,
    routing_experiment_json_default,
    run_routing_experiment,
)
from aegis.apps.ops.evaluation.routing_cases import build_routing_benchmark_cases
from aegis.apps.ops.evaluation.routing_comparison import run_routing_comparison
from aegis.apps.ops.evaluation.routing_strategies import (
    AEGIS_ROUTING_STRATEGY,
    RoutingStrategy,
)


class RoutingExperimentArtifactTest(TestCase):
    def setUp(self):
        self.cases = build_routing_benchmark_cases()

    def test_default_experiment_retains_complete_dataset_and_report(self):
        artifact = run_routing_experiment()
        self.assertIsInstance(artifact, RoutingExperimentArtifact)
        self.assertEqual(artifact.schema_version, ROUTING_EXPERIMENT_SCHEMA_VERSION)
        self.assertEqual(artifact.schema_version, 1)
        self.assertEqual(artifact.cases, self.cases)
        self.assertEqual(artifact.report.case_ids, tuple(case.case_id for case in self.cases))
        self.assertEqual(artifact.report.total_cases, 14)
        self.assertEqual(artifact.report.total_strategies, 4)
        self.assertEqual(artifact.report.total_evaluations, 56)

    def test_experiments_get_distinct_uuid4_ids(self):
        cases = self.cases[:1]
        strategies = (AEGIS_ROUTING_STRATEGY,)
        first = run_routing_experiment(strategies, cases)
        second = run_routing_experiment(strategies, cases)
        for artifact in (first, second):
            self.assertIsInstance(artifact.experiment_id, UUID)
            self.assertEqual(artifact.experiment_id.version, 4)
        self.assertNotEqual(first.experiment_id, second.experiment_id)
        with self.assertRaises(FrozenInstanceError):
            first.experiment_id = second.experiment_id

    def test_experiment_records_timezone_aware_utc_start_and_finish(self):
        artifact = run_routing_experiment((AEGIS_ROUTING_STRATEGY,), self.cases[:1])
        self.assertEqual(artifact.started_at.utcoffset(), timedelta(0))
        self.assertEqual(artifact.finished_at.utcoffset(), timedelta(0))
        self.assertLessEqual(artifact.started_at, artifact.finished_at)

    def test_default_dataset_is_built_once_and_passed_by_identity(self):
        with patch.object(routing_artifacts, "build_routing_benchmark_cases",
                          return_value=self.cases) as builder, patch.object(
            routing_artifacts, "run_routing_comparison", wraps=run_routing_comparison,
        ) as comparison:
            artifact = run_routing_experiment()
        builder.assert_called_once_with()
        comparison.assert_called_once()
        self.assertIs(comparison.call_args.kwargs["cases"], self.cases)
        self.assertIs(artifact.cases, self.cases)
        self.assertIsNone(comparison.call_args.kwargs["strategies"])

    def test_custom_dataset_and_strategies_do_not_trigger_default_builder(self):
        cases = (self.cases[2], self.cases[0])
        strategies = (AEGIS_ROUTING_STRATEGY,)
        with patch.object(routing_artifacts, "build_routing_benchmark_cases") as builder:
            artifact = run_routing_experiment(strategies, cases)
        builder.assert_not_called()
        self.assertIs(artifact.cases, cases)
        self.assertEqual(artifact.report.case_ids, ("R003", "R001"))
        self.assertEqual(artifact.report.total_strategies, 1)
        self.assertEqual(artifact.report.total_evaluations, 2)

    def test_invalid_experiment_configuration_does_not_run_selector(self):
        selector = Mock()
        strategy = RoutingStrategy("candidate", "Never called", selector)
        with self.assertRaisesRegex(ValueError, "cases must not be empty"):
            run_routing_experiment((strategy,), ())
        with self.assertRaisesRegex(ValueError, "strategies must not be empty"):
            run_routing_experiment((), self.cases)
        selector.assert_not_called()

    def test_payload_preserves_dataset_fields_summary_and_raw_results(self):
        artifact = run_routing_experiment()
        payload = build_routing_experiment_payload(artifact)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["experiment_id"], str(artifact.experiment_id))
        self.assertEqual(payload["started_at"], artifact.started_at.isoformat())
        self.assertEqual(payload["finished_at"], artifact.finished_at.isoformat())
        self.assertEqual(payload["dataset"], [asdict(case) for case in artifact.cases])
        self.assertEqual(payload["summary"]["total_evaluations"], 56)
        self.assertEqual(len(payload["strategy_results"]), 4)
        for item, saved in zip(artifact.report.strategy_reports, payload["strategy_results"], strict=True):
            self.assertEqual(saved["strategy_id"], item.strategy_id)
            self.assertEqual(saved["results"], [
                {**asdict(result), "target_correct": result.target_correct, "passed": result.passed}
                for result in item.results
            ])

    def test_failed_selector_outcome_survives_payload_serialization(self):
        selector = Mock(side_effect=RuntimeError("private provider detail"))
        strategy = RoutingStrategy("failed", "Failing offline selector", selector)
        artifact = run_routing_experiment((strategy,), self.cases[:1])
        payload = build_routing_experiment_payload(artifact)
        record = payload["strategy_results"][0]["results"][0]
        self.assertEqual(record["error_type"], "RuntimeError")
        self.assertIsNone(record["actual_target"])
        self.assertFalse(record["target_correct"])
        self.assertFalse(record["passed"])
        self.assertEqual(payload["summary"]["strategies"][0]["execution_error_count"], 1)
        self.assertNotIn("private provider detail", repr(payload))

    def test_json_default_converts_only_supported_special_types(self):
        value = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
        identifier = uuid4()
        self.assertEqual(routing_experiment_json_default(value), value.isoformat())
        self.assertEqual(routing_experiment_json_default(identifier), str(identifier))
        with self.assertRaisesRegex(TypeError, "Unsupported experiment value"):
            routing_experiment_json_default(object())

    def test_strict_json_roundtrip_preserves_nested_observations_and_nulls(self):
        artifact = run_routing_experiment()
        payload = build_routing_experiment_payload(artifact)
        decoded = json.loads(json.dumps(
            payload, default=routing_experiment_json_default, allow_nan=False,
        ))
        self.assertEqual(decoded["experiment_id"], str(artifact.experiment_id))
        self.assertEqual(len(decoded["dataset"]), 14)
        self.assertEqual(decoded["dataset"][0]["case_id"], "R001")
        self.assertIsNone(decoded["dataset"][0]["pool"])
        case = artifact.cases[1]
        self.assertEqual(decoded["dataset"][1]["pool"]["sampled_at"], case.pool.sampled_at.isoformat())
        self.assertEqual(decoded["dataset"][1]["config"]["ended_at"], case.config.ended_at.isoformat())
        self.assertEqual(decoded["dataset"][1]["expected_candidates"], ["f02"])
        self.assertIsNone(decoded["summary"]["strategies"][0]["dispatch_precision"])
        self.assertEqual(sum(len(s["results"]) for s in decoded["strategy_results"]), 56)

    def test_payload_is_independent_of_original_experiment(self):
        artifact = run_routing_experiment()
        payload = build_routing_experiment_payload(artifact)
        payload["dataset"][1]["pool"]["capacity"] = -1
        payload["summary"]["strategies"][0]["confusion_matrix"]["manual_review"]["manual_review"] = 0
        payload["strategy_results"][0]["results"].clear()
        self.assertEqual(artifact.cases[1].pool.capacity, 4)
        self.assertEqual(artifact.report.strategy_reports[0].metrics.confusion_matrix["manual_review"]["manual_review"], 10)
        self.assertEqual(artifact.report.total_evaluations, 56)
