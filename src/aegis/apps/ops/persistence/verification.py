"""Recovery verification results and processing baselines."""

import sqlite3
from contextlib import closing
from datetime import datetime
from uuid import UUID

from pydantic import TypeAdapter

from ..domain import (
    RecoveryVerification, 
    WorkerProcessingSnapshot, 
    OrderRecoveryVerification,
    OrderConfigRecoveryVerification
    )
from ..domain.recovery import ORDER_CONFIG_RECOVERY_ACTION
from .database import connect
from .recovery_cases import (
    _remember_recovery_case,
    _remember_order_config_recovery_case,
)
from .recovery_plans import _F04_CONFIRMED_SOURCE_SQL


def save_recovery_verification(result: RecoveryVerification) -> None:
    """保存恢复验证结果，并自动记录符合条件的历史案例。"""

    with closing(connect()) as conn, conn:
        cursor = conn.execute(
            """
            INSERT INTO recovery_verification (
                plan_id, affected_service, pending_tasks,
                consumption_paused, outcome, checked_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                str(result.plan_id),
                result.affected_service,
                result.pending_tasks,
                int(result.consumption_paused),
                result.outcome,
                result.checked_at.isoformat(),
            ),
        )

        if result.outcome == "recovered":
            verification_id = cursor.lastrowid

            if verification_id is None:
                raise RuntimeError("Verification ID is unavailable")

            _remember_recovery_case(conn, verification_id)


def save_processing_verification_baseline(
    plan_id: UUID,
    snapshot: WorkerProcessingSnapshot,
) -> bool:
    with closing(connect()) as conn, conn:
        cursor = conn.execute(
            """
            INSERT INTO recovery_processing_baseline (
                plan_id, sampled_at, completed_tasks, total_processing_seconds,
                histogram_created_at
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(plan_id) DO NOTHING
            """,
            (
                str(plan_id),
                snapshot.sampled_at.isoformat(),
                snapshot.completed_tasks,
                snapshot.total_processing_seconds,
                snapshot.histogram_created_at,
            ),
        )
        return cursor.rowcount == 1


def find_processing_verification_baseline(
    plan_id: UUID,
) -> WorkerProcessingSnapshot | None:
    with closing(connect()) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT sampled_at, completed_tasks, total_processing_seconds,
                   histogram_created_at
            FROM recovery_processing_baseline
            WHERE plan_id = ?
            """,
            (str(plan_id),),
        ).fetchone()

    if row is None:
        return None

    return WorkerProcessingSnapshot(
        sampled_at=datetime.fromisoformat(row["sampled_at"]),
        completed_tasks=row["completed_tasks"],
        total_processing_seconds=row["total_processing_seconds"],
        histogram_created_at=row["histogram_created_at"],
    )


def list_recovery_verifications(plan_id: UUID) -> list[RecoveryVerification]:
    """按检查时间读取同一张计划的所有验证记录。"""
    with closing(connect()) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT plan_id, affected_service, pending_tasks,
                   consumption_paused, outcome, checked_at
            FROM recovery_verification
            WHERE plan_id = ?
            ORDER BY checked_at, verification_id
            """,
            (str(plan_id),),
        ).fetchall()

    return [
        RecoveryVerification(
            plan_id=UUID(row["plan_id"]),
            affected_service=row["affected_service"],
            pending_tasks=row["pending_tasks"],
            consumption_paused=bool(row["consumption_paused"]),
            outcome=row["outcome"],
            checked_at=datetime.fromisoformat(row["checked_at"]),
        )
        for row in rows
    ]


_order_verification_adapter = TypeAdapter(OrderRecoveryVerification)


def save_order_recovery_verification(result: OrderRecoveryVerification) -> None:
    """Store F02-specific evidence without mixing it into Worker metrics or memory."""
    payload = _order_verification_adapter.dump_json(result).decode("utf-8")
    with closing(connect()) as conn, conn:
        conn.execute(
            "INSERT INTO order_recovery_verification (plan_id, result_json) VALUES (?, ?)",
            (str(result.plan_id), payload),
        )


def list_order_recovery_verifications(plan_id: UUID) -> list[OrderRecoveryVerification]:
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT result_json FROM order_recovery_verification WHERE plan_id = ? ORDER BY verification_id",
            (str(plan_id),),
        ).fetchall()
    return [_order_verification_adapter.validate_json(row[0]) for row in rows]


_order_config_verification_adapter = TypeAdapter(
    OrderConfigRecoveryVerification
)


def save_order_config_recovery_verification(
    result: OrderConfigRecoveryVerification,
) -> None:
    """保存 F04 恢复验证结果，并校验关联执行记录。"""

    # 1. 序列化验证结果。
    payload = _order_config_verification_adapter.dump_json(
        result
    ).decode("utf-8")

    # 2. 开启数据库事务。
    with closing(connect()) as conn, conn:

        # 确保验证结果关联真实且成功的 F04 执行。
        source = conn.execute(
            f"""
            SELECT recovery_plan.plan_id
            FROM recovery_plan
            JOIN harness_run AS h
                ON h.plan_id = recovery_plan.plan_id
            WHERE recovery_plan.plan_id = ?
              AND recovery_plan.affected_service = 'order-api'
              AND recovery_plan.action = ?
              AND recovery_plan.status = 'executed'
              AND h.run_id = ?
              AND h.operation = recovery_plan.action
              AND h.status = 'succeeded'
              AND {_F04_CONFIRMED_SOURCE_SQL}
            """,
            (
                str(result.plan_id),
                ORDER_CONFIG_RECOVERY_ACTION,
                str(result.execution_run_id),
            ),
        ).fetchone()

        if (
            source is None
            or result.affected_service != "order-api"
        ):
            raise ValueError(
                "Invalid F04 verification source"
            )

        # 保存独立恢复验证结果。
        cursor = conn.execute(
            """
            INSERT INTO order_config_recovery_verification (
                plan_id,
                result_json
            )
            VALUES (?, ?)
            """,
            (
                str(result.plan_id),
                payload,
            ),
        )

        # 只有独立验证成功的恢复记录才能进入 Memory。
        if result.outcome == "recovered":
            verification_id = cursor.lastrowid

            if verification_id is None:
                raise RuntimeError(
                    "Missing F04 verification ID"
                )

            _remember_order_config_recovery_case(
                conn,
                verification_id,
            )


def list_order_config_recovery_verifications(
    plan_id: UUID,
) -> list[OrderConfigRecoveryVerification]:
    """查询指定 F04 恢复计划的全部验证记录。"""

    with closing(connect()) as conn, conn:
        rows = conn.execute(
            """
            SELECT result_json
            FROM order_config_recovery_verification
            WHERE plan_id = ?
            ORDER BY verification_id
            """,
            (str(plan_id),),
        ).fetchall()

    return [
        _order_config_verification_adapter.validate_json(row[0])
        for row in rows
    ]