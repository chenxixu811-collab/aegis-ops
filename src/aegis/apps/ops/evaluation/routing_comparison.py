"""多种路由策略的统一对照实验执行器。"""
import json

from dataclasses import asdict, dataclass

from .routing_cases import (
    RoutingBenchmarkCase,
    build_routing_benchmark_cases,
)

from .routing_strategies import (
    RoutingStrategy,
    RoutingStrategyReport,
    AEGIS_ROUTING_STRATEGY,
    evaluate_routing_strategy,
)

from .routing_baselines import (
    ALWAYS_MANUAL_STRATEGY,
    SERVICE_ONLY_STRATEGY,
    SIGNAL_ONLY_STRATEGY,
)

DEFAULT_ROUTING_STRATEGIES = (
    ALWAYS_MANUAL_STRATEGY,
    SERVICE_ONLY_STRATEGY,
    SIGNAL_ONLY_STRATEGY,
    AEGIS_ROUTING_STRATEGY,
)

@dataclass(frozen=True)
class RoutingComparisonReport:
    """保存完整的多策略对照实验结果。"""

    case_ids: tuple[str, ...]

    strategy_reports: tuple[
        RoutingStrategyReport, ...
    ]

    @property
    def total_cases(self) -> int:
        """参与实验的样本数量。"""

        return len(self.case_ids)

    @property
    def total_strategies(self) -> int:
        """参与实验的策略数量。"""

        return len(self.strategy_reports)

    @property
    def total_evaluations(self) -> int:
        """本轮实验实际记录的路由评估数量。"""

        return sum(
            len(report.results)
            for report in self.strategy_reports
        )
        
        
def _validate_comparison_inputs(
    strategies: tuple[RoutingStrategy, ...],
    cases: tuple[RoutingBenchmarkCase, ...],
) -> None:
    """在执行实验之前检查策略和数据集。"""

    if not strategies:
        raise ValueError(
            "Comparison strategies must not be empty"
        )

    if not cases:
        raise ValueError(
            "Comparison cases must not be empty"
        )

    strategy_ids = tuple(
        strategy.strategy_id
        for strategy in strategies
    )

    if len(set(strategy_ids)) != len(strategy_ids):
        raise ValueError(
            "Duplicate comparison strategy IDs"
        )

    case_ids = tuple(
        case.case_id
        for case in cases
    )

    if len(set(case_ids)) != len(case_ids):
        raise ValueError(
            "Duplicate comparison case IDs"
        )
        
        
def run_routing_comparison(
    strategies: tuple[RoutingStrategy, ...] | None = None,
    cases: tuple[RoutingBenchmarkCase, ...] | None = None,
) -> RoutingComparisonReport:
    """在同一个数据集上评估多个路由策略。"""

    # 1. 加载默认实验策略。
    if strategies is None:
        strategies = DEFAULT_ROUTING_STRATEGIES

    # 2. 仅构建一次评估数据集。
    if cases is None:
        cases = build_routing_benchmark_cases()

    # 3. 在执行前统一校验实验配置。
    _validate_comparison_inputs(
        strategies,
        cases,
    )

    # 4. 使用同一份数据集依次评估各策略。
    reports = tuple(
        evaluate_routing_strategy(
            strategy,
            cases,
        )
        for strategy in strategies
    )

    # 5. 构造完整对照实验报告。
    return RoutingComparisonReport(
        case_ids=tuple(
            case.case_id
            for case in cases
        ),
        strategy_reports=reports,
    )
    
def build_routing_comparison_summary(
    report: RoutingComparisonReport,
) -> dict[str, object]:
    """将对照实验结果转换为可序列化的统计报告。"""

    return {
        "total_cases": report.total_cases,
        "total_strategies": report.total_strategies,
        "total_evaluations": report.total_evaluations,

        "case_ids": list(report.case_ids),

        "strategies": [
            {
                "strategy_id": item.strategy_id,
                "description": item.description,
                **asdict(item.metrics),
            }
            for item in report.strategy_reports
        ],
    }
    
def main() -> None:
    """执行完整路由对照实验并输出 JSON 报告。"""

    report = run_routing_comparison()

    summary = build_routing_comparison_summary(
        report
    )

    print(
        json.dumps(
            summary,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )
    )


if __name__ == "__main__":
    main()