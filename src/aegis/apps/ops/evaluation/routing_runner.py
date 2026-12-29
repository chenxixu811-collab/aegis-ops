"""确定性事故路由评估运行器。"""

from dataclasses import asdict, dataclass
from time import perf_counter_ns
from typing import Literal, Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

from ..agent.router import select_incident_route

from ..domain import (
    ConnectionPoolSnapshot,
    Incident,
    OrderConfigWindow,
)

from ..domain.routing import (
    FaultCandidate,
    IncidentRoute,
    RouteReason,
    RouteTarget,
)

from .routing_cases import (
    RoutingBenchmarkCase,
    build_routing_benchmark_cases,
)

from datetime import datetime

BaselineRouteReason = Literal[
    "baseline_always_manual",
    "baseline_service_default",
]


@dataclass(frozen=True)
class BaselineRoute:
    """仅用于离线评估的路由决策结果。"""

    incident_id: UUID
    affected_service: str

    target: RouteTarget
    candidates: tuple[FaultCandidate, ...]

    reason: RouteReason | BaselineRouteReason

@dataclass(frozen=True)
class RoutingCaseResult:
    """记录单个 Benchmark Case 的评估结果。"""

    case_id: str
    description: str

    expected_target: RouteTarget
    actual_target: RouteTarget | None

    expected_reason: RouteReason
    actual_reason: RouteReason | BaselineRouteReason | None
    
    expected_candidates: tuple[FaultCandidate, ...]
    actual_candidates: tuple[FaultCandidate, ...] | None

    elapsed_ms: float

    error_type: str | None = None

    @property
    def target_correct(self) -> bool:
        """是否正确选择了调查路径。"""

        return (
            self.error_type is None
            and self.expected_target == self.actual_target
        )

    @property
    def passed(self) -> bool:
        """路由目标、原因和候选故障是否完全匹配。"""

        return (
            self.target_correct
            and self.expected_reason == self.actual_reason
            and self.expected_candidates
            == self.actual_candidates
        )
        
class RoutingSelector(Protocol):
    """定义可接入评估运行器的路由器接口。"""

    def __call__(
        self,
        incident: Incident,
        *,
        now: datetime,
        pool: ConnectionPoolSnapshot | None = None,
        config: OrderConfigWindow | None = None,
    ) -> IncidentRoute | BaselineRoute:
        ...
        
def evaluate_routing_case(
    case: RoutingBenchmarkCase,
    *,
    selector: RoutingSelector = select_incident_route,
) -> RoutingCaseResult:
    """执行一个路由评估样本。"""

    # 使用固定规则生成可重复的事故编号。
    incident = Incident(
        incident_id=uuid5(
            NAMESPACE_URL,
            f"aegis:routing:v1:{case.case_id}",
        ),
        affected_service=case.affected_service,
        summary="Investigate service incident",
    )

    route = None
    error_type = None

    # 开始记录路由器运行耗时。
    started_ns = perf_counter_ns()

    try:
        route = selector(
            incident,
            now=case.evaluated_at,
            pool=case.pool,
            config=case.config,
        )

        # 校验结果属于本次评估的事故。
        if (
            route.incident_id != incident.incident_id
            or route.affected_service
            != incident.affected_service
        ):
            raise ValueError(
                "Evaluation route scope mismatch"
            )

    except Exception as exc:
        route = None
        error_type = type(exc).__name__

    elapsed_ms = (
        perf_counter_ns() - started_ns
    ) / 1_000_000

    return RoutingCaseResult(
        case_id=case.case_id,
        description=case.description,

        expected_target=case.expected_target,
        actual_target=(
            route.target if route is not None else None
        ),

        expected_reason=case.expected_reason,
        actual_reason=(
            route.reason if route is not None else None
        ),

        expected_candidates=case.expected_candidates,
        actual_candidates=(
            route.candidates
            if route is not None
            else None
        ),

        elapsed_ms=elapsed_ms,
        error_type=error_type,
    )
    
def run_routing_benchmark(
    cases: tuple[RoutingBenchmarkCase, ...] | None = None,
    *,
    selector: RoutingSelector = select_incident_route,
) -> tuple[RoutingCaseResult, ...]:
    """批量执行标准路由评估场景。"""

    if cases is None:
        cases = build_routing_benchmark_cases()

    if not cases:
        raise ValueError(
            "Benchmark dataset must not be empty"
        )

    case_ids = tuple(
        case.case_id for case in cases
    )

    if len(set(case_ids)) != len(case_ids):
        raise ValueError(
            "Duplicate benchmark case IDs"
        )

    return tuple(
        evaluate_routing_case(
            case,
            selector=selector,
        )
        for case in cases
    )
    
if __name__ == "__main__":
    import json

    results = run_routing_benchmark()

    output = [
        {
            **asdict(result),
            "target_correct": result.target_correct,
            "passed": result.passed,
        }
        for result in results
    ]

    print(
        json.dumps(
            output,
            ensure_ascii=False,
            indent=2,
        )
    )