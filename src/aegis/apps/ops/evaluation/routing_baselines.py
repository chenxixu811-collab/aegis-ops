"""用于离线对照实验的基准路由策略。"""

from datetime import datetime

from ..domain import (
    Incident,
    ConnectionPoolSnapshot,
    OrderConfigWindow,
)

from ..domain.routing import (
    FaultCandidate,
    RouteReason,
    RouteTarget,
)

from .routing_runner import (
    BaselineRoute,
    BaselineRouteReason,
)

from .routing_strategies import RoutingStrategy

def _decision(
    incident: Incident,
    target: RouteTarget,
    candidates: tuple[FaultCandidate, ...],
    reason: RouteReason | BaselineRouteReason,
) -> BaselineRoute:
    """构造离线实验路由结果。"""

    return BaselineRoute(
        incident_id=incident.incident_id,
        affected_service=incident.affected_service,
        target=target,
        candidates=candidates,
        reason=reason,
    )
    
def select_always_manual_route(
    incident: Incident,
    *,
    now: datetime,
    pool: ConnectionPoolSnapshot | None = None,
    config: OrderConfigWindow | None = None,
) -> BaselineRoute:
    """始终拒绝自动路由。"""

    return _decision(
        incident,
        "manual_review",
        (),
        "baseline_always_manual",
    )
    
def select_service_only_route(
    incident: Incident,
    *,
    now: datetime,
    pool: ConnectionPoolSnapshot | None = None,
    config: OrderConfigWindow | None = None,
) -> BaselineRoute:
    """仅根据服务名称进行固定路由。"""

    if incident.affected_service == "inventory-worker":
        return _decision(
            incident,
            "backlog_agent",
            ("f01", "f03"),
            "inventory_service",
        )

    if incident.affected_service == "order-api":
        return _decision(
            incident,
            "order_pool_agent",
            ("f02",),
            "baseline_service_default",
        )

    return _decision(
        incident,
        "manual_review",
        (),
        "unsupported_service",
    )
    
def select_signal_only_route(
    incident: Incident,
    *,
    now: datetime,
    pool: ConnectionPoolSnapshot | None = None,
    config: OrderConfigWindow | None = None,
) -> BaselineRoute:
    """依据原始故障信号进行路由，不校验证据质量。"""

    # 1. Inventory 服务路由。
    if incident.affected_service == "inventory-worker":
        return _decision(
            incident,
            "backlog_agent",
            ("f01", "f03"),
            "inventory_service",
        )

    # 2. 不支持的服务转人工审核。
    if incident.affected_service != "order-api":
        return _decision(
            incident,
            "manual_review",
            (),
            "unsupported_service",
        )

    # 3. 判断连接池耗尽信号。
    pool_signal = (
        pool is not None
        and pool.available == 0
        and pool.reserved > 0
    )

    # 4. 判断配置错误信号。
    config_signal = (
        config is not None
        and config.dispatch_config_valid is False
        and config.current_version_error_count > 0
    )

    # 5. 多种故障信号同时出现。
    if pool_signal and config_signal:
        return _decision(
            incident,
            "manual_review",
            ("f02", "f04"),
            "multiple_fault_signals",
        )

    # 6. 单独出现连接池耗尽信号。
    if pool_signal:
        return _decision(
            incident,
            "order_pool_agent",
            ("f02",),
            "pool_exhaustion_signal",
        )

    # 7. 单独出现配置错误信号。
    if config_signal:
        return _decision(
            incident,
            "order_config_multi_agent",
            ("f04",),
            "configuration_error_signal",
        )

    # 8. 未发现匹配的故障信号。
    return _decision(
        incident,
        "manual_review",
        (),
        "no_matching_signal",
    )
    
ALWAYS_MANUAL_STRATEGY = RoutingStrategy(
    strategy_id="always_manual",
    description=(
        "Always delegates incidents to manual review."
    ),
    selector=select_always_manual_route,
)


SERVICE_ONLY_STRATEGY = RoutingStrategy(
    strategy_id="service_only",
    description=(
        "Routes incidents using only the "
        "affected service."
    ),
    selector=select_service_only_route,
)


SIGNAL_ONLY_STRATEGY = RoutingStrategy(
    strategy_id="signal_only",
    description=(
        "Routes incidents using raw fault signals "
        "without evidence quality validation."
    ),
    selector=select_signal_only_route,
)