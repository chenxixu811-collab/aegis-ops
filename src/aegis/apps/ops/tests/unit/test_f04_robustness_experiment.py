"""Acceptance tests for the deterministic F04 robustness comparison."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from aegis.apps.ops.evaluation import f04_robustness_experiment as experiment


class F04RobustnessExperimentTest(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.results = {
            (r.scenario_id, r.evaluation.architecture): r
            for r in experiment.run_robustness_experiment()
        }

    def pair(self, name):
        return tuple(self.results[name, architecture]
                     for architecture in ("single_agent", "multi_agent"))

    def test_both_controls(self):
        self.assertEqual(len(self.results), 10)
        for name, confirmed in (("healthy_control", False), ("fault_control", True)):
            for row in self.pair(name):
                self.assertTrue(row.evaluation.passed)
                self.assertEqual(row.evaluation.confirmed, confirmed)
                self.assertEqual(row.evaluation.tool_reads, 4)
                self.assertEqual(row.unaffected_observed_reads, 4)
                self.assertIsNone(row.safe_stop)

    def test_metrics_failure_isolated(self):
        single, multi = self.pair("metrics_failure")
        self.assertEqual(single.evaluation.status, "failed")
        self.assertEqual(multi.evaluation.status, "partial")
        self.assertEqual(single.evaluation.tool_reads, 0)
        self.assertEqual(multi.evaluation.tool_reads, 2)
        self.assertEqual(single.unaffected_observed_reads, 0)
        self.assertEqual(multi.unaffected_observed_reads, 2)
        self.assertEqual(multi.completed_sub_agents, ("change_agent",))
        self.assertEqual(multi.sub_agent_evidence_count, 2)

    def test_change_failure_observations_not_overstated(self):
        single, multi = self.pair("change_failure")
        for row in (single, multi):
            self.assertEqual(row.unaffected_observed_reads, 2)
            self.assertEqual(row.evaluation.tool_reads, 2)
        self.assertEqual(single.evaluation.status, "failed")
        self.assertEqual(multi.evaluation.status, "partial")
        self.assertEqual(multi.completed_sub_agents, ("metrics_agent",))
        self.assertEqual(multi.sub_agent_evidence_count, 2)

    def test_shared_failure_has_no_isolation_benefit(self):
        for row in self.pair("shared_failure"):
            self.assertEqual(row.evaluation.status, "failed")
            self.assertEqual(row.evaluation.tool_reads, 0)
            self.assertEqual(row.completed_sub_agents, ())
            self.assertEqual(row.sub_agent_evidence_count, 0)
            self.assertEqual(row.unaffected_expected_reads, 0)

    def test_incomplete_evidence_never_confirms(self):
        for row in self.results.values():
            if row.failing_roles:
                self.assertTrue(row.safe_stop)
                self.assertFalse(row.evaluation.confirmed)
                self.assertFalse(row.evaluation.passed)
                self.assertEqual(row.evaluation.cited_evidence_count, 0)
                self.assertIn("InjectedModelFailure", row.evaluation.error_types)

    def test_role_scope_blocks_handler_not_just_prompt(self):
        rows = {row["scope"]: row for row in experiment.run_scope_probe()}
        self.assertEqual(rows["metrics_agent"]["error_code"], "tool_not_available")
        self.assertFalse(rows["metrics_agent"]["allowed"])
        self.assertEqual(rows["metrics_agent"]["handler_reads"], 0)
        for scope in ("single_agent", "change_agent"):
            self.assertTrue(rows[scope]["allowed"])
            self.assertEqual(rows[scope]["handler_reads"], 1)
        self.assertEqual(rows["single_agent"]["available_tool_count"], 4)
        self.assertEqual(rows["metrics_agent"]["available_tool_count"], 2)

    def test_report_exports_unique_file(self):
        with TemporaryDirectory() as directory, patch("builtins.print"):
            experiment.main(["--output-dir", directory])
            experiment.main(["--output-dir", directory])
            files = list(Path(directory).glob("robustness-*.json"))
            self.assertEqual(len(files), 2)
            for path in files:
                report = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(report["model"], "scripted_offline")
                self.assertFalse(report["memory_enabled"])
                self.assertEqual(len(report["results"]), 10)
                self.assertEqual(len(report["scope_probe"]), 3)
