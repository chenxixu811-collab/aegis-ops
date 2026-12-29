"""Offline comparison accounting; no asserted wall-clock improvement."""

from unittest import TestCase

from aegis.apps.ops.evaluation.f04_parallel_experiment import build_report


class ParallelExperimentTest(TestCase):
    def test_same_evidence_and_budgets(self):
        report = build_report(0)
        self.assertEqual(len(report["results"]), 6)
        self.assertTrue(all(row["passed"] for row in report["results"]))
        self.assertTrue(all(row["tool_reads"] == 4 for row in report["results"]))
        self.assertTrue(all(row["cited_evidence_count"] == 4 for row in report["results"]))
        summary = report["summary"]
        self.assertEqual(summary["single_agent"]["model_calls"], 10)
        self.assertEqual(summary["sequential_multi_agent"]["model_calls"], 12)
        self.assertEqual(summary["parallel_multi_agent"]["model_calls"], 12)
        self.assertEqual(report["model"], "scripted_offline")

    def test_invalid_simulated_delays(self):
        for delay in (-1, float("nan"), float("inf"), True, 6):
            with self.subTest(delay=delay), self.assertRaises(ValueError):
                build_report(delay)
