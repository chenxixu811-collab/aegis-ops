"""根据当前服务指标选择事故调查 Agent。"""

from datetime import datetime

from ..domain import (
    Incident,
    ConnectionPoolSnapshot,
    OrderConfigWindow,
)

from ..domain.routing import (
    FaultCandidate,
    IncidentRoute,
    RouteReason,
    RouteTarget,
)


# 预检指标的最大采样年龄。
MAX_ROUTE_OBSERVATION_AGE_SECONDS = 30

# 两种指标之间允许的最大采样时间差。
MAX_ROUTE_OBSERVATION_SKEW_SECONDS = 15

def _has_timezone(value: object) -> bool:
    """判断时间戳是否包含有效时区。"""

    return (
        isinstance(value, datetime)
        and value.utcoffset() is not None
    )
    
def _valid_pool_snapshot(
    pool: ConnectionPoolSnapshot,
) -> bool:
    """校验连接池指标的结构及数量一致性。"""

    if not isinstance(
        pool,
        ConnectionPoolSnapshot,
    ):
        return False

    values = (
        pool.capacity,
        pool.active,
        pool.reserved,
        pool.available,
    )

    if any(
        type(value) is not int
        or value < 0
        for value in values
    ):
        return False

    return (
        pool.capacity > 0
        and (
            pool.active
            + pool.reserved
            + pool.available
            == pool.capacity
        )
        and _has_timezone(pool.sampled_at)
    )
    
def _valid_config_window(
    config: OrderConfigWindow,
) -> bool:
    """校验配置指标及其观察窗口。"""

    if not isinstance(
        config,
        OrderConfigWindow,
    ):
        return False

    if (
        type(config.version) is not int
        or config.version < 1
        or type(config.dispatch_config_valid)
        is not bool
        or type(config.config_error_count) is not int
        or type(config.current_version_error_count)
        is not int
    ):
        return False

    if not (
        0
        <= config.current_version_error_count
        <= config.config_error_count
    ):
        return False

    timestamps = (
        config.started_at,
        config.ended_at,
        config.current_version_first_sample_at,
    )

    if not all(
        _has_timezone(value)
        for value in timestamps
    ):
        return False

    return (
        config.started_at < config.ended_at
        and config.started_at
        <= config.current_version_first_sample_at
        <= config.ended_at
    )
    
def select_incident_route(
    incident: Incident,
    *,
    now: datetime,
    pool: ConnectionPoolSnapshot | None = None,
    config: OrderConfigWindow | None = None,
) -> IncidentRoute:
    """根据当前可用证据选择事故调查工作流。"""

    if not _has_timezone(now):
        raise ValueError(
            "Routing time requires timezone"
        )

    def decision(
        target: RouteTarget,
        candidates: tuple[FaultCandidate, ...],
        reason: RouteReason,
        *,
        include_observations: bool = False,
    ) -> IncidentRoute:
        """构造统一的路由结果。"""

        return IncidentRoute(
            incident_id=incident.incident_id,
            affected_service=incident.affected_service,
            target=target,
            candidates=candidates,
            reason=reason,
            evaluated_at=now,
            pool_snapshot=(
                pool if include_observations else None
            ),
            config_window=(
                config if include_observations else None
            ),
        )

    # 1. Inventory 服务由统一 Worker Agent 调查。
    if incident.affected_service == "inventory-worker":
        return decision(
            "backlog_agent",
            ("f01", "f03"),
            "inventory_service",
        )

    # 2. 未支持的服务进入人工调查。
    if incident.affected_service != "order-api":
        return decision(
            "manual_review",
            (),
            "unsupported_service",
        )

    # 3. Order 服务必须具有两类预检指标。
    if pool is None or config is None:
        return decision(
            "manual_review",
            (),
            "missing_observations",
        )

    # 4. 校验指标结构。
    if (
        not _valid_pool_snapshot(pool)
        or not _valid_config_window(config)
    ):
        return decision(
            "manual_review",
            (),
            "invalid_observations",
        )

    # 5. 校验指标新鲜度。
    ages = (
        (now - pool.sampled_at).total_seconds(),
        (now - config.ended_at).total_seconds(),
    )

    if any(
        not 0
        <= age
        <= MAX_ROUTE_OBSERVATION_AGE_SECONDS
        for age in ages
    ):
        return decision(
            "manual_review",
            (),
            "stale_observations",
            include_observations=True,
        )

    # 6. 校验不同指标的时间一致性。
    skew = abs(
        (
            pool.sampled_at
            - config.ended_at
        ).total_seconds()
    )

    if skew > MAX_ROUTE_OBSERVATION_SKEW_SECONDS:
        return decision(
            "manual_review",
            (),
            "inconsistent_observations",
            include_observations=True,
        )

    # 7. 判断 F02 的候选故障迹象。
    pool_signal = (
        pool.available == 0
        and pool.reserved > 0
    )

    # 8. 判断 F04 的候选故障迹象。
    config_signal = (
        config.dispatch_config_valid is False
        and config.current_version_error_count > 0
    )

    # 9. 多故障冲突时不自动选择单一调查路径。
    if pool_signal and config_signal:
        return decision(
            "manual_review",
            ("f02", "f04"),
            "multiple_fault_signals",
            include_observations=True,
        )

    # 10. 配置正常时，将连接池耗尽交给 F02。
    if (
        pool_signal
        and config.dispatch_config_valid
        and config.current_version_error_count == 0
    ):
        return decision(
            "order_pool_agent",
            ("f02",),
            "pool_exhaustion_signal",
            include_observations=True,
        )

    # 11. 排除连接池并发故障后，将配置错误交给 F04。
    if (
        config_signal
        and pool.reserved == 0
        and pool.available > 0
    ):
        return decision(
            "order_config_multi_agent",
            ("f04",),
            "configuration_error_signal",
            include_observations=True,
        )

    # 12. 其他状态暂不进行自动路由。
    return decision(
        "manual_review",
        (),
        "no_matching_signal",
        include_observations=True,
    )