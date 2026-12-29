"""Historical recovery cases and related-case retrieval."""

import sqlite3
from contextlib import closing
from datetime import datetime
from uuid import UUID
from pydantic import TypeAdapter

from ..domain import (
    RecoveryCase,
    OrderConfigDiagnosis,
    OrderConfigRecoveryCase,
    OrderConfigRecoveryVerification,
)
from ..domain.recovery import ORDER_CONFIG_RECOVERY_ACTION
from .recovery_plans import _F04_CONFIRMED_SOURCE_SQL
from .database import connect

# 将数据库中的 JSON 数据转换回 Python 领域模型。
_config_case_diagnosis_adapter = TypeAdapter(
    OrderConfigDiagnosis
)

_config_case_verification_adapter = TypeAdapter(
    OrderConfigRecoveryVerification
)

def remember_recovery_case(verification_id: int) -> bool:
    """独立开启事务，将符合条件的恢复验证保存为历史案例。"""

    with closing(connect()) as conn, conn:
        return _remember_recovery_case(conn, verification_id)


def _remember_recovery_case(
    conn: sqlite3.Connection,
    verification_id: int,
) -> bool:
    """在调用方提供的数据库事务中保存历史案例。"""

    cursor = conn.execute(
        """
        INSERT INTO recovery_case (
            verification_id, agent_run_id, execution_run_id
        )
        SELECT v.verification_id, a.agent_run_id, h.run_id
        FROM recovery_verification AS v
        JOIN recovery_plan AS p
          ON p.plan_id = v.plan_id
        JOIN backlog_agent_run AS a
          ON a.plan_id = p.plan_id
          AND a.incident_id = p.incident_id
        JOIN harness_run AS h
          ON h.plan_id = p.plan_id
          AND h.operation = p.action
        WHERE v.verification_id = ?
          AND v.outcome = 'recovered'
          AND v.consumption_paused = 0
          AND v.affected_service = p.affected_service
          AND p.status = 'executed'
          AND a.status = 'completed'
          AND json_extract(a.diagnosis_json,
              '$.suggested_action') = p.action
          AND h.status = 'succeeded'
          AND h.finished_at <= v.checked_at
        ORDER BY h.finished_at DESC, h.rowid DESC,
                 a.recorded_at DESC
        LIMIT 1
        ON CONFLICT(verification_id) DO NOTHING
        """,
        (verification_id,),
    )
    return cursor.rowcount == 1


_RECOVERY_CASE_SELECT = """
    SELECT c.verification_id, i.incident_id, c.agent_run_id,
           p.plan_id, c.execution_run_id, p.affected_service,
           i.summary AS incident_summary,
           json_extract(a.diagnosis_json, '$.summary')
               AS diagnosis_summary,
           p.action, p.reason AS plan_reason,
           v.pending_tasks AS pending_tasks_after,
           v.checked_at AS verified_at
    FROM recovery_case AS c
    JOIN recovery_verification AS v
      ON v.verification_id = c.verification_id
    JOIN recovery_plan AS p
      ON p.plan_id = v.plan_id
    JOIN incident AS i
      ON i.incident_id = p.incident_id
    JOIN backlog_agent_run AS a
      ON a.agent_run_id = c.agent_run_id
"""


def _row_to_recovery_case(row: sqlite3.Row) -> RecoveryCase:
    """将数据库查询结果转换为历史案例对象。"""

    return RecoveryCase(
        verification_id=row["verification_id"],
        incident_id=UUID(row["incident_id"]),
        agent_run_id=UUID(row["agent_run_id"]),
        plan_id=UUID(row["plan_id"]),
        execution_run_id=UUID(row["execution_run_id"]),
        affected_service=row["affected_service"],
        incident_summary=row["incident_summary"],
        diagnosis_summary=row["diagnosis_summary"],
        action=row["action"],
        plan_reason=row["plan_reason"],
        pending_tasks_after=row["pending_tasks_after"],
        verified_at=datetime.fromisoformat(row["verified_at"]),
    )


def find_recovery_case(
    verification_id: int,
) -> RecoveryCase | None:
    """根据验证编号查询单个历史案例。"""

    with closing(connect()) as conn:
        conn.row_factory = sqlite3.Row

        row = conn.execute(
            _RECOVERY_CASE_SELECT
            + " WHERE c.verification_id = ?",
            (verification_id,),
        ).fetchone()

    if row is None:
        return None

    return _row_to_recovery_case(row)


def list_related_recovery_cases(
    affected_service: str,
    *,
    exclude_incident_id: UUID,
    limit: int = 3,
) -> list[RecoveryCase]:
    """检索同一服务近期的历史恢复案例。"""

    if type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError("limit must be between 1 and 10")

    with closing(connect()) as conn:
        conn.row_factory = sqlite3.Row

        rows = conn.execute(
            f"""
            WITH candidates AS (
                {_RECOVERY_CASE_SELECT}
                WHERE p.affected_service = ?
                  AND i.incident_id != ?
            ),
            ranked AS (
                SELECT *,
                    ROW_NUMBER() OVER (
                        PARTITION BY plan_id
                        ORDER BY verified_at DESC,
                                 verification_id DESC
                    ) AS position
                FROM candidates
            )
            SELECT * FROM ranked
            WHERE position = 1
            ORDER BY verified_at DESC, verification_id DESC
            LIMIT ?
            """,
            (
                affected_service,
                str(exclude_incident_id),
                limit,
            ),
        ).fetchall()

    return [_row_to_recovery_case(row) for row in rows]


def _remember_order_config_recovery_case(
    conn: sqlite3.Connection,
    verification_id: int,
) -> bool:
    """在现有事务中记录经过验证的 F04 成功恢复案例。"""

    cursor = conn.execute(
        f"""
        INSERT INTO order_config_recovery_case (
            verification_id,
            plan_id,
            execution_run_id
        )
        SELECT
            v.verification_id,
            recovery_plan.plan_id,
            h.run_id
        FROM order_config_recovery_verification AS v

        JOIN recovery_plan
            ON recovery_plan.plan_id = v.plan_id

        JOIN harness_run AS h
            ON h.plan_id = recovery_plan.plan_id
            AND h.run_id = CASE
                WHEN json_valid(v.result_json)
                THEN json_extract(
                    v.result_json,
                    '$.execution_run_id'
                )
            END

        WHERE v.verification_id = ?
          AND recovery_plan.affected_service = 'order-api'
          AND recovery_plan.action = ?
          AND recovery_plan.status = 'executed'
          AND h.operation = recovery_plan.action
          AND h.status = 'succeeded'
          AND h.finished_at IS NOT NULL

          AND CASE
              WHEN json_valid(v.result_json) THEN (
                  json_extract(
                      v.result_json, '$.outcome'
                  ) = 'recovered'

                  AND json_extract(
                      v.result_json, '$.plan_id'
                  ) = recovery_plan.plan_id

                  AND json_extract(
                      v.result_json, '$.affected_service'
                  ) = 'order-api'

                  AND json_type(
                      v.result_json, '$.history_matches'
                  ) = 'true'

                  AND json_extract(
                      v.result_json, '$.dispatch_success_count'
                  ) > 0

                  AND json_extract(
                      v.result_json, '$.request_failure_count'
                  ) = 0

                  AND julianday(
                      json_extract(v.result_json, '$.checked_at')
                  ) >= julianday(h.finished_at)
              )
              ELSE 0
          END

          AND {_F04_CONFIRMED_SOURCE_SQL}

        ON CONFLICT(plan_id) DO NOTHING
        """,
        (
            verification_id,
            ORDER_CONFIG_RECOVERY_ACTION,
        ),
    )

    return cursor.rowcount == 1

def remember_order_config_recovery_case(
    verification_id: int,
) -> bool:
    """将已有的成功恢复验证记录收录为历史案例。"""

    if (
        type(verification_id) is not int
        or verification_id <= 0
    ):
        raise ValueError(
            "Invalid verification ID"
        )

    with closing(connect()) as conn, conn:
        return _remember_order_config_recovery_case(
            conn,
            verification_id,
        )
        
# 查询经过独立验证的完整 F04 历史恢复案例。
_ORDER_CONFIG_RECOVERY_CASE_SELECT = f"""
    SELECT
        c.verification_id,
        c.execution_run_id,
        recovery_plan.plan_id,
        recovery_plan.incident_id,
        recovery_plan.affected_service,
        recovery_plan.action,
        recovery_plan.reason AS plan_reason,

        i.summary AS incident_summary,
        h.finished_at AS execution_finished_at,

        CASE
            WHEN s.agent_run_id IS NOT NULL
                THEN 'single_agent'
            ELSE 'multi_agent'
        END AS source_kind,

        COALESCE(
            s.agent_run_id,
            m.coordinator_run_id
        ) AS source_run_id,

        CASE
            WHEN s.agent_run_id IS NOT NULL
                THEN a.verified_diagnosis_json

            WHEN json_valid(r.trace_json)
                THEN json_extract(
                    r.trace_json,
                    '$.verified_diagnosis'
                )
        END AS verified_diagnosis_json,

        v.result_json AS verification_json

    FROM order_config_recovery_case AS c

    JOIN order_config_recovery_verification AS v
        ON v.verification_id = c.verification_id

    JOIN recovery_plan
        ON recovery_plan.plan_id = c.plan_id
        AND recovery_plan.plan_id = v.plan_id

    JOIN incident AS i
        ON i.incident_id = recovery_plan.incident_id

    JOIN harness_run AS h
        ON h.run_id = c.execution_run_id
        AND h.plan_id = recovery_plan.plan_id

    LEFT JOIN order_config_recovery_source AS s
        ON s.plan_id = recovery_plan.plan_id

    LEFT JOIN order_config_agent_run AS a
        ON a.agent_run_id = s.agent_run_id
        AND a.incident_id = recovery_plan.incident_id

    LEFT JOIN order_config_multi_agent_recovery_source AS m
        ON m.plan_id = recovery_plan.plan_id

    LEFT JOIN order_config_multi_agent_run AS r
        ON r.coordinator_run_id = m.coordinator_run_id
        AND r.incident_id = recovery_plan.incident_id

    WHERE recovery_plan.status = 'executed'
      AND recovery_plan.affected_service = 'order-api'
      AND h.operation = recovery_plan.action
      AND h.status = 'succeeded'
      AND h.finished_at IS NOT NULL
      AND {_F04_CONFIRMED_SOURCE_SQL}
"""

def _row_to_order_config_recovery_case(
    row: sqlite3.Row,
) -> OrderConfigRecoveryCase | None:
    """将数据库记录转换为经过校验的 F04 历史案例。"""

    try:
        # 1. 恢复原始诊断和独立验证结果。
        diagnosis = (
            _config_case_diagnosis_adapter.validate_json(
                row["verified_diagnosis_json"]
            )
        )

        verification = (
            _config_case_verification_adapter.validate_json(
                row["verification_json"]
            )
        )

        incident_id = UUID(row["incident_id"])
        plan_id = UUID(row["plan_id"])
        execution_run_id = UUID(row["execution_run_id"])

        finished_at = datetime.fromisoformat(
            row["execution_finished_at"]
        )

        # 2. 校验历史记录的一致性。
        if (
            diagnosis.incident_id != incident_id
            or diagnosis.affected_service != "order-api"
            or verification.plan_id != plan_id
            or verification.execution_run_id
            != execution_run_id
            or verification.affected_service != "order-api"
            or verification.outcome != "recovered"
            or not verification.history_matches
            or verification.dispatch_success_count <= 0
            or verification.request_failure_count != 0
            or diagnosis.rollback_version < 1
            or diagnosis.rollback_version
            != diagnosis.faulty_version - 1
            or verification.expected_version
            != diagnosis.faulty_version + 1
            or verification.observed_version
            != verification.expected_version
            or verification.checked_at < finished_at
        ):
            return None

        # 3. 根据确定性证据生成历史诊断摘要。
        diagnosis_summary = (
            f"Verified F04 configuration fault: "
            f"version {diagnosis.faulty_version}, "
            f"{diagnosis.current_version_error_count} "
            f"configuration errors and "
            f"{diagnosis.log_error_count} matching log events."
        )

        # 4. 构建历史案例对象。
        return OrderConfigRecoveryCase(
            verification_id=row["verification_id"],
            incident_id=incident_id,
            plan_id=plan_id,
            execution_run_id=execution_run_id,
            source_kind=row["source_kind"],
            source_run_id=UUID(row["source_run_id"]),
            affected_service=row["affected_service"],
            incident_summary=row["incident_summary"],
            diagnosis_summary=diagnosis_summary,
            action=row["action"],
            plan_reason=row["plan_reason"],
            faulty_version=diagnosis.faulty_version,
            rollback_version=diagnosis.rollback_version,
            recovered_version=verification.observed_version,
            current_version_error_count=(
                diagnosis.current_version_error_count
            ),
            log_error_count=diagnosis.log_error_count,
            dispatch_success_count=(
                verification.dispatch_success_count
            ),
            verified_at=verification.checked_at,
        )

    except (ValueError, TypeError, KeyError):
        # 损坏的历史记录不能成为可信记忆。
        return None
    
def find_order_config_recovery_case(
    verification_id: int,
) -> OrderConfigRecoveryCase | None:
    """根据恢复验证编号查询 F04 历史案例。"""

    if (
        type(verification_id) is not int
        or verification_id <= 0
    ):
        raise ValueError("Invalid verification ID")

    with closing(connect()) as conn:
        conn.row_factory = sqlite3.Row

        row = conn.execute(
            _ORDER_CONFIG_RECOVERY_CASE_SELECT
            + """
                AND c.verification_id = ?
                AND recovery_plan.action = ?
            """,
            (
                verification_id,
                ORDER_CONFIG_RECOVERY_ACTION,
            ),
        ).fetchone()

    if row is None:
        return None

    return _row_to_order_config_recovery_case(row)


def list_related_order_config_recovery_cases(
    affected_service: str,
    *,
    exclude_incident_id: UUID,
    limit: int = 3,
) -> list[OrderConfigRecoveryCase]:
    """检索相同服务的可信 F04 历史恢复经验。"""

    # 1. 限制检索数量，避免占用过多 Agent 上下文。
    if type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError(
            "limit must be between 1 and 10"
        )

    cases: list[OrderConfigRecoveryCase] = []

    with closing(connect()) as conn:
        conn.row_factory = sqlite3.Row

        # 2. 按服务、故障动作及历史事故进行过滤。
        rows = conn.execute(
            _ORDER_CONFIG_RECOVERY_CASE_SELECT
            + """
                AND recovery_plan.affected_service = ?
                AND recovery_plan.action = ?
                AND recovery_plan.incident_id != ?

                ORDER BY
                    julianday(
                        CASE
                            WHEN json_valid(v.result_json)
                            THEN json_extract(
                                v.result_json,
                                '$.checked_at'
                            )
                        END
                    ) DESC,
                    c.verification_id DESC
            """,
            (
                affected_service,
                ORDER_CONFIG_RECOVERY_ACTION,
                str(exclude_incident_id),
            ),
        )

        # 3. 忽略无效案例，仅保留可信历史经验。
        for row in rows:
            case = _row_to_order_config_recovery_case(
                row
            )

            if case is None:
                continue

            cases.append(case)

            if len(cases) >= limit:
                break

    return cases