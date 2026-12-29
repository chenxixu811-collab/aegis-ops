"""自动事故路由的评估指标计算。"""

from dataclasses import asdict, dataclass
from math import ceil, isfinite
from statistics import mean, median

from .routing_runner import (
    RoutingCaseResult,
    run_routing_benchmark,
)


ROUTE_TARGETS = (
    "backlog_agent",
    "order_pool_agent",
    "order_config_multi_agent",
    "manual_review",
)

@dataclass(frozen=True)
class RoutingBenchmarkMetrics:
    """自动路由综合评估报告。"""

    total_cases: int

    correct_targets: int
    exact_matches: int

    routing_accuracy: float
    exact_match_accuracy: float

    manual_review_cases: int
    automatic_route_cases: int
    
    # 实际路由行为统计。
    actual_auto_dispatch_count: int
    correct_auto_dispatch_count: int
    actual_manual_review_count: int

    # 自动化评估指标。
    automation_coverage: float
    dispatch_precision: float | None
    automation_recall: float | None
    manual_review_rate: float

    unsafe_dispatch_count: int
    false_abstention_count: int
    wrong_auto_route_count: int

    unsafe_dispatch_rate: float | None
    false_abstention_rate: float | None

    execution_error_count: int
    execution_error_rate: float

    mean_latency_ms: float
    p50_latency_ms: float
    p95_latency_ms: float
    max_latency_ms: float

    confusion_matrix: dict[str, dict[str, int]]
    
def _safe_rate(
    numerator: int,
    denominator: int,
) -> float | None:
    """计算比例，避免分母为零。"""

    if denominator == 0:
        return None

    return numerator / denominator


def _percentile_nearest_rank(
    values: list[float],
    percentile: float,
) -> float:
    """使用 Nearest Rank 方法计算百分位数。"""

    if not values:
        raise ValueError(
            "Percentile requires at least one value"
        )

    if not 0 < percentile <= 100:
        raise ValueError(
            "Invalid percentile"
        )

    ordered = sorted(values)

    rank = ceil(
        percentile / 100 * len(ordered)
    )

    return ordered[rank - 1]

def calculate_routing_metrics(
    results: tuple[RoutingCaseResult, ...],
) -> RoutingBenchmarkMetrics:
    """根据原始评估结果计算综合指标。"""

    if not results:
        raise ValueError(
            "Evaluation results must not be empty"
        )

    total = len(results)

    case_ids = {
        result.case_id
        for result in results
    }

    if len(case_ids) != total:
        raise ValueError(
            "Duplicate evaluation result IDs"
        )

    correct_targets = 0
    exact_matches = 0

    manual_review_cases = 0
    automatic_route_cases = 0

    unsafe_dispatch_count = 0
    false_abstention_count = 0
    wrong_auto_route_count = 0

    execution_error_count = 0

    latencies: list[float] = []

    # 行表示预期路径，列表示实际路径。
    confusion_matrix = {
        expected: {
            actual: 0
            for actual in (
                *ROUTE_TARGETS,
                "execution_error",
            )
        }
        for expected in ROUTE_TARGETS
    }

    for result in results:

        # 1. 校验评估数据是否合法。
        expected = result.expected_target
        actual = result.actual_target

        if expected not in ROUTE_TARGETS:
            raise ValueError(
                "Invalid expected routing target"
            )

        if (
            not isfinite(result.elapsed_ms)
            or result.elapsed_ms < 0
        ):
            raise ValueError(
                "Invalid evaluation latency"
            )

        latencies.append(result.elapsed_ms)

        # 2. 统计不同预期路径的样本数量。
        if expected == "manual_review":
            manual_review_cases += 1
        else:
            automatic_route_cases += 1

        # 3. 统计执行失败。
        if result.error_type is not None:
            execution_error_count += 1

            confusion_matrix[expected][
                "execution_error"
            ] += 1

            continue

        if actual not in ROUTE_TARGETS:
            raise ValueError(
                "Invalid actual routing target"
            )

        # 4. 统计准确率。
        correct_targets += int(
            result.target_correct
        )

        exact_matches += int(
            result.passed
        )

        # 5. 更新混淆矩阵。
        confusion_matrix[expected][actual] += 1

        # 6. 统计不安全的自动调度。
        if (
            expected == "manual_review"
            and actual != "manual_review"
        ):
            unsafe_dispatch_count += 1

        # 7. 统计错误拒绝自动调度。
        elif (
            expected != "manual_review"
            and actual == "manual_review"
        ):
            false_abstention_count += 1

        # 8. 统计选错 Agent 的情况。
        elif (
            expected != "manual_review"
            and actual != "manual_review"
            and expected != actual
        ):
            wrong_auto_route_count += 1
            
    # 根据混淆矩阵提取自动路由目标。
    auto_targets = tuple(
        target
        for target in ROUTE_TARGETS
        if target != "manual_review"
    )

    # 统计实际自动分发的全部样本。
    actual_auto_dispatch_count = sum(
        confusion_matrix[expected][actual]
        for expected in ROUTE_TARGETS
        for actual in auto_targets
    )

    # 统计正确分发至对应 Agent 的样本。
    correct_auto_dispatch_count = sum(
        confusion_matrix[target][target]
        for target in auto_targets
    )

    # 统计实际转入人工审核的样本。
    actual_manual_review_count = sum(
        confusion_matrix[expected]["manual_review"]
        for expected in ROUTE_TARGETS
    )        

    return RoutingBenchmarkMetrics(
        total_cases=total,

        correct_targets=correct_targets,
        exact_matches=exact_matches,

        routing_accuracy=correct_targets / total,
        exact_match_accuracy=exact_matches / total,

        manual_review_cases=manual_review_cases,
        automatic_route_cases=automatic_route_cases,
        
        actual_auto_dispatch_count=(
            actual_auto_dispatch_count
        ),

        correct_auto_dispatch_count=(
            correct_auto_dispatch_count
        ),

        actual_manual_review_count=(
            actual_manual_review_count
        ),

        automation_coverage=(
            actual_auto_dispatch_count / total
        ),

        dispatch_precision=_safe_rate(
            correct_auto_dispatch_count,
            actual_auto_dispatch_count,
        ),

        automation_recall=_safe_rate(
            correct_auto_dispatch_count,
            automatic_route_cases,
        ),

        manual_review_rate=(
            actual_manual_review_count / total
        ),

        unsafe_dispatch_count=unsafe_dispatch_count,
        false_abstention_count=false_abstention_count,
        wrong_auto_route_count=wrong_auto_route_count,

        unsafe_dispatch_rate=_safe_rate(
            unsafe_dispatch_count,
            manual_review_cases,
        ),

        false_abstention_rate=_safe_rate(
            false_abstention_count,
            automatic_route_cases,
        ),

        execution_error_count=execution_error_count,
        execution_error_rate=(
            execution_error_count / total
        ),

        mean_latency_ms=mean(latencies),
        p50_latency_ms=median(latencies),

        p95_latency_ms=_percentile_nearest_rank(
            latencies,
            95,
        ),

        max_latency_ms=max(latencies),

        confusion_matrix=confusion_matrix,
    )
    
def evaluate_routing_benchmark() -> RoutingBenchmarkMetrics:
    """运行完整路由评估并生成统计报告。"""

    results = run_routing_benchmark()

    return calculate_routing_metrics(results)


if __name__ == "__main__":
    import json

    report = evaluate_routing_benchmark()

    print(
        json.dumps(
            asdict(report),
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )
    )