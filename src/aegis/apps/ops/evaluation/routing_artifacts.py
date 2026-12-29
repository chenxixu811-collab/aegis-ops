"""路由对照实验记录模型与序列化。"""

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from uuid import UUID, uuid4

from .routing_cases import (
    RoutingBenchmarkCase,
    build_routing_benchmark_cases,
)

from .routing_strategies import RoutingStrategy

from .routing_comparison import (
    RoutingComparisonReport,
    run_routing_comparison,
    build_routing_comparison_summary,
)

ROUTING_EXPERIMENT_SCHEMA_VERSION = 1

@dataclass(frozen=True)
class RoutingExperimentArtifact:
    """保存一次完整的路由对照实验。"""

    experiment_id: UUID
    schema_version: int

    started_at: datetime
    finished_at: datetime

    cases: tuple[RoutingBenchmarkCase, ...]

    report: RoutingComparisonReport
    
def run_routing_experiment(
    strategies: tuple[RoutingStrategy, ...] | None = None,
    cases: tuple[RoutingBenchmarkCase, ...] | None = None,
) -> RoutingExperimentArtifact:
    """执行对照实验并记录完整实验上下文。"""

    experiment_id = uuid4()

    started_at = datetime.now(
        timezone.utc
    )

    # 构建并保留本次实验的完整数据集。
    if cases is None:
        cases = build_routing_benchmark_cases()

    # 运行已有对照实验执行器。
    report = run_routing_comparison(
        strategies=strategies,
        cases=cases,
    )

    finished_at = datetime.now(
        timezone.utc
    )

    return RoutingExperimentArtifact(
        experiment_id=experiment_id,
        schema_version=(
            ROUTING_EXPERIMENT_SCHEMA_VERSION
        ),
        started_at=started_at,
        finished_at=finished_at,
        cases=cases,
        report=report,
    )
    
def routing_experiment_json_default(
    value: object,
) -> str:
    """转换实验记录中的特殊数据类型。"""

    if isinstance(value, datetime):
        return value.isoformat()

    if isinstance(value, UUID):
        return str(value)

    raise TypeError(
        f"Unsupported experiment value: "
        f"{type(value).__name__}"
    )
    
def build_routing_experiment_payload(
    artifact: RoutingExperimentArtifact,
) -> dict[str, object]:
    """构建可用于 JSON 序列化的完整实验记录。"""

    return {
        "schema_version": artifact.schema_version,

        "experiment_id": str(
            artifact.experiment_id
        ),

        "started_at": (
            artifact.started_at.isoformat()
        ),

        "finished_at": (
            artifact.finished_at.isoformat()
        ),

        "dataset": [
            asdict(case)
            for case in artifact.cases
        ],

        "summary": (
            build_routing_comparison_summary(
                artifact.report
            )
        ),

        "strategy_results": [
            {
                "strategy_id": item.strategy_id,

                "results": [
                    {
                        **asdict(result),

                        "target_correct": (
                            result.target_correct
                        ),

                        "passed": result.passed,
                    }
                    for result in item.results
                ],
            }
            for item in artifact.report.strategy_reports
        ],
    }