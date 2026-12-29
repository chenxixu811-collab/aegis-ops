"""事故路由领域模型。"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from .metrics import (
    ConnectionPoolSnapshot,
    OrderConfigWindow,
)


# 路由可以选择的现有工作流。
RouteTarget = Literal[
    "backlog_agent",
    "order_pool_agent",
    "order_config_multi_agent",
    "manual_review",
]


# 当前版本支持的候选故障类型。
FaultCandidate = Literal[
    "f01",
    "f02",
    "f03",
    "f04",
]


# 路由决策的确定性原因。
RouteReason = Literal[
    "inventory_service",
    "pool_exhaustion_signal",
    "configuration_error_signal",
    "multiple_fault_signals",
    "missing_observations",
    "invalid_observations",
    "stale_observations",
    "inconsistent_observations",
    "observations_unavailable",
    "no_matching_signal",
    "unsupported_service",
]

# 路由预检所依赖的指标来源。
RouteObservation = Literal[
    "pool_snapshot",
    "config_window",
]

@dataclass(frozen=True)
class IncidentRoute:
    """记录一次事故路由决策，而非最终故障诊断。"""

    incident_id: UUID
    affected_service: str

    target: RouteTarget
    candidates: tuple[FaultCandidate, ...]
    reason: RouteReason

    evaluated_at: datetime

    pool_snapshot: ConnectionPoolSnapshot | None = None
    config_window: OrderConfigWindow | None = None
    failed_observation: RouteObservation | None = None

    @property
    def dispatchable(self) -> bool:
        """判断是否可以自动委派调查任务。"""

        return self.target != "manual_review"