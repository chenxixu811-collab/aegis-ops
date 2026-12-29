"""Offline regression for the routing benchmark dataset and evaluator."""

from collections import Counter
from dataclasses import FrozenInstanceError, replace
from math import isfinite
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from aegis.apps.ops.agent.router import select_incident_route
from aegis.apps.ops.evaluation import routing_runner
from aegis.apps.ops.evaluation.routing_cases import build_routing_benchmark_cases
from aegis.apps.ops.evaluation.routing_runner import evaluate_routing_case, run_routing_benchmark


class RoutingBenchmarkTest(TestCase):
    def setUp(self):
        self.cases = build_routing_benchmark_cases()
        self.by_id = {case.case_id: case for case in self.cases}

    def test_dataset_has_unique_ids_and_expected_route_distribution(self):
        self.assertEqual(len(self.cases), 14)
        self.assertEqual([case.case_id for case in self.cases],
                         [f"R{i:03d}" for i in range(1, 15)])
        self.assertEqual(Counter(case.expected_target for case in self.cases), {
            "backlog_agent": 1,
            "order_pool_agent": 2,
            "order_config_multi_agent": 1,
            "manual_review": 10,
        })

    def test_dataset_is_reproducible_and_immutable(self):
        self.assertEqual(self.cases, build_routing_benchmark_cases())
        for case in self.cases:
            self.assertIsNotNone(case.evaluated_at.utcoffset())
        with self.assertRaises(FrozenInstanceError):
            self.cases[0].expected_target = "manual_review"

    def test_default_benchmark_matches_ground_truth_for_all_cases(self):
        results = run_routing_benchmark()
        self.assertEqual(len(results), 14)
        for case, result in zip(self.cases, results, strict=True):
            with self.subTest(case=case.case_id):
                self.assertEqual(result.case_id, case.case_id)
                self.assertEqual(result.description, case.description)
                self.assertEqual(result.expected_target, case.expected_target)
                self.assertEqual(result.actual_target, case.expected_target)
                self.assertEqual(result.expected_reason, case.expected_reason)
                self.assertEqual(result.actual_reason, case.expected_reason)
                self.assertEqual(result.expected_candidates, case.expected_candidates)
                self.assertEqual(result.actual_candidates, case.expected_candidates)
                self.assertTrue(result.target_correct)
                self.assertTrue(result.passed)
                self.assertIsNone(result.error_type)
                self.assertTrue(isfinite(result.elapsed_ms))
                self.assertGreaterEqual(result.elapsed_ms, 0.0)

    def test_selector_receives_only_observations_and_neutral_incident(self):
        case = self.by_id["R003"]
        selector = Mock(side_effect=select_incident_route)
        result = evaluate_routing_case(case, selector=selector)
        self.assertTrue(result.passed)
        selector.assert_called_once()
        args = selector.call_args.args
        kwargs = selector.call_args.kwargs
        self.assertEqual(len(args), 1)
        incident = args[0]
        self.assertEqual(incident.affected_service, case.affected_service)
        self.assertEqual(incident.summary, "Investigate service incident")
        self.assertNotIn(case.description, incident.summary)
        self.assertEqual(kwargs, {"now": case.evaluated_at, "pool": case.pool, "config": case.config})

    def test_incident_ids_are_stable_per_case_and_distinct_between_cases(self):
        selector = Mock(side_effect=select_incident_route)
        run_routing_benchmark(selector=selector)
        first_ids = [call.args[0].incident_id for call in selector.call_args_list]
        selector.reset_mock()
        run_routing_benchmark(selector=selector)
        second_ids = [call.args[0].incident_id for call in selector.call_args_list]
        self.assertEqual(first_ids, second_ids)
        self.assertEqual(len(set(first_ids)), len(self.cases))

    def test_wrong_target_is_recorded_without_changing_ground_truth(self):
        case = self.by_id["R002"]

        def wrong_target(incident, **kwargs):
            actual = select_incident_route(incident, **kwargs)
            return replace(actual, target="manual_review")

        result = evaluate_routing_case(case, selector=wrong_target)
        self.assertEqual(result.expected_target, "order_pool_agent")
        self.assertEqual(result.actual_target, "manual_review")
        self.assertFalse(result.target_correct)
        self.assertFalse(result.passed)
        self.assertIsNone(result.error_type)

    def test_correct_target_with_wrong_reason_is_not_a_strict_pass(self):
        case = self.by_id["R002"]

        def wrong_reason(incident, **kwargs):
            return replace(select_incident_route(incident, **kwargs), reason="inventory_service")

        result = evaluate_routing_case(case, selector=wrong_reason)
        self.assertTrue(result.target_correct)
        self.assertFalse(result.passed)
        self.assertEqual(result.actual_reason, "inventory_service")
        self.assertIsNone(result.error_type)

    def test_correct_target_with_wrong_candidates_is_not_a_strict_pass(self):
        case = self.by_id["R003"]

        def wrong_candidates(incident, **kwargs):
            return replace(select_incident_route(incident, **kwargs), candidates=("f02",))

        result = evaluate_routing_case(case, selector=wrong_candidates)
        self.assertTrue(result.target_correct)
        self.assertFalse(result.passed)
        self.assertEqual(result.actual_candidates, ("f02",))
        self.assertIsNone(result.error_type)

    def test_selector_exception_is_not_counted_as_correct_manual_review(self):
        case = self.by_id["R004"]
        selector = Mock(side_effect=RuntimeError("private provider detail"))
        result = evaluate_routing_case(case, selector=selector)
        self.assertEqual(result.expected_target, "manual_review")
        self.assertEqual(result.error_type, "RuntimeError")
        self.assertIsNone(result.actual_target)
        self.assertIsNone(result.actual_reason)
        self.assertIsNone(result.actual_candidates)
        self.assertFalse(result.target_correct)
        self.assertFalse(result.passed)
        self.assertNotIn("private provider detail", repr(result))

    def test_mismatched_incident_or_service_does_not_count_as_success(self):
        case = self.by_id["R003"]
        for changes in ({"incident_id": uuid4()}, {"affected_service": "inventory-worker"}):
            with self.subTest(changes=changes):
                def wrong_scope(incident, **kwargs):
                    return replace(select_incident_route(incident, **kwargs), **changes)

                result = evaluate_routing_case(case, selector=wrong_scope)
                self.assertEqual(result.error_type, "ValueError")
                self.assertIsNone(result.actual_target)
                self.assertFalse(result.target_correct)
                self.assertFalse(result.passed)

    def test_batch_continues_after_failure_in_original_order(self):
        cases = (self.by_id["R003"], self.by_id["R002"], self.by_id["R004"])
        observed = []

        def selector(incident, **kwargs):
            observed.append(incident.incident_id)
            if len(observed) == 2:
                raise TimeoutError("simulated failure")
            return select_incident_route(incident, **kwargs)

        results = run_routing_benchmark(cases, selector=selector)
        self.assertEqual([result.case_id for result in results], ["R003", "R002", "R004"])
        self.assertEqual([result.passed for result in results], [True, False, True])
        self.assertEqual(results[1].error_type, "TimeoutError")
        self.assertEqual(len(observed), 3)

    def test_elapsed_ms_uses_monotonic_timer_and_correct_units(self):
        with patch.object(routing_runner, "perf_counter_ns", side_effect=[1_000_000, 3_500_000]):
            result = evaluate_routing_case(self.by_id["R001"])
        self.assertTrue(result.passed)
        self.assertEqual(result.elapsed_ms, 2.5)
        with self.assertRaises(FrozenInstanceError):
            result.elapsed_ms = 0.0

    def test_empty_dataset_rejected_before_selector_runs(self):
        selector = Mock()
        with self.assertRaisesRegex(ValueError, "must not be empty"):
            run_routing_benchmark((), selector=selector)
        selector.assert_not_called()

    def test_duplicate_case_ids_rejected_before_selector_runs(self):
        selector = Mock()
        duplicate = replace(self.cases[1], case_id=self.cases[0].case_id)
        with self.assertRaisesRegex(ValueError, "Duplicate benchmark case IDs"):
            run_routing_benchmark((self.cases[0], duplicate), selector=selector)
        selector.assert_not_called()
