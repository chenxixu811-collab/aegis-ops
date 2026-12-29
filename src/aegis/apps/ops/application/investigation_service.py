"""带生命周期审计的统一事故调查服务。"""

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from uuid import UUID

from aegis.harness.model_client import ModelClient

from ..adapters.order_config import OrderConfigReader

from ..domain.investigation import RoutedInvestigation
from ..domain.routing import IncidentRoute

from ..log_analysis.recent_log_reader import (
    RecentLogReader,
)

from ..metrics import InvestigationMetricsReader

from ..repository import (
    begin_routed_investigation,
    finish_routed_investigation,
)

from .dispatcher_service import dispatch_incident


class RoutedInvestigationFailedError(Exception):
    """调查失败，但已保存调查失败记录。"""

    def __init__(
        self,
        investigation_id: UUID,
    ) -> None:
        self.investigation_id = investigation_id

        super().__init__(
            "Routed investigation failed"
        )


def investigate_incident(
    incident_id: UUID,
    metrics: InvestigationMetricsReader,
    *,
    backlog_model_factory: Callable[
        [], ModelClient
    ],
    order_model_factory: Callable[
        [], ModelClient
    ],
    f04_model_factory: Callable[
        [str], ModelClient
    ],
    config_reader_factory: Callable[
        [], OrderConfigReader
    ],
    log_reader_factory: Callable[
        [], RecentLogReader
    ],
) -> RoutedInvestigation:
    """自动调查事故，并保存完整生命周期。"""

    started: RoutedInvestigation | None = None

    def record_route(
        investigation_id: UUID,
        route: IncidentRoute,
    ) -> None:
        """Agent 启动前保存路由决策。"""

        nonlocal started

        begin_routed_investigation(
            investigation_id,
            route,
        )

        started = RoutedInvestigation(
            investigation_id=investigation_id,
            route=route,
            status="in_progress",
        )

    # 1. 执行统一调查。
    try:
        result = dispatch_incident(
            incident_id,
            metrics,
            backlog_model_factory=(
                backlog_model_factory
            ),
            order_model_factory=(
                order_model_factory
            ),
            f04_model_factory=(
                f04_model_factory
            ),
            config_reader_factory=(
                config_reader_factory
            ),
            log_reader_factory=(
                log_reader_factory
            ),
            on_route=record_route,
        )

    # 2. 调查异常时保留失败记录。
    except Exception as exc:

        # 事故不存在或路由记录尚未成功写入。
        if started is None:
            raise

        failed = replace(
            started,
            status="failed",
            failure_type=type(exc).__name__,
            finished_at=datetime.now(timezone.utc),
        )

        finish_routed_investigation(
            failed,
        )

        raise RoutedInvestigationFailedError(
            failed.investigation_id
        ) from exc

    # 3. 保存正常调查或人工调查的最终结果。
    finished = replace(
        result,
        finished_at=datetime.now(timezone.utc),
    )

    finish_routed_investigation(
        finished,
    )

    return finished