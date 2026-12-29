"""Acceptance tests for routing experiment file export and failure cleanup."""

from contextlib import contextmanager, redirect_stdout
from dataclasses import FrozenInstanceError, replace
import csv
import json
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from aegis.apps.ops.evaluation import routing_export
from aegis.apps.ops.evaluation.routing_artifacts import (
    build_routing_experiment_payload,
    routing_experiment_json_default,
    run_routing_experiment,
)
from aegis.apps.ops.evaluation.routing_export import (
    DEFAULT_ROUTING_OUTPUT_DIR,
    ROUTING_CSV_FIELDS,
    RoutingExportResult,
    build_routing_comparison_csv,
    save_routing_experiment,
)


class RoutingExportTest(TestCase):
    def setUp(self):
        self.artifact = run_routing_experiment()
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "routing"

    def test_csv_has_expected_columns_and_all_four_strategy_rows(self):
        reader = csv.DictReader(StringIO(build_routing_comparison_csv(self.artifact)))
        rows = list(reader)
        self.assertEqual(tuple(reader.fieldnames), ROUTING_CSV_FIELDS)
        self.assertEqual(
            [row["strategy_id"] for row in rows],
            ["always_manual", "service_only", "signal_only", "aegis_router"],
        )
        for row, item in zip(rows, self.artifact.report.strategy_reports, strict=True):
            for field in ROUTING_CSV_FIELDS[1:]:
                expected = getattr(item.metrics, field)
                self.assertEqual(row[field], "" if expected is None else str(expected))

    def test_csv_encodes_undefined_precision_as_empty_not_zero(self):
        rows = list(csv.DictReader(StringIO(build_routing_comparison_csv(self.artifact))))
        self.assertEqual(rows[0]["dispatch_precision"], "")
        self.assertEqual(float(rows[0]["automation_recall"]), 0.0)
        self.assertEqual(float(rows[3]["dispatch_precision"]), 1.0)

    def test_save_creates_expected_paths_and_immutable_result(self):
        exported = save_routing_experiment(self.artifact, self.root)
        directory = self.root / str(self.artifact.experiment_id)
        self.assertIsInstance(exported, RoutingExportResult)
        self.assertEqual(exported.experiment_dir, directory)
        self.assertEqual(exported.json_path, directory / "experiment.json")
        self.assertEqual(exported.csv_path, directory / "comparison.csv")
        self.assertEqual({p.name for p in directory.iterdir()}, {"experiment.json", "comparison.csv"})
        with self.assertRaises(FrozenInstanceError):
            exported.json_path = directory / "changed.json"

    def test_json_contains_complete_serializable_experiment(self):
        exported = save_routing_experiment(self.artifact, self.root)
        actual = json.loads(exported.json_path.read_text(encoding="utf-8"))
        expected = json.loads(json.dumps(
            build_routing_experiment_payload(self.artifact),
            default=routing_experiment_json_default, allow_nan=False,
        ))
        self.assertEqual(actual, expected)
        self.assertEqual(len(actual["dataset"]), 14)
        self.assertEqual(sum(len(s["results"]) for s in actual["strategy_results"]), 56)

    def test_exported_csv_matches_generated_report(self):
        exported = save_routing_experiment(self.artifact, str(self.root))
        with exported.csv_path.open(encoding="utf-8", newline="") as stream:
            persisted = list(csv.DictReader(stream))
        expected = list(csv.DictReader(StringIO(build_routing_comparison_csv(self.artifact))))
        self.assertEqual(persisted, expected)

    def test_duplicate_export_does_not_overwrite_existing_files(self):
        exported = save_routing_experiment(self.artifact, self.root)
        json_before = exported.json_path.read_bytes()
        csv_before = exported.csv_path.read_bytes()
        with self.assertRaises(FileExistsError):
            save_routing_experiment(self.artifact, self.root)
        self.assertEqual(exported.json_path.read_bytes(), json_before)
        self.assertEqual(exported.csv_path.read_bytes(), csv_before)
        self.assertEqual(list(self.root.iterdir()), [exported.experiment_dir])

    def test_distinct_experiments_have_independent_directories(self):
        first = save_routing_experiment(self.artifact, self.root)
        second_artifact = run_routing_experiment()
        second = save_routing_experiment(second_artifact, self.root)
        self.assertNotEqual(first.experiment_dir, second.experiment_dir)
        self.assertTrue(first.json_path.is_file())
        self.assertTrue(second.json_path.is_file())
        self.assertEqual(set(self.root.iterdir()), {first.experiment_dir, second.experiment_dir})

    def test_invalid_experiment_id_rejected_before_creating_root(self):
        invalid = replace(self.artifact, experiment_id="../invalid")
        with self.assertRaisesRegex(TypeError, "Experiment ID must be UUID"):
            save_routing_experiment(invalid, self.root)
        self.assertFalse(self.root.exists())

    def test_serialization_failure_creates_no_output_directory(self):
        with patch.object(routing_export, "build_routing_experiment_payload",
                          return_value={"invalid": object()}):
            with self.assertRaisesRegex(TypeError, "Unsupported experiment value"):
                save_routing_experiment(self.artifact, self.root)
        self.assertFalse(self.root.exists())

    def test_csv_open_failure_cleans_only_current_experiment(self):
        history = save_routing_experiment(run_routing_experiment(), self.root)
        history_json = history.json_path.read_bytes()
        original_open = Path.open

        def fail_csv(path, *args, **kwargs):
            if path.name == "comparison.csv":
                raise OSError("simulated CSV open failure")
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", new=fail_csv):
            with self.assertRaisesRegex(OSError, "simulated CSV open failure"):
                save_routing_experiment(self.artifact, self.root)
        self.assertFalse((self.root / str(self.artifact.experiment_id)).exists())
        self.assertEqual(history.json_path.read_bytes(), history_json)
        self.assertTrue(history.csv_path.is_file())
        self.assertEqual(list(self.root.iterdir()), [history.experiment_dir])

    def test_partial_csv_write_failure_cleans_both_files(self):
        original_open = Path.open

        class FailingWriter:
            def __init__(self, stream):
                self.stream = stream

            def write(self, content):
                self.stream.write(content[:10])
                raise OSError("simulated partial write")

        @contextmanager
        def fail_during_write(path, *args, **kwargs):
            with original_open(path, *args, **kwargs) as stream:
                if path.name == "comparison.csv":
                    yield FailingWriter(stream)
                else:
                    yield stream

        with patch.object(Path, "open", new=fail_during_write):
            with self.assertRaisesRegex(OSError, "simulated partial write"):
                save_routing_experiment(self.artifact, self.root)
        self.assertTrue(self.root.is_dir())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_cli_accepts_custom_output_path_and_runs_experiment_once(self):
        stdout = StringIO()
        with patch.object(routing_export, "run_routing_experiment",
                          return_value=self.artifact) as runner:
            with redirect_stdout(stdout):
                routing_export.main(["--output-dir", str(self.root)])
        runner.assert_called_once_with()
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["experiment_id"], str(self.artifact.experiment_id))
        self.assertEqual(result["total_cases"], 14)
        self.assertEqual(result["total_strategies"], 4)
        self.assertEqual(result["total_evaluations"], 56)
        self.assertEqual(Path(result["experiment_dir"]), self.root / str(self.artifact.experiment_id))
        self.assertTrue(Path(result["json_path"]).is_file())
        self.assertTrue(Path(result["csv_path"]).is_file())
        self.assertEqual(DEFAULT_ROUTING_OUTPUT_DIR, Path("artifacts/routing"))
