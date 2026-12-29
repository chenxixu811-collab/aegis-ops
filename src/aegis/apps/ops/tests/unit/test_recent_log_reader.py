import json

from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from aegis.apps.ops.log_analysis.analyzer import analyze_log_file
from aegis.apps.ops.log_analysis.log_reader import LogAnalysisError
from aegis.apps.ops.log_analysis.recent_log_reader import RecentLogReader

from aegis.harness.sandbox.docker_runner import (
    DockerSandboxRunner,
    SandboxResult,
)


class RecentLogReaderTest(TestCase):

    def setUp(self):
        directory = self.enterContext(
            TemporaryDirectory()
        )

        self.root = Path(directory)

        source_path = (
            self.root / "data" / "logs" / "order_api.jsonl"
        )

        source_path.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "service": "order-api",
            "level": "ERROR",
            "event": "connection_pool_exhausted",
        }

        source_path.write_text(
            json.dumps(record) + "\n",
            encoding="utf-8",
        )

        self.runner = Mock(spec=DockerSandboxRunner)

        self.reader = RecentLogReader(
            project_root=self.root,
            runner=self.runner,
        )

    def test_live_snapshot_analysis(self):

        def execute(analyzer_path, input_path):
            self.assertTrue(input_path.exists())

            statistics = analyze_log_file(input_path)

            return SandboxResult(
                status="succeeded",
                stdout=json.dumps(statistics),
            )

        self.runner.run.side_effect = execute

        result = self.reader.analyze_service_logs("order-api")

        self.assertEqual(result["source_type"], "live_snapshot")
        self.assertEqual(result["total_lines"], 1)

        self.assertEqual(
            result["event_counts"],
            {"connection_pool_exhausted": 1},
        )

        path = self.runner.run.call_args.kwargs["input_path"]

        self.assertFalse(path.exists())

    def test_sandbox_failure(self):

        self.runner.run.return_value = SandboxResult(
            status="timeout"
        )

        with self.assertRaises(LogAnalysisError):
            self.reader.analyze_service_logs("order-api")

        path = self.runner.run.call_args.kwargs["input_path"]

        self.assertFalse(path.exists())

    def test_reject_inconsistent_snapshot_count(self):

        self.runner.run.return_value = SandboxResult(
            status="succeeded",
            stdout=json.dumps({
                "total_lines": 0,
                "level_counts": {},
                "event_counts": {},
            }),
        )

        with self.assertRaises(LogAnalysisError):
            self.reader.analyze_service_logs("order-api")

    def test_reject_unsupported_service(self):

        with self.assertRaises(ValueError):
            self.reader.analyze_service_logs("inventory-worker")

        self.runner.run.assert_not_called()