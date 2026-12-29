"""统一调查记录的持久化与查询。"""

from contextlib import closing
from uuid import UUID

from pydantic import TypeAdapter

from ..domain.investigation import (
    RoutedInvestigation,
)

from ..domain.routing import IncidentRoute

from .database import connect


_route_adapter = TypeAdapter(
    IncidentRoute
)

_investigation_adapter = TypeAdapter(
    RoutedInvestigation
)

def begin_routed_investigation(
    investigation_id: UUID,
    route: IncidentRoute,
) -> None:
    """在执行 Agent 前保存调查路由快照。"""

    route_json = (
        _route_adapter.dump_json(route)
        .decode("utf-8")
    )

    with closing(connect()) as conn, conn:

        result = conn.execute(
            """
            INSERT INTO routed_investigation (
                investigation_id,
                incident_id,
                route_json,
                status
            )
            SELECT ?, ?, ?, 'in_progress'
            WHERE EXISTS (
                SELECT 1
                FROM incident
                WHERE incident_id = ?
                  AND affected_service = ?
            )
            """,
            (
                str(investigation_id),
                str(route.incident_id),
                route_json,
                str(route.incident_id),
                route.affected_service,
            ),
        )

        if result.rowcount != 1:
            raise ValueError(
                "Investigation incident scope mismatch"
            )
            
def finish_routed_investigation(
    result: RoutedInvestigation,
) -> None:
    """将正在进行的调查更新为最终状态。"""

    if result.status == "in_progress":
        raise ValueError(
            "Investigation requires terminal status"
        )

    if (
        result.finished_at is None
        or result.finished_at.utcoffset() is None
    ):
        raise ValueError(
            "Investigation requires finished time"
        )

    # 人工调查不得携带 Agent 或恢复结果。
    if result.status == "manual_review":
        if (
            result.route.dispatchable
            or result.run_id is not None
            or result.confirmed is not None
            or result.recovery_plan_id is not None
            or result.failure_type is not None
        ):
            raise ValueError(
                "Invalid manual investigation result"
            )

    elif not result.route.dispatchable:
        raise ValueError(
            "Manual route cannot dispatch an agent"
        )

    # 不完整的调查不得被标记为已确认。
    if (
        result.confirmed is True
        and result.status != "completed"
    ):
        raise ValueError(
            "Incomplete investigation cannot be confirmed"
        )

    # 校验异常结束的调查。
    if result.failure_type is not None:
        if (
            result.status != "failed"
            or result.confirmed is not None
            or result.recovery_plan_id is not None
        ):
            raise ValueError(
                "Invalid failed investigation"
            )

    elif result.status != "manual_review":
        if (
            result.run_id is None
            or type(result.confirmed) is not bool
        ):
            raise ValueError(
                "Agent investigation result is missing"
            )

    # 只允许原有 Backlog Agent 返回恢复计划。
    if result.recovery_plan_id is not None:
        if (
            result.route.target != "backlog_agent"
            or result.confirmed is not True
        ):
            raise ValueError(
                "Invalid investigation recovery plan"
            )

    route_json = (
        _route_adapter.dump_json(result.route)
        .decode("utf-8")
    )

    with closing(connect()) as conn, conn:

        updated = conn.execute(
            """
            UPDATE routed_investigation
            SET status = ?,
                run_id = ?,
                confirmed = ?,
                recovery_plan_id = ?,
                failure_type = ?,
                finished_at = ?
            WHERE investigation_id = ?
              AND incident_id = ?
              AND status = 'in_progress'
              AND route_json = ?
            """,
            (
                result.status,
                (
                    str(result.run_id)
                    if result.run_id is not None
                    else None
                ),
                (
                    int(result.confirmed)
                    if result.confirmed is not None
                    else None
                ),
                (
                    str(result.recovery_plan_id)
                    if result.recovery_plan_id is not None
                    else None
                ),
                result.failure_type,
                result.finished_at.isoformat(),
                str(result.investigation_id),
                str(result.incident_id),
                route_json,
            ),
        )

        if updated.rowcount != 1:
            raise ValueError(
                "Investigation already finalized "
                "or route snapshot changed"
            )
            
def find_routed_investigation(
    incident_id: UUID,
    investigation_id: UUID,
) -> RoutedInvestigation | None:
    """根据事故与调查编号读取已保存记录。"""

    with closing(connect()) as conn:

        row = conn.execute(
            """
            SELECT
                investigation_id,
                route_json,
                status,
                run_id,
                confirmed,
                recovery_plan_id,
                failure_type,
                finished_at
            FROM routed_investigation
            WHERE incident_id = ?
              AND investigation_id = ?
            """,
            (
                str(incident_id),
                str(investigation_id),
            ),
        ).fetchone()

    if row is None:
        return None

    route = _route_adapter.validate_json(
        row[1]
    )

    if route.incident_id != incident_id:
        raise ValueError(
            "Stored investigation scope mismatch"
        )

    return _investigation_adapter.validate_python(
        {
            "investigation_id": row[0],
            "route": route,
            "status": row[2],
            "run_id": row[3],
            "confirmed": (
                bool(row[4])
                if row[4] is not None
                else None
            ),
            "recovery_plan_id": row[5],
            "failure_type": row[6],
            "finished_at": row[7],
        }
    )