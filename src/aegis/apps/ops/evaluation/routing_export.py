"""路由对照实验结果的文件导出与命令行入口。"""

import argparse
import csv
import json

from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from uuid import UUID

from .routing_artifacts import (
    RoutingExperimentArtifact,
    run_routing_experiment,
    build_routing_experiment_payload,
    routing_experiment_json_default,
)

DEFAULT_ROUTING_OUTPUT_DIR = Path(
    "artifacts/routing"
)

@dataclass(frozen=True)
class RoutingExportResult:
    """记录一次实验导出的文件位置。"""

    experiment_dir: Path
    json_path: Path
    csv_path: Path
    

ROUTING_CSV_FIELDS = (
    "strategy_id",
    "total_cases",
    "correct_targets",
    "routing_accuracy",
    "exact_match_accuracy",
    "automation_coverage",
    "dispatch_precision",
    "automation_recall",
    "manual_review_rate",
    "unsafe_dispatch_count",
    "unsafe_dispatch_rate",
    "false_abstention_count",
    "false_abstention_rate",
    "wrong_auto_route_count",
    "execution_error_count",
    "execution_error_rate",
    "mean_latency_ms",
    "p50_latency_ms",
    "p95_latency_ms",
    "max_latency_ms",
)

def build_routing_comparison_csv(
    artifact: RoutingExperimentArtifact,
) -> str:
    """将实验统计指标转换为 CSV 文本。"""

    buffer = StringIO(newline="")

    writer = csv.DictWriter(
        buffer,
        fieldnames=ROUTING_CSV_FIELDS,
    )

    writer.writeheader()

    for item in artifact.report.strategy_reports:
        row = {
            "strategy_id": item.strategy_id,
        }

        for field in ROUTING_CSV_FIELDS[1:]:
            row[field] = getattr(
                item.metrics,
                field,
            )

        writer.writerow(row)

    return buffer.getvalue()


def save_routing_experiment(
    artifact: RoutingExperimentArtifact,
    output_dir: str | Path = DEFAULT_ROUTING_OUTPUT_DIR,
) -> RoutingExportResult:
    """将实验结果保存至独立的文件目录。"""

    if not isinstance(artifact.experiment_id, UUID):
        raise TypeError(
            "Experiment ID must be UUID"
        )

    # 1. 在创建目录之前完成内容序列化。
    payload = build_routing_experiment_payload(
        artifact
    )

    json_content = json.dumps(
        payload,
        default=routing_experiment_json_default,
        ensure_ascii=False,
        indent=2,
        allow_nan=False,
    ) + "\n"

    csv_content = build_routing_comparison_csv(
        artifact
    )

    # 2. 创建独立实验目录，禁止覆盖。
    root = Path(output_dir)

    root.mkdir(
        parents=True,
        exist_ok=True,
    )

    experiment_dir = (
        root / str(artifact.experiment_id)
    )

    experiment_dir.mkdir(
        exist_ok=False
    )

    json_path = experiment_dir / "experiment.json"

    csv_path = experiment_dir / "comparison.csv"

    created_files: list[Path] = []

    # 3. 保存实验文件。
    try:
        for path, content in (
            (json_path, json_content),
            (csv_path, csv_content),
        ):
            with path.open(
                mode="x",
                encoding="utf-8",
                newline="",
            ) as stream:
                created_files.append(path)

                stream.write(content)

    # 4. 写入失败时清理本次生成的文件。
    except Exception as exc:
        for path in reversed(created_files):
            try:
                path.unlink(missing_ok=True)

            except OSError as cleanup_error:
                exc.add_note(
                    f"Failed to clean up {path}: "
                    f"{cleanup_error}"
                )

        try:
            experiment_dir.rmdir()

        except OSError as cleanup_error:
            exc.add_note(
                "Failed to remove experiment "
                f"directory: {cleanup_error}"
            )

        raise

    # 5. 返回成功导出的文件路径。
    return RoutingExportResult(
        experiment_dir=experiment_dir,
        json_path=json_path,
        csv_path=csv_path,
    )
    
    
def main(
    argv: list[str] | None = None,
) -> None:
    """执行路由实验并导出完整结果。"""

    parser = argparse.ArgumentParser(
        description=(
            "Run routing comparison and "
            "export experiment artifacts."
        )
    )

    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_ROUTING_OUTPUT_DIR,
        help="Directory for routing experiments",
    )

    args = parser.parse_args(argv)

    artifact = run_routing_experiment()

    exported = save_routing_experiment(
        artifact,
        output_dir=args.output_dir,
    )

    print(
        json.dumps(
            {
                "experiment_id": str(
                    artifact.experiment_id
                ),
                "total_cases": (
                    artifact.report.total_cases
                ),
                "total_strategies": (
                    artifact.report.total_strategies
                ),
                "total_evaluations": (
                    artifact.report.total_evaluations
                ),
                "experiment_dir": str(
                    exported.experiment_dir
                ),
                "json_path": str(
                    exported.json_path
                ),
                "csv_path": str(
                    exported.csv_path
                ),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
