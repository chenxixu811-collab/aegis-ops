"""读取事故及当前业务指标，生成自动路由决策。"""

from datetime import datetime, timezone
from uuid import UUID

from ..agent.router import select_incident_route

from ..domain import Incident

from ..domain.routing import (
    IncidentRoute,
    RouteObservation,
)

from ..metrics import OrderConfigMetricsReader

from .errors import IncidentNotFoundError
from .incident_service import get_incident


# 当前 Prometheus Reader 可能产生的查询及解析错误。
_OBSERVATION_ERRORS = (
    OSError,
    LookupError,
    ValueError,
    TypeError,
    ArithmeticError,
    RuntimeError,
)


def _unavailable_route(
    incident: Incident,
    failed_observation: RouteObservation,
) -> IncidentRoute:
    """指标预检失败时返回人工调查决策。"""

    return IncidentRoute(
        incident_id=incident.incident_id,
        affected_service=incident.affected_service,
        target="manual_review",
        candidates=(),
        reason="observations_unavailable",
        evaluated_at=datetime.now(timezone.utc),
        failed_observation=failed_observation,
    )


def route_incident(
    incident_id: UUID,
    metrics: OrderConfigMetricsReader,
) -> IncidentRoute:
    """根据真实业务指标确定事故调查路径。"""

    # 1. 读取数据库中的事故记录。
    incident = get_incident(incident_id)

    if incident is None:
        raise IncidentNotFoundError(
            str(incident_id)
        )

    # 2. Inventory 与未知服务不需要读取订单指标。
    if incident.affected_service != "order-api":
        return select_incident_route(
            incident,
            now=datetime.now(timezone.utc),
        )

    # 3. 读取当前连接池状态。
    try:
        pool = metrics.get_connection_pool_snapshot(
            incident.affected_service,
        )

    except _OBSERVATION_ERRORS:
        return _unavailable_route(
            incident,
            "pool_snapshot",
        )

    # 4. 读取当前配置指标窗口。
    try:
        config = metrics.get_order_config_window(
            incident.affected_service,
        )

    except _OBSERVATION_ERRORS:
        return _unavailable_route(
            incident,
            "config_window",
        )

    # 5. 指标采集完成后记录路由判断时间。
    evaluated_at = datetime.now(timezone.utc)

    # 6. 调用确定性 Router。
    return select_incident_route(
        incident,
        now=evaluated_at,
        pool=pool,
        config=config,
    )