"""Recovery plans, state transitions, and audit events."""
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from uuid import UUID

from ..domain import RecoveryPlan, RecoveryPlanEvent
from ..domain.recovery import ORDER_POOL_RECOVERY_ACTION, ORDER_CONFIG_RECOVERY_ACTION
from .database import connect


# F04 恢复计划必须具有唯一且可信的调查来源。
_F04_CONFIRMED_SOURCE_SQL = """
(
    (
        EXISTS (
            SELECT 1
            FROM order_config_recovery_source AS s
            JOIN order_config_agent_run AS r
                ON r.agent_run_id = s.agent_run_id
            WHERE s.plan_id = recovery_plan.plan_id
              AND s.incident_id = recovery_plan.incident_id
              AND r.incident_id = recovery_plan.incident_id
              AND r.status = 'completed'
              AND r.verified_diagnosis_json IS NOT NULL
        )
        AND NOT EXISTS (
            SELECT 1
            FROM order_config_multi_agent_recovery_source
            WHERE plan_id = recovery_plan.plan_id
        )
    )
    OR
    (
        EXISTS (
            SELECT 1
            FROM order_config_multi_agent_recovery_source AS s
            JOIN order_config_multi_agent_run AS r
                ON r.coordinator_run_id = s.coordinator_run_id
            WHERE s.plan_id = recovery_plan.plan_id
              AND s.incident_id = recovery_plan.incident_id
              AND r.incident_id = recovery_plan.incident_id
              AND CASE
                  WHEN json_valid(r.trace_json) THEN (
                      json_extract(
                          r.trace_json, '$.status'
                      ) = 'completed'
                      AND json_type(
                          r.trace_json, '$.confirmed'
                      ) = 'true'
                      AND json_type(
                          r.trace_json, '$.verified_diagnosis'
                      ) = 'object'
                      AND json_type(
                          r.trace_json, '$.merge_issue'
                      ) = 'null'
                      AND json_type(
                          r.trace_json, '$.policy_report.reason'
                      ) = 'null'
                      AND json_extract(
                          r.trace_json, '$.merged_run.status'
                      ) = 'completed'
                  )
                  ELSE 0
              END
        )
        AND NOT EXISTS (
            SELECT 1
            FROM order_config_recovery_source
            WHERE plan_id = recovery_plan.plan_id
        )
    )
)
"""


def _insert_recovery_plan_event(
    conn: sqlite3.Connection,
    plan_id: UUID,
    event_type: str,
) -> None:
    conn.execute(
        """
        INSERT INTO recovery_plan_event (plan_id, event_type, occurred_at)
        VALUES (?, ?, ?)
        """,
        (str(plan_id), event_type, datetime.now(timezone.utc).isoformat()),
    )


def _row_to_recovery_plan(row: sqlite3.Row) -> RecoveryPlan:
    return RecoveryPlan(
        plan_id=UUID(row["plan_id"]),
        incident_id=UUID(row["incident_id"]),
        affected_service=row["affected_service"],
        action=row["action"],
        reason=row["reason"],
        status=row["status"],
    )


def _insert_recovery_plan(
    conn: sqlite3.Connection,
    plan: RecoveryPlan,
) -> None:
    conn.execute(
        """
        INSERT INTO recovery_plan (
            plan_id, incident_id, affected_service, action, reason, status
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            str(plan.plan_id),
            str(plan.incident_id),
            plan.affected_service,
            plan.action,
            plan.reason,
            plan.status,
        ),
    )
    _insert_recovery_plan_event(conn, plan.plan_id, "plan_created")


def save_recovery_plan(plan: RecoveryPlan) -> None:
    with closing(connect()) as conn, conn:
        _insert_recovery_plan(conn, plan)


def approve_pending_plan(
    plan_id: UUID,
) -> tuple[RecoveryPlan | None, bool]:

    with closing(connect()) as conn, conn:
        conn.row_factory = sqlite3.Row

        # F04 计划必须具有可信且唯一的调查来源。
        result = conn.execute(
            f"""
            UPDATE recovery_plan
            SET status = 'approved'
            WHERE plan_id = ?
              AND status = 'pending_approval'
              AND (
                  action != ?
                  OR (
                      affected_service = 'order-api'
                      AND {_F04_CONFIRMED_SOURCE_SQL}
                  )
              )
            """,
            (
                str(plan_id),
                ORDER_CONFIG_RECOVERY_ACTION,
            ),
        )

        updated = result.rowcount == 1

        # 仅在成功完成状态转换时记录审批事件。
        if updated:
            _insert_recovery_plan_event(
                conn,
                plan_id,
                "plan_approved",
            )

        row = conn.execute(
            """
            SELECT * FROM recovery_plan
            WHERE plan_id = ?
            """,
            (str(plan_id),),
        ).fetchone()

    if row is None:
        return None, False

    return _row_to_recovery_plan(row), updated


def claim_worker_resume(plan_id: UUID) -> tuple[RecoveryPlan | None, bool]:
    """为现有的 F01 执行入口取得恢复消费的执行权。"""
    return _claim_worker_action(plan_id, allow_processing_config=False)


def claim_worker_recovery(plan_id: UUID) -> tuple[RecoveryPlan | None, bool]:
    """为已审批的 F01 或 F03 计划取得一次执行权。"""
    return _claim_worker_action(plan_id, allow_processing_config=True)


def _claim_worker_action(
    plan_id: UUID, *, allow_processing_config: bool
) -> tuple[RecoveryPlan | None, bool]:
    with closing(connect()) as conn, conn:
        conn.row_factory = sqlite3.Row
        result = conn.execute(
            """
            UPDATE recovery_plan
            SET status = 'executing'
            WHERE plan_id = ?
              AND status = 'approved'
              AND action IN ('resume_worker', 'restore_worker_processing_config')
              AND (? OR action = 'resume_worker')
              AND affected_service = 'inventory-worker'
            """,
            (str(plan_id), allow_processing_config),
        )
        claimed = result.rowcount == 1
        if claimed:
            _insert_recovery_plan_event(conn, plan_id, "execution_started")
        
        row = conn.execute(
            "SELECT * FROM recovery_plan WHERE plan_id = ?",
            (str(plan_id),),
        ).fetchone()
        
        if row is None:
            return None, False
        
        return _row_to_recovery_plan(row), claimed


def finish_worker_recovery(plan_id: UUID, final_status: str) -> None:
    """把正在执行的计划更新为本次执行结果。"""
    with closing(connect()) as conn, conn:
        result = conn.execute(
            """
            UPDATE recovery_plan
            SET status = ?
            WHERE plan_id = ? AND status = 'executing'
            """,
            (final_status, str(plan_id)),
        )
        if result.rowcount != 1:
            raise RuntimeError("Recovery plan is no longer executing")
         # 只有计划状态成功更新后，才写入对应的结果事件。
        event_type = (
            "execution_succeeded"
            if final_status == "executed"
            else "execution_unknown"
        )
        _insert_recovery_plan_event(conn, plan_id, event_type)


finish_worker_resume = finish_worker_recovery


def find_recovery_plan(plan_id: UUID) -> RecoveryPlan | None:
    with closing(connect()) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM recovery_plan WHERE plan_id = ?",
            (str(plan_id),),
        ).fetchone()
        
    if row is None:
        return None
    return _row_to_recovery_plan(row)


def list_incident_recovery_plans(incident_id: UUID) -> list[RecoveryPlan]:
    """读取同一起事故下的所有恢复计划。"""
    with closing(connect()) as conn, conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT plan_id, incident_id, affected_service, action, reason, status
            FROM recovery_plan
            WHERE incident_id = ?
            ORDER BY rowid
            """,
            (str(incident_id),),
        ).fetchall()

    return [_row_to_recovery_plan(row) for row in rows]


def list_incident_plan_events(incident_id: UUID) -> list[RecoveryPlanEvent]:
    """通过事故编号查找各恢复计划的历史事件。"""
    with closing(connect()) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT event.plan_id, event.event_type, event.occurred_at
            FROM recovery_plan_event AS event
            JOIN recovery_plan AS plan ON plan.plan_id = event.plan_id
            WHERE plan.incident_id = ?
            ORDER BY event.occurred_at, event.event_id
            """,
            (str(incident_id),),
        ).fetchall()

    return [
        RecoveryPlanEvent(
            plan_id=UUID(row["plan_id"]),
            event_type=row["event_type"],
            occurred_at=datetime.fromisoformat(row["occurred_at"]),
        )
        for row in rows
    ]


def list_executing_recovery_plans() -> list[RecoveryPlan]:
    """列出已经领取执行权、尚未写入最终结果的恢复计划。"""
    with closing(connect()) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT plan_id, incident_id, affected_service, action, reason, status
            FROM recovery_plan
            WHERE status = 'executing'
            ORDER BY rowid
            """
        ).fetchall()

    return [_row_to_recovery_plan(row) for row in rows]


def save_order_recovery_plan(plan: RecoveryPlan, agent_run_id: UUID) -> RecoveryPlan:
    """Atomically bind a pending F02 plan to its confirmed source trace."""
    if (
        plan.affected_service != "order-api"
        or plan.action != ORDER_POOL_RECOVERY_ACTION
        or plan.status != "pending_approval"
    ):
        raise ValueError("Invalid F02 recovery plan")
    with closing(connect()) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            """
            SELECT p.*, s.agent_run_id AS source_run_id
            FROM order_recovery_source AS s
            JOIN recovery_plan AS p ON p.plan_id = s.plan_id
            WHERE s.incident_id = ?
            """, (str(plan.incident_id),),
        ).fetchone()
        if existing:
            if existing["source_run_id"] != str(agent_run_id):
                raise ValueError("This incident already has an F02 recovery plan")
            return _row_to_recovery_plan(existing)
        source = conn.execute(
            """
            SELECT r.agent_run_id FROM order_agent_run AS r
            JOIN incident AS i ON i.incident_id = r.incident_id
            WHERE r.agent_run_id = ? AND r.incident_id = ?
              AND i.affected_service = 'order-api'
              AND r.status = 'completed' AND r.verified_diagnosis_json IS NOT NULL
            """, (str(agent_run_id), str(plan.incident_id)),
        ).fetchone()
        if source is None:
            raise ValueError("F02 requires a confirmed trace for this incident")
        _insert_recovery_plan(conn, plan)
        conn.execute(
            "INSERT INTO order_recovery_source (plan_id, incident_id, agent_run_id) VALUES (?, ?, ?)",
            (str(plan.plan_id), str(plan.incident_id), str(agent_run_id)),
        )
        return plan


def find_order_recovery_source(plan_id: UUID) -> UUID | None:
    with closing(connect()) as conn:
        row = conn.execute(
            "SELECT agent_run_id FROM order_recovery_source WHERE plan_id = ?",
            (str(plan_id),),
        ).fetchone()
    return UUID(row[0]) if row else None


def save_order_config_recovery_plan(
    plan: RecoveryPlan,
    agent_run_id: UUID,
) -> RecoveryPlan:
    """Atomically persist a pending F04 plan and its confirmed trace."""
    if (
        plan.affected_service != "order-api"
        or plan.action != ORDER_CONFIG_RECOVERY_ACTION
        or plan.status != "pending_approval"
    ):
        raise ValueError("Invalid F04 recovery plan")

    with closing(connect()) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")

        source = conn.execute(
            """
            SELECT r.agent_run_id
            FROM order_config_agent_run AS r
            JOIN incident AS i ON i.incident_id = r.incident_id
            WHERE r.agent_run_id = ? AND r.incident_id = ?
              AND i.affected_service = 'order-api'
              AND r.status = 'completed'
              AND r.verified_diagnosis_json IS NOT NULL
            """,
            (str(agent_run_id), str(plan.incident_id)),
        ).fetchone()
        if source is None:
            raise ValueError("F04 requires a confirmed source trace")

        existing = conn.execute(
            """
            SELECT p.*
            FROM order_config_recovery_source AS s
            JOIN recovery_plan AS p ON p.plan_id = s.plan_id
            WHERE s.agent_run_id = ? AND s.incident_id = ?
            """,
            (str(agent_run_id), str(plan.incident_id)),
        ).fetchone()
        if existing is not None:
            return _row_to_recovery_plan(existing)

        _insert_recovery_plan(conn, plan)
        conn.execute(
            """
            INSERT INTO order_config_recovery_source (
                plan_id, incident_id, agent_run_id
            ) VALUES (?, ?, ?)
            """,
            (str(plan.plan_id), str(plan.incident_id), str(agent_run_id)),
        )
        return plan


def save_order_config_multi_agent_recovery_plan(
    plan: RecoveryPlan,
    coordinator_run_id: UUID,
) -> RecoveryPlan:
    """原子化保存 F04 Multi-Agent 恢复计划及调查来源。"""

    # 1. 校验恢复计划的服务、动作和初始状态。
    if (
        plan.affected_service != "order-api"
        or plan.action != ORDER_CONFIG_RECOVERY_ACTION
        or plan.status != "pending_approval"
    ):
        raise ValueError(
            "Invalid F04 Multi-Agent recovery plan"
        )

    # 2. 开启数据库事务。
    with closing(connect()) as conn, conn:
        conn.row_factory = sqlite3.Row

        # 在当前连接中启用外键约束。
        conn.execute("PRAGMA foreign_keys = ON")

        # 提前获取写锁，避免并发重复创建计划。
        conn.execute("BEGIN IMMEDIATE")

        # 3. 查询原始 Multi-Agent 调查记录。
        source = conn.execute(
            """
            SELECT r.trace_json
            FROM order_config_multi_agent_run AS r
            JOIN incident AS i
                ON i.incident_id = r.incident_id
            WHERE r.coordinator_run_id = ?
              AND r.incident_id = ?
              AND i.affected_service = 'order-api'
            """,
            (
                str(coordinator_run_id),
                str(plan.incident_id),
            ),
        ).fetchone()

        if source is None:
            raise ValueError(
                "F04 Multi-Agent source trace is missing"
            )

        # 4. 读取并校验持久化调查轨迹。
        try:
            trace = json.loads(source["trace_json"])

        except (TypeError, ValueError) as exc:
            raise ValueError(
                "Invalid Multi-Agent source trace"
            ) from exc

        if (
            not isinstance(trace, dict)
            or trace.get("incident_id")
            != str(plan.incident_id)
            or trace.get("coordinator_run_id")
            != str(coordinator_run_id)
            or trace.get("status") != "completed"
            or trace.get("confirmed") is not True
            or trace.get("validated_skill_ids") != ["f04"]
            or trace.get("merge_issue") is not None
        ):
            raise ValueError(
                "F04 requires a confirmed Multi-Agent trace"
            )

        evidence = trace.get("verified_diagnosis")
        report = trace.get("policy_report")
        merged_run = trace.get("merged_run")

        # 5. 确保调查具有一致的确定性验证报告。
        if (
            not isinstance(evidence, dict)
            or not isinstance(report, dict)
            or not isinstance(merged_run, dict)
            or merged_run.get("status") != "completed"
            or "reason" not in report
            or report["reason"] is not None
            or report.get("verified_diagnosis") != evidence
            or evidence.get("incident_id")
            != str(plan.incident_id)
            or evidence.get("affected_service") != "order-api"
        ):
            raise ValueError(
                "Invalid Multi-Agent verification report"
            )

        diagnosis = merged_run.get("diagnosis")
        evidence_ids = evidence.get("evidence_call_ids")

        if (
            not isinstance(diagnosis, dict)
            or diagnosis.get("suggested_action") is not None
            or not isinstance(evidence_ids, list)
            or not evidence_ids
            or any(
                not isinstance(call_id, str) or not call_id
                for call_id in evidence_ids
            )
            or len(set(evidence_ids)) != len(evidence_ids)
            or report.get("evidence_call_ids") != evidence_ids
            or diagnosis.get("evidence_call_ids")
            != evidence_ids
        ):
            raise ValueError(
                "Invalid Multi-Agent evidence references"
            )

        # 6. 查询是否已为本次调查创建恢复计划。
        existing = conn.execute(
            """
            SELECT p.*
            FROM order_config_multi_agent_recovery_source AS s
            JOIN recovery_plan AS p
                ON p.plan_id = s.plan_id
            WHERE s.coordinator_run_id = ?
              AND s.incident_id = ?
            """,
            (
                str(coordinator_run_id),
                str(plan.incident_id),
            ),
        ).fetchone()

        if existing is not None:
            existing_plan = _row_to_recovery_plan(existing)

            if (
                existing_plan.incident_id != plan.incident_id
                or existing_plan.affected_service
                != plan.affected_service
                or existing_plan.action != plan.action
            ):
                raise ValueError(
                    "Conflicting existing recovery plan"
                )

            return existing_plan

        # 7. 复用现有恢复计划及审计事件保存逻辑。
        _insert_recovery_plan(conn, plan)

        # 8. 保存恢复计划的 Multi-Agent 来源。
        conn.execute(
            """
            INSERT INTO order_config_multi_agent_recovery_source (
                plan_id,
                incident_id,
                coordinator_run_id
            ) VALUES (?, ?, ?)
            """,
            (
                str(plan.plan_id),
                str(plan.incident_id),
                str(coordinator_run_id),
            ),
        )

        return plan

def find_order_config_multi_agent_recovery_source(
    plan_id: UUID,
) -> UUID | None:
    """根据恢复计划 ID 查询对应的 Coordinator Run ID。"""

    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT s.coordinator_run_id
            FROM order_config_multi_agent_recovery_source AS s
            JOIN recovery_plan AS p
                ON p.plan_id = s.plan_id
            JOIN order_config_multi_agent_run AS r
                ON r.coordinator_run_id = s.coordinator_run_id
            WHERE s.plan_id = ?
              AND s.incident_id = p.incident_id
              AND s.incident_id = r.incident_id
              AND p.affected_service = 'order-api'
              AND p.action = ?
            """,
            (
                str(plan_id),
                ORDER_CONFIG_RECOVERY_ACTION,
            ),
        ).fetchone()

    if row is None:
        return None

    return UUID(row[0])

def claim_order_recovery(plan_id: UUID) -> tuple[RecoveryPlan | None, bool]:
    """Atomically claim an approved, source-bound simulated recovery action."""
    with closing(connect()) as conn, conn:
        conn.row_factory = sqlite3.Row
        result = conn.execute(
            """
            UPDATE recovery_plan SET status = 'executing'
            WHERE plan_id = ? AND status = 'approved'
              AND action = ? AND affected_service = 'order-api'
              AND EXISTS (
                  SELECT 1 FROM order_recovery_source AS s
                  JOIN order_agent_run AS r ON r.agent_run_id = s.agent_run_id
                  WHERE s.plan_id = recovery_plan.plan_id
                    AND s.incident_id = recovery_plan.incident_id
                    AND r.incident_id = recovery_plan.incident_id
                    AND r.status = 'completed'
                    AND r.verified_diagnosis_json IS NOT NULL
              )
            """, (str(plan_id), ORDER_POOL_RECOVERY_ACTION),
        )
        claimed = result.rowcount == 1
        if claimed:
            _insert_recovery_plan_event(conn, plan_id, "execution_started")
        row = conn.execute("SELECT * FROM recovery_plan WHERE plan_id = ?", (str(plan_id),)).fetchone()
        return (_row_to_recovery_plan(row) if row else None), claimed


def find_order_config_recovery_source(
    plan_id: UUID,
) -> UUID | None:
    """根据恢复计划 ID 查询对应的 F04 Agent Run。"""

    with closing(connect()) as conn, conn:
        row = conn.execute(
            """
            SELECT agent_run_id
            FROM order_config_recovery_source
            WHERE plan_id = ?
            """,
            (str(plan_id),),
        ).fetchone()

    return UUID(row[0]) if row else None

def claim_order_config_recovery(
    plan_id: UUID,
) -> tuple[RecoveryPlan | None, bool]:
    """原子领取已审批的 F04 恢复计划执行权。"""

    with closing(connect()) as conn, conn:
        conn.row_factory = sqlite3.Row

        # 只有已审批且来源可信的计划才能领取执行权。
        result = conn.execute(
            f"""
            UPDATE recovery_plan
            SET status = 'executing'
            WHERE plan_id = ?
              AND status = 'approved'
              AND action = ?
              AND affected_service = 'order-api'
              AND {_F04_CONFIRMED_SOURCE_SQL}
            """,
            (
                str(plan_id),
                ORDER_CONFIG_RECOVERY_ACTION,
            ),
        )

        claimed = result.rowcount == 1

        if claimed:
            _insert_recovery_plan_event(
                conn,
                plan_id,
                "execution_started",
            )

        row = conn.execute(
            """
            SELECT *
            FROM recovery_plan
            WHERE plan_id = ?
            """,
            (str(plan_id),),
        ).fetchone()

        return (
            _row_to_recovery_plan(row) if row else None,
            claimed,
        )