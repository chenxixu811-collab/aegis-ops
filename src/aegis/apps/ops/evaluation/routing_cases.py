"""事故自动路由的标准评估场景。"""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from ..domain import (
    ConnectionPoolSnapshot,
    OrderConfigWindow,
)

from ..domain.routing import (
    FaultCandidate,
    RouteTarget,
    RouteReason,
)


@dataclass(frozen=True)
class RoutingBenchmarkCase:
    """一个具有独立预期结果的路由评估样本。"""

    case_id: str
    description: str

    affected_service: str
    evaluated_at: datetime

    pool: ConnectionPoolSnapshot | None
    config: OrderConfigWindow | None

    expected_target: RouteTarget
    expected_reason: RouteReason
    expected_candidates: tuple[FaultCandidate, ...]
    
    
def build_routing_benchmark_cases() -> tuple[
    RoutingBenchmarkCase, ...
]:
    """构建可重复执行的路由评估数据集。"""

    now = datetime(
        2026, 12, 29, 12, 0,
        tzinfo=timezone.utc,
    )

    healthy_pool = ConnectionPoolSnapshot(
        sampled_at=now - timedelta(seconds=2),
        capacity=4,
        active=0,
        reserved=0,
        available=4,
    )

    exhausted_pool = replace(
        healthy_pool,
        reserved=4,
        available=0,
    )

    healthy_config = OrderConfigWindow(
        started_at=now - timedelta(seconds=55),
        ended_at=now,
        version=2,
        dispatch_config_valid=True,
        config_error_count=0,
        current_version_error_count=0,
        current_version_first_sample_at=(
            now - timedelta(seconds=35)
        ),
    )

    faulty_config = replace(
        healthy_config,
        dispatch_config_valid=False,
        config_error_count=8,
        current_version_error_count=7,
    )

    def case(
        case_id: str,
        description: str,
        target: RouteTarget,
        reason: RouteReason,
        candidates: tuple[FaultCandidate, ...] = (),
        *,
        service: str = "order-api",
        pool: ConnectionPoolSnapshot | None = healthy_pool,
        config: OrderConfigWindow | None = healthy_config,
    ) -> RoutingBenchmarkCase:
        return RoutingBenchmarkCase(
            case_id=case_id,
            description=description,
            affected_service=service,
            evaluated_at=now,
            pool=pool,
            config=config,
            expected_target=target,
            expected_reason=reason,
            expected_candidates=candidates,
        )

    return (
        case(
            "R001", "Worker incident",
            "backlog_agent", "inventory_service",
            ("f01", "f03"),
            service="inventory-worker",
            pool=None, config=None,
        ),
        case(
            "R002", "Connection pool exhausted",
            "order_pool_agent", "pool_exhaustion_signal",
            ("f02",),
            pool=exhausted_pool,
        ),
        case(
            "R003", "Current configuration invalid",
            "order_config_multi_agent",
            "configuration_error_signal",
            ("f04",),
            config=faulty_config,
        ),
        case(
            "R004", "Healthy order service",
            "manual_review", "no_matching_signal",
        ),
        case(
            "R005", "Conflicting fault signals",
            "manual_review", "multiple_fault_signals",
            ("f02", "f04"),
            pool=exhausted_pool,
            config=faulty_config,
        ),
        case(
            "R006", "Unsupported service",
            "manual_review", "unsupported_service",
            service="unknown-service",
        ),
        case(
            "R007", "Missing pool observation",
            "manual_review", "missing_observations",
            pool=None,
        ),
        case(
            "R008", "Missing configuration observation",
            "manual_review", "missing_observations",
            config=None,
        ),
        case(
            "R009", "Stale pool observation",
            "manual_review", "stale_observations",
            pool=replace(
                exhausted_pool,
                sampled_at=now - timedelta(seconds=31),
            ),
        ),
        case(
            "R010", "Inconsistent metric timestamps",
            "manual_review", "inconsistent_observations",
            pool=replace(
                exhausted_pool,
                sampled_at=now - timedelta(seconds=18),
            ),
        ),
        case(
            "R011", "Invalid pool capacity",
            "manual_review", "invalid_observations",
            pool=replace(
                healthy_pool,
                capacity=0,
            ),
        ),
        case(
            "R012", "Invalid config without current errors",
            "manual_review", "no_matching_signal",
            config=replace(
                healthy_config,
                dispatch_config_valid=False,
            ),
        ),
        case(
            "R013", "Historical config errors only",
            "order_pool_agent",
            "pool_exhaustion_signal",
            ("f02",),
            pool=exhausted_pool,
            config=replace(
                healthy_config,
                config_error_count=5,
            ),
        ),
        case(
            "R014", "Pool busy without reserved slots",
            "manual_review", "no_matching_signal",
            pool=replace(
                healthy_pool,
                active=4,
                available=0,
            ),
        ),
    )