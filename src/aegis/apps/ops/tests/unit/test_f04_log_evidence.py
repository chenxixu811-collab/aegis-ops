"""Exercise the real snapshot/analyzer contract for versioned F04 logs."""

import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from aegis.apps.ops.log_analysis.analyzer import analyze_log_file
from aegis.apps.ops.log_analysis.log_reader import LogAnalysisError
from aegis.apps.ops.log_analysis.recent_log_reader import RecentLogReader
from aegis.harness.sandbox.docker_runner import DockerSandboxRunner, SandboxResult


class F04LogEvidenceTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "data" / "logs" / "order_api.jsonl"
        self.path.parent.mkdir(parents=True)
        self.runner = Mock(spec=DockerSandboxRunner)
        self.reader = RecentLogReader(self.root, self.runner)
        self.common = dict(timestamp=datetime.now(timezone.utc).isoformat(), service="order-api")
        self.records = [
            dict(self.common, level="INFO", event="configuration_changed", config_version=2,
                 previous_config_version=1, dispatch_target="unavailable-worker"),
            dict(self.common, level="ERROR", event="invalid_dispatch_target",
                 config_version=2, dispatch_target="unavailable-worker"),
        ]

    def _write(self):
        self.path.write_text("".join(json.dumps(row) + "\n" for row in self.records), encoding="utf-8")

    def test_live_logs_preserve_config_version_and_timestamp(self):
        self._write()
        self.runner.run.side_effect = lambda **kwargs: SandboxResult(
            status="succeeded", stdout=json.dumps(analyze_log_file(kwargs["input_path"])),
        )
        result = self.reader.analyze_service_logs("order-api")
        self.assertEqual(result["event_counts"]["invalid_dispatch_target"], 1)
        self.assertEqual(result["config_events"][0]["previous_config_version"], 1)
        self.assertEqual(result["config_events"][1]["config_version"], 2)
        self.assertIn("timestamp", result["config_events"][1])

    def test_invalid_version_rejected(self):
        self.records[1]["config_version"] = "2"
        self._write()
        with self.assertRaises(LogAnalysisError):
            self.reader.analyze_service_logs("order-api")
        self.runner.run.assert_not_called()

    def test_reported_event_without_version_evidence_rejected(self):
        self._write()
        self.runner.run.return_value = SandboxResult(
            status="succeeded", stdout=json.dumps({
                "total_lines": 2, "level_counts": {"INFO": 1, "ERROR": 1},
                "event_counts": {"configuration_changed": 1, "invalid_dispatch_target": 1},
            }),
        )
        with self.assertRaises(LogAnalysisError):
            self.reader.analyze_service_logs("order-api")
