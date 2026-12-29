"""Multi-Agent 证据校验、隔离与聚合。"""

from dataclasses import dataclass, replace
from typing import Literal

from ..memory import (
    MemoryContext,
    validate_memory_snapshot,
)

from ..model_client import (
    FinalDiagnosis,
    ToolCall,
    ToolResult,
)

from ..runtime import AgentLoopResult

from .contracts import CoordinatorRun, SubAgentSpec

EvidenceIssueCode = Literal[
    "role_mismatch",
    "sub_agent_failed",
    "sub_agent_incomplete",
    "unauthorized_action",
    "scope_mismatch",
    "duplicate_identity",
    "missing_diagnosis",
    "duplicate_call_id",
    "citation_mismatch",
    "tool_permissions_mismatch",
    "missing_required_tools",
    "tool_failed",
    "cross_service",
    "duplicate_tool",
    "sub_agent_timed_out",
    "coordinator_deadline_exceeded",
    "invalid_memory_snapshot",
    "memory_snapshot_mismatch",
    "memory_evidence_collision",
]


@dataclass(frozen=True)
class EvidenceIssue:
    """记录证据校验失败的具体原因。"""

    code: EvidenceIssueCode

    role: str | None = None
    call_id: str | None = None
    tool_name: str | None = None


@dataclass(frozen=True)
class EvidenceMergeReport:
    """记录证据聚合的结构化校验结果。"""

    merged_run: AgentLoopResult | None = None
    issue: EvidenceIssue | None = None

    @property
    def accepted(self) -> bool:
        """判断证据聚合是否通过校验。"""
        return (
            self.merged_run is not None
            and self.issue is None
        )
        
def audit_sub_agent_evidence(
    coordinator: CoordinatorRun,
    expected_specs: tuple[SubAgentSpec, ...],
    affected_service: str,
) -> EvidenceMergeReport:
    """校验子 Agent 证据并返回结构化聚合报告。"""

    # 1. 检查预期角色与实际角色。
    expected_roles = {
        spec.role for spec in expected_specs
    }

    if (
        not expected_specs
        or len(expected_roles) != len(expected_specs)
        or tuple(
            outcome.spec
            for outcome in coordinator.outcomes
        ) != expected_specs
    ):
        return EvidenceMergeReport(
            issue=EvidenceIssue(
                code="role_mismatch"
            )
        )
    
    # 使用第一个子任务的历史记忆作为一致性基准。
    expected_memory = (
        coordinator.outcomes[0].task.historical_cases
    )

    try:
        validate_memory_snapshot(
            expected_memory,
        )

    except ValueError:
        return EvidenceMergeReport(
            issue=EvidenceIssue(
                code="invalid_memory_snapshot"
            )
        )
        
    # 通用记忆 ID 不允许与当前工具证据 ID 混用。
    memory_ids = {
        entry.memory_id
        for entry in expected_memory
        if isinstance(entry, MemoryContext)
    }

    merged_calls: list[ToolCall] = []
    merged_results: list[ToolResult] = []
    merged_evidence_ids: list[str] = []

    seen_run_ids = set()
    seen_task_ids = set()
    seen_tool_names: set[str] = set()

    # 2. 逐个检查子 Agent 的执行状态。
    for outcome in coordinator.outcomes:

        role = outcome.spec.role
        run = outcome.run

        def reject(
            code: EvidenceIssueCode,
            call_id: str | None = None,
            tool_name: str | None = None,
        ) -> EvidenceMergeReport:
            """构建当前角色的证据拒绝报告。"""

            return EvidenceMergeReport(
                issue=EvidenceIssue(
                    code=code,
                    role=role,
                    call_id=call_id,
                    tool_name=tool_name,
                )
            )

        if outcome.error == "CoordinatorDeadlineExceeded":
            return reject(
                "coordinator_deadline_exceeded"
            )

        if outcome.error is not None or run is None:
            return reject(
                "sub_agent_failed"
            )

        if run.result.status == "timed_out":
            return reject(
                "sub_agent_timed_out"
            )

        if run.result.status != "completed":
            return reject(
                "sub_agent_incomplete"
            )

        diagnosis = run.result.diagnosis

        if diagnosis is None:
            return reject("missing_diagnosis")

        if diagnosis.suggested_action is not None:
            return reject("unauthorized_action")

        # 3. 检查任务、事故与服务关联。
        if (
            run.task != outcome.task
            or run.spec != outcome.spec
            or run.task.parent_run_id
            != coordinator.coordinator_run_id
            or run.task.incident_id
            != coordinator.incident_id
            or run.task.affected_service
            != affected_service
        ):
            return reject("scope_mismatch")
        
        # 确保所有子 Agent 使用相同的历史记忆快照。
        try:
            validate_memory_snapshot(
                run.task.historical_cases,
            )

        except ValueError:
            return reject(
                "invalid_memory_snapshot"
            )

        if (
            run.task.historical_cases
            != expected_memory
        ):
            return reject(
                "memory_snapshot_mismatch"
            )

        if (
            run.agent_run_id in seen_run_ids
            or run.task.task_id in seen_task_ids
        ):
            return reject("duplicate_identity")

        seen_run_ids.add(run.agent_run_id)
        seen_task_ids.add(run.task.task_id)

        result = run.result

        # 4. 检查证据引用的完整性。
        calls_by_id = {
            call.call_id: call
            for call in result.tool_calls
        }

        results_by_id = {
            item.call_id: item
            for item in result.tool_results
        }

        cited_ids = diagnosis.evidence_call_ids
        
        # 历史记忆标识不能充当当前工具调用标识。
        if memory_ids.intersection(calls_by_id):
            return reject(
                "memory_evidence_collision"
            )

        if (
            len(calls_by_id) != len(result.tool_calls)
            or len(results_by_id) != len(result.tool_results)
            or len(set(cited_ids)) != len(cited_ids)
        ):
            return reject("duplicate_call_id")

        if (
            set(cited_ids) != set(calls_by_id)
            or set(cited_ids) != set(results_by_id)
        ):
            return reject("citation_mismatch")

        # 5. 检查工具权限及必要证据。
        tool_names = {
            call.name
            for call in result.tool_calls
        }

        allowed_tools = set(
            run.spec.allowed_tools
        )

        if tool_names - allowed_tools:
            return reject(
                "tool_permissions_mismatch"
            )

        if allowed_tools - tool_names:
            return reject(
                "missing_required_tools"
            )

        if len(tool_names) != len(result.tool_calls):
            return reject("duplicate_tool")

        # 6. 检查并聚合每条证据。
        for call_id in cited_ids:

            call = calls_by_id[call_id]
            tool_result = results_by_id[call_id]

            if tool_result.error is not None:
                return reject(
                    "tool_failed",
                    call_id,
                    call.name,
                )

            if (
                call.arguments.get("service")
                != affected_service
            ):
                return reject(
                    "cross_service",
                    call_id,
                    call.name,
                )

            if call.name in seen_tool_names:
                return reject(
                    "duplicate_tool",
                    call_id,
                    call.name,
                )

            seen_tool_names.add(call.name)

            global_call_id = (
                f"{run.agent_run_id}:{call_id}"
            )

            merged_calls.append(
                call.model_copy(
                    update={
                        "call_id": global_call_id
                    }
                )
            )

            merged_results.append(
                replace(
                    tool_result,
                    call_id=global_call_id,
                )
            )

            merged_evidence_ids.append(
                global_call_id
            )

    # 7. 返回经过校验的完整证据。
    merged_run = AgentLoopResult(
        status="completed",
        diagnosis=FinalDiagnosis(
            summary=(
                "Scoped multi-agent evidence collected; "
                "root cause requires verification."
            ),
            evidence_call_ids=tuple(
                merged_evidence_ids
            ),
            suggested_action=None,
        ),
        tool_calls=tuple(merged_calls),
        tool_results=tuple(merged_results),
    )

    return EvidenceMergeReport(
        merged_run=merged_run
    )
    
def merge_sub_agent_evidence(
    coordinator: CoordinatorRun,
    expected_specs: tuple[SubAgentSpec, ...],
    affected_service: str,
) -> AgentLoopResult | None:
    """兼容原有证据聚合接口。"""

    report = audit_sub_agent_evidence(
        coordinator=coordinator,
        expected_specs=expected_specs,
        affected_service=affected_service,
    )

    return report.merged_run