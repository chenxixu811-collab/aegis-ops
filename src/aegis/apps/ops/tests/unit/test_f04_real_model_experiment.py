"""Offline architecture comparison tests; never sends real provider requests."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from aegis.apps.ops.evaluation import f04_real_model_experiment as experiment
from aegis.apps.ops.evaluation.f04_robustness_experiment import (
    ALL_TOOLS, ROLE_TOOLS, ScriptedModel,
)
from aegis.harness.observability import observe_provider_call


class UsageModel(ScriptedModel):
    def __init__(self, tools, mode="complete"):
        super().__init__(tools, ())
        self.mode = mode

    def decide(self, request):
        def response():
            if self.mode == "failed":
                raise RuntimeError("simulated provider failure")
            usage = SimpleNamespace(prompt_tokens=10, completion_tokens=2, total_tokens=12)
            return SimpleNamespace(usage=usage if self.mode == "complete" else None)
        observe_provider_call(response)
        return super().decide(request)


def report(repeats=1, mode="complete"):
    return experiment.build_report(
        repeats=repeats, model="offline-test",
        single_factory=lambda: UsageModel(ALL_TOOLS, mode),
        multi_factory=lambda role: UsageModel(ROLE_TOOLS[role], mode),
    )


class RealModelExperimentTest(TestCase):
    def test_all_strategies_same_evidence_and_correct_diagnosis(self):
        data = report()
        self.assertEqual(len(data["results"]), 6)
        self.assertFalse(data["memory_enabled"])
        for row in data["results"]:
            self.assertTrue(row["passed"], row)
            self.assertEqual(row["cited_evidence_count"], 4)
            self.assertEqual(row["tool_reads"], 4)
            self.assertEqual(row["confirmed"], row["expected_confirmed"])

    def test_usage_counts_are_isolated_per_trial(self):
        for row in report()["results"]:
            calls = 5 if row["strategy"] == "single_agent" else 6
            usage = row["usage"]
            self.assertEqual(row["model_calls"], calls)
            self.assertEqual(usage["provider_requests"], calls)
            self.assertEqual(usage["prompt_tokens"], 10 * calls)
            self.assertEqual(usage["completion_tokens"], 2 * calls)
            self.assertEqual(usage["total_tokens"], 12 * calls)
            self.assertTrue(usage["usage_complete"], row)
            self.assertEqual(usage["loop_segments"], 1 if calls == 5 else 2)

    def test_missing_provider_usage_remains_none(self):
        data = report(mode="missing")
        for row in data["results"]:
            self.assertTrue(row["passed"])
            self.assertIsNone(row["usage"]["total_tokens"])
            self.assertFalse(row["usage"]["usage_complete"])
            self.assertEqual(row["usage"]["usage_missing_responses"], row["model_calls"])
        for summary in data["summary"].values():
            self.assertIsNone(summary["observed_total_tokens"])
            self.assertEqual(summary["complete_usage_trials"], 0)

    def test_provider_failures_count_as_failed_trials(self):
        data = report(mode="failed")
        self.assertEqual(len(data["results"]), 6)
        for row in data["results"]:
            self.assertFalse(row["passed"])
            self.assertFalse(row["usage"]["usage_complete"])
            self.assertGreater(row["usage"]["provider_failures"], 0)
            self.assertIsNone(row["usage"]["total_tokens"])
        self.assertEqual(data["parallel_vs_single"]["both_passed_pairs"], 0)
        self.assertIsNone(data["parallel_vs_single"]["both_passed_speedup"])

    def test_three_repeats_balance_order_and_preserve_pairs(self):
        data = report(repeats=3)
        self.assertEqual(len(data["results"]), 18)
        for case_id in ("M001", "M002"):
            starts = [next(row["strategy"] for row in data["results"]
                           if row["case_id"] == case_id and row["repeat"] == repeat)
                      for repeat in (1, 2, 3)]
            self.assertCountEqual(starts, experiment.STRATEGIES)
        self.assertEqual(data["parallel_vs_single"]["total_pairs"], 6)
        self.assertEqual(data["parallel_vs_sequential"]["both_passed_pairs"], 6)

    def test_infrastructure_failure_preserved_without_invented_counts(self):
        with patch.object(experiment, "evaluate_f04_multi_agent", side_effect=RuntimeError):
            data = report()
        self.assertEqual(len(data["results"]), 6)
        for row in data["results"]:
            if row["strategy"] != "single_agent":
                self.assertFalse(row["passed"])
                self.assertIsNone(row["model_calls"])
                self.assertFalse(row["usage"]["telemetry_complete"])

    def test_partial_usage_does_not_count_as_complete(self):
        def factory(tools):
            class PartialModel(UsageModel):
                def decide(self, request):
                    self.mode = "missing" if self.index == 0 else "complete"
                    return super().decide(request)
            return PartialModel(tools)
        data = experiment.build_report(model="offline", single_factory=lambda: factory(ALL_TOOLS),
            multi_factory=lambda role: factory(ROLE_TOOLS[role]))
        for row in data["results"]:
            self.assertGreater(row["usage"]["total_tokens"], 0)
            self.assertFalse(row["usage"]["usage_complete"])

    def test_cli_requires_explicit_real_flag(self):
        with patch.object(experiment, "build_report") as build:
            with self.assertRaises(SystemExit) as error:
                experiment.main([])
            self.assertEqual(error.exception.code, 2)
            build.assert_not_called()

    def test_invalid_repeat_count_rejected_before_calls(self):
        for value in (0, 11, True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                report(repeats=value)
