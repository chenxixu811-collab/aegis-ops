"""F04 Multi-Agent 证据聚合与根因验证。"""

from dataclasses import dataclass

from aegis.harness.runtime import AgentLoopResult

from aegis.harness.multi_agent.contracts import (
    CoordinatorRun,
)

from aegis.harness.multi_agent.evidence import (
    EvidenceIssue,
    audit_sub_agent_evidence,
)

from ...domain import (
    Incident,
    OrderConfigDiagnosis,
)

from ..policy import (
    F04PolicyReport,
    audit_order_config_diagnosis,
)

from .roles import F04_SUB_AGENTS


@dataclass(frozen=True)
class F04MultiAgentVerification:
    """记录 Multi-Agent 证据聚合与验证结果。"""

    merged_run: AgentLoopResult | None
    verified_diagnosis: OrderConfigDiagnosis | None
    
    merge_issue: EvidenceIssue | None = None
    policy_report: F04PolicyReport | None = None

    @property
    def confirmed(self) -> bool:
        """判断 F04 根因是否得到确定性确认。"""
        return self.verified_diagnosis is not None


def verify_f04_multi_agent(
    incident: Incident,
    coordinator: CoordinatorRun,
) -> F04MultiAgentVerification:
    """聚合多个子 Agent 的证据并验证 F04 根因。"""

    # 1. 校验事故与调查运行是否匹配。
    if (
        incident.affected_service != "order-api"
        or coordinator.incident_id!= incident.incident_id
    ):
        return F04MultiAgentVerification(
            merged_run=None,
            verified_diagnosis=None,
            policy_report=F04PolicyReport(
                reason="invalid_investigation"
            ),
        )

    # 2. 聚合所有子 Agent 提供的有效证据。
    merge_report = audit_sub_agent_evidence(
        coordinator=coordinator,
        expected_specs=F04_SUB_AGENTS,
        affected_service=incident.affected_service,
    )

    if (
        not merge_report.accepted
        or merge_report.merged_run is None
    ):
        return F04MultiAgentVerification(
            merged_run=None,
            verified_diagnosis=None,
            merge_issue=merge_report.issue,
        )

    # 3. 执行 F04 业务一致性验证。
    policy_report = audit_order_config_diagnosis(
        incident,
        merge_report.merged_run,
    )

    # 4. 返回完整的两阶段验证结果。
    return F04MultiAgentVerification(
        merged_run=merge_report.merged_run,
        verified_diagnosis=(
            policy_report.verified_diagnosis
        ),
        policy_report=policy_report,
    )