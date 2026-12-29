"""F04 Multi-Agent 调查轨迹的持久化与查询。"""

import json

from contextlib import closing
from datetime import datetime, timezone
from uuid import UUID

from pydantic import TypeAdapter

from aegis.harness.multi_agent.contracts import (
    CoordinatorRun,
)

from aegis.harness.multi_agent.evidence import EvidenceIssue
from ..agent.policy import F04PolicyReport

from aegis.harness.runtime import AgentLoopResult

from ..domain import OrderConfigDiagnosis
from .database import connect

# 创建运行记录的 JSON 序列化工具。
_coordinator_adapter = TypeAdapter(CoordinatorRun)

_run_adapter = TypeAdapter(
    AgentLoopResult | None
)

_diagnosis_adapter = TypeAdapter(
    OrderConfigDiagnosis | None
)

# Multi-Agent 证据聚合问题序列化工具。
_merge_issue_adapter = TypeAdapter(
    EvidenceIssue | None
)

# F04 确定性业务验证报告序列化工具。
_policy_report_adapter = TypeAdapter(
    F04PolicyReport | None
)


def save_f04_multi_agent_run(
    coordinator: CoordinatorRun,
    *,
    merged_run: AgentLoopResult | None,
    verified_diagnosis: OrderConfigDiagnosis | None,
    validated_skill_ids: tuple[str, ...],
    merge_issue: EvidenceIssue | None = None,
    policy_report: F04PolicyReport | None = None,
) -> None:
    """保存一次完整的 F04 Multi-Agent 调查。"""

    # 1. 确保调查经过 F04 Skill 校验。
    if validated_skill_ids != ("f04",):
        raise ValueError(
            "F04 trace requires validated skill"
        )

    # 2. 禁止将不完整调查保存为已确认诊断。
    if verified_diagnosis is not None:
        if (
            coordinator.status != "completed"
            or merged_run is None
            or merged_run.status != "completed"
            or merged_run.diagnosis is None
            or merged_run.diagnosis.suggested_action
            is not None
            or verified_diagnosis.incident_id
            != coordinator.incident_id
            or verified_diagnosis.affected_service
            != "order-api"
            or verified_diagnosis.evidence_call_ids
            != merged_run.diagnosis.evidence_call_ids
        ):
            raise ValueError(
                "Verified diagnosis mismatch"
            )

    # 校验聚合失败结果的一致性。
    if merge_issue is not None:
        if (
            merged_run is not None
            or verified_diagnosis is not None
            or policy_report is not None
        ):
            raise ValueError(
                "Conflicting evidence merge result"
            )

    # 校验业务验证报告的一致性。
    if policy_report is not None:
        if (
            policy_report.verified_diagnosis
            != verified_diagnosis
        ):
            raise ValueError(
                "Policy diagnosis mismatch"
            )

        if (
            policy_report.confirmed
            != (verified_diagnosis is not None)
        ):
            raise ValueError(
                "Policy confirmation mismatch"
            )

        if (
            not policy_report.confirmed
            and policy_report.reason is None
        ):
            raise ValueError(
                "Missing policy rejection reason"
            )

        # 无聚合结果时，仅允许非法调查报告。
        if merged_run is None:
            if (
                policy_report.reason
                != "invalid_investigation"
                or policy_report.evidence_call_ids
            ):
                raise ValueError(
                    "Policy report requires merged evidence"
                )

        # 防止验证报告引用不存在的聚合证据。
        else:
            cited_ids = (
                set(merged_run.diagnosis.evidence_call_ids)
                if merged_run.diagnosis is not None
                else set()
            )

            if not set(
                policy_report.evidence_call_ids
            ).issubset(cited_ids):
                raise ValueError(
                    "Invalid policy evidence references"
                )

            if (
                verified_diagnosis is not None
                and policy_report.evidence_call_ids
                != verified_diagnosis.evidence_call_ids
            ):
                raise ValueError(
                    "Verified policy evidence mismatch"
                )
                
    # 3. 将 Coordinator 及子 Agent 记录转换为 JSON 数据。
    coordinator_data = (
        _coordinator_adapter.dump_python(
            coordinator,
            mode="json",
        )
    )

    # 添加计算得到的运行状态与耗时。
    for data, outcome in zip(
        coordinator_data["outcomes"],
        coordinator.outcomes,
        strict=True,
    ):
        data["completed"] = outcome.completed

        if outcome.run is not None:
            data["run"]["elapsed_seconds"] = (
                outcome.run.elapsed_seconds
            )

    recorded_at = datetime.now(
        timezone.utc
    ).isoformat()

    # 4. 构建完整的调查轨迹。
    trace = {
        "coordinator_run_id": str(
            coordinator.coordinator_run_id
        ),
        "incident_id": str(
            coordinator.incident_id
        ),
        "status": coordinator.status,
        "confirmed": verified_diagnosis is not None,
        "elapsed_seconds": coordinator.elapsed_seconds,
        "recorded_at": recorded_at,
        "validated_skill_ids": list(
            validated_skill_ids
        ),
        "coordinator": coordinator_data,
        "merged_run": _run_adapter.dump_python(
            merged_run,
            mode="json",
        ),
        "verified_diagnosis": (
            _diagnosis_adapter.dump_python(
                verified_diagnosis,
                mode="json",
            )
        ),
        "merge_issue": _merge_issue_adapter.dump_python(
            merge_issue,
            mode="json",
        ),
        "policy_report": _policy_report_adapter.dump_python(
            policy_report,
            mode="json",
        ),
    }

    # 5. 通过 SQLite 事务保存完整调查记录。
    with closing(connect()) as conn, conn:
        incident = conn.execute(
            """
            SELECT affected_service
            FROM incident
            WHERE incident_id = ?
            """,
            (str(coordinator.incident_id),),
        ).fetchone()

        if incident is None or incident[0] != "order-api":
            raise ValueError(
                "F04 requires an existing order-api incident"
            )

        conn.execute(
            """
            INSERT INTO order_config_multi_agent_run (
                coordinator_run_id,
                incident_id,
                trace_json,
                recorded_at
            ) VALUES (?, ?, ?, ?)
            """,
            (
                str(coordinator.coordinator_run_id),
                str(coordinator.incident_id),
                json.dumps(
                    trace,
                    ensure_ascii=False,
                    allow_nan=False,
                ),
                recorded_at,
            ),
        )


def find_f04_multi_agent_trace(
    incident_id: UUID,
    coordinator_run_id: UUID,
) -> dict[str, object] | None:
    """根据事故 ID 和父级运行 ID 查询调查轨迹。"""

    with closing(connect()) as conn:
        row = conn.execute(
            """
            SELECT trace_json
            FROM order_config_multi_agent_run
            WHERE incident_id = ?
              AND coordinator_run_id = ?
            """,
            (
                str(incident_id),
                str(coordinator_run_id),
            ),
        ).fetchone()

    if row is None:
        return None

    trace = json.loads(row[0])

    # 兼容旧版本保存的 Multi-Agent 调查记录。
    trace.setdefault("merge_issue", None)
    trace.setdefault("policy_report", None)

    return trace