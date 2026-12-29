"""Harness operation runs and workflow progress."""

import sqlite3
from contextlib import closing
from datetime import datetime
from uuid import UUID

from aegis.harness.state import Run, RunStatus

from .database import connect


def save_run(run: Run, *, plan_id: UUID | None = None) -> None:
    """保存运行记录，并在有工单时记录其编号。"""
    with closing(connect()) as conn, conn:
        conn.execute(
            """
            INSERT INTO harness_run (
                run_id, operation, status, started_at, finished_at, error, plan_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(run.run_id),
                run.operation,
                run.status.value,
                run.started_at.isoformat(),
                run.finished_at.isoformat() if run.finished_at else None,
                run.error,
                str(plan_id) if plan_id is not None else None,
            ),
        )


def find_backlog_workflow_progress(
    workflow_run_id: UUID,
) -> tuple[RunStatus, UUID | None, str | None] | None:
    """读取流程执行结果和关联计划的当前状态。"""
    with closing(connect()) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT run.status AS run_status, run.plan_id,
                   plan.status AS plan_status
            FROM harness_run AS run
            LEFT JOIN recovery_plan AS plan ON plan.plan_id = run.plan_id
            WHERE run.run_id = ?
              AND run.operation = 'prepare_backlog_recovery'
            """,
            (str(workflow_run_id),),
        ).fetchone()

    if row is None:
        return None

    plan_id = row["plan_id"]
    return (
        RunStatus(row["run_status"]),
        UUID(plan_id) if plan_id is not None else None,
        row["plan_status"],
    )


def find_run(run_id: UUID) -> Run | None:
    """按运行编号读取记录，并还原成 Run 对象。"""
    with closing(connect()) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM harness_run WHERE run_id = ?",
            (str(run_id),),
        ).fetchone()

    if row is None:
        return None

    finished_at = row["finished_at"]
    return Run(
        run_id=UUID(row["run_id"]),
        operation=row["operation"],
        status=RunStatus(row["status"]),
        started_at=datetime.fromisoformat(row["started_at"]),
        finished_at=datetime.fromisoformat(finished_at) if finished_at else None,
        error=row["error"],
    )


def find_recovery_run(plan_id: UUID) -> Run | None:
    """查询这张工单最近一次已记录的恢复执行。"""
    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT h.run_id
            FROM harness_run AS h
            JOIN recovery_plan AS p ON p.plan_id = h.plan_id
            WHERE h.plan_id = ? AND h.operation = p.action
            ORDER BY h.started_at DESC, h.rowid DESC
            LIMIT 1
            """,
            (str(plan_id),),
        ).fetchone()

    if row is None:
        return None

    return find_run(UUID(row[0]))
