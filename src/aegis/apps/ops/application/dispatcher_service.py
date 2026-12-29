"""根据事故路由结果启动对应 Agent 调查。"""

from collections.abc import Callable
from uuid import UUID, uuid4

from aegis.harness.model_client import ModelClient

from ..adapters.order_config import OrderConfigReader

from ..domain.investigation import (
    RoutedInvestigation,
)
from ..domain.routing import IncidentRoute


from ..log_analysis.recent_log_reader import (
    RecentLogReader,
)

from ..metrics import InvestigationMetricsReader

from .diagnosis_service import (
    run_backlog_agent,
    investigate_order_incident,
)

from .multi_agent_service import (
    investigate_f04_multi_agent,
)

from .routing_service import route_incident


def dispatch_incident(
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
    on_route: Callable[
        [UUID, IncidentRoute], None
    ] | None = None,
) -> RoutedInvestigation:
    """自动选择并运行对应的事故调查工作流。"""

    # 1. 为本次统一调查生成独立编号。
    investigation_id = uuid4()

    # 2. 获取当前指标并生成路由决策。
    route = route_incident(
        incident_id,
        metrics,
    )
    
    # 将已确定的路由交给外部生命周期处理器。
    if on_route is not None:
        on_route(
            investigation_id,
            route,
        )

    # 3. 无法自动路由时，不启动任何 Agent。
    if route.target == "manual_review":
        return RoutedInvestigation(
            investigation_id=investigation_id,
            route=route,
            status="manual_review",
        )

    # 4. 调度 F01 / F03 Worker Agent。
    if route.target == "backlog_agent":

        agent_run_id = uuid4()

        run, plan = run_backlog_agent(
            incident_id,
            backlog_model_factory(),
            metrics,
            agent_run_id=agent_run_id,
        )

        return RoutedInvestigation(
            investigation_id=investigation_id,
            route=route,
            status=run.status,
            run_id=agent_run_id,
            confirmed=plan is not None,
            recovery_plan_id=(
                plan.plan_id
                if plan is not None
                else None
            ),
        )

    # 5. 调度 F02 Order Pool Agent。
    if route.target == "order_pool_agent":

        result = investigate_order_incident(
            incident_id,
            order_model_factory(),
            metrics,
            log_reader_factory(),
        )

        if result.incident_id != incident_id:
            raise RuntimeError(
                "Order investigation incident mismatch"
            )

        return RoutedInvestigation(
            investigation_id=investigation_id,
            route=route,
            status=result.run.status,
            run_id=result.agent_run_id,
            confirmed=result.confirmed,
        )

    # 6. 调度 F04 Multi-Agent。
    if route.target == "order_config_multi_agent":

        trace = investigate_f04_multi_agent(
            incident_id,
            metrics,
            config_reader_factory(),
            log_reader_factory(),
            model_factory=f04_model_factory,
        )

        # 校验调查结果所属的事故。
        if trace.get("incident_id") != str(incident_id):
            raise RuntimeError(
                "Multi-agent investigation incident mismatch"
            )

        status = trace.get("status")
        confirmed = trace.get("confirmed")

        # 校验 Multi-Agent 返回状态。
        if status not in (
            "completed",
            "partial",
            "failed",
        ):
            raise RuntimeError(
                "Invalid multi-agent investigation status"
            )

        if type(confirmed) is not bool:
            raise RuntimeError(
                "Invalid multi-agent confirmation result"
            )

        return RoutedInvestigation(
            investigation_id=investigation_id,
            route=route,
            status=status,
            run_id=UUID(
                str(trace["coordinator_run_id"])
            ),
            confirmed=confirmed,
        )

    # 7. 不接受未定义的调查路径。
    raise ValueError(
        f"Unsupported route target: {route.target}"
    )