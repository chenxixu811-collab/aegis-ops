"""路由评估策略定义与统一评估入口。"""

from dataclasses import dataclass

from ..agent.router import select_incident_route

from .routing_cases import RoutingBenchmarkCase

from .routing_runner import (
    RoutingSelector,
    RoutingCaseResult,
    run_routing_benchmark,
)

from .routing_metrics import (
    RoutingBenchmarkMetrics,
    calculate_routing_metrics,
)

@dataclass(frozen=True)
class RoutingStrategy:
    """封装一个可参与路由评估的策略。"""

    strategy_id: str
    description: str
    selector: RoutingSelector

    def __post_init__(self) -> None:
        """校验策略定义的合法性。"""

        if not self.strategy_id.strip():
            raise ValueError(
                "Strategy ID must not be empty"
            )

        if not self.description.strip():
            raise ValueError(
                "Strategy description must not be empty"
            )

        if not callable(self.selector):
            raise TypeError(
                "Strategy selector must be callable"
            )
            
@dataclass(frozen=True)
class RoutingStrategyReport:
    """保存单个策略的完整评估结果。"""

    strategy_id: str
    description: str

    results: tuple[RoutingCaseResult, ...]

    metrics: RoutingBenchmarkMetrics
    
AEGIS_ROUTING_STRATEGY = RoutingStrategy(
    strategy_id="aegis_router",
    description=(
        "Evidence-aware incident routing with "
        "observation validation, freshness checks, "
        "and conservative dispatch."
    ),
    selector=select_incident_route,
)

def evaluate_routing_strategy(
    strategy: RoutingStrategy,
    cases: tuple[RoutingBenchmarkCase, ...] | None = None,
) -> RoutingStrategyReport:
    """使用统一评估流程评估指定路由策略。"""

    results = run_routing_benchmark(
        cases=cases,
        selector=strategy.selector,
    )

    metrics = calculate_routing_metrics(
        results
    )

    return RoutingStrategyReport(
        strategy_id=strategy.strategy_id,
        description=strategy.description,
        results=results,
        metrics=metrics,
    )