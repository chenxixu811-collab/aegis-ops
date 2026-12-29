"""统一事故调查结果领域模型。"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from .routing import IncidentRoute


InvestigationStatus = Literal[
    "in_progress",
    "manual_review",
    "completed",
    "budget_exhausted",
    "duplicate_call_id",
    "timed_out",
    "partial",
    "failed",
]

@dataclass(frozen=True)
class RoutedInvestigation:
    """记录自动路由及对应 Agent 调查结果。"""

    investigation_id: UUID

    route: IncidentRoute

    status: InvestigationStatus

    run_id: UUID | None = None

    confirmed: bool | None = None

    recovery_plan_id: UUID | None = None
    
    failure_type: str | None = None

    finished_at: datetime | None = None

    @property
    def incident_id(self) -> UUID:
        """返回当前调查所属的事故编号。"""

        return self.route.incident_id

    @property
    def dispatched(self) -> bool:
        """判断是否获得实际 Agent 运行编号。"""

        return self.run_id is not None