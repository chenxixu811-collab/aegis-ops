"""历史恢复案例检索与 Agent 记忆上下文构建。"""

from aegis.harness.memory import (
    MemoryContext,
    MemoryFact,
)

from ..domain import (
    Incident,
    OrderConfigRecoveryCase,
)

from ..repository import (
    list_related_order_config_recovery_cases,
)


def to_order_config_memory_context(
    case: OrderConfigRecoveryCase,
) -> MemoryContext:
    """将已验证的 F04 恢复案例转换为通用记忆。"""

    return MemoryContext(
        memory_id=(
            f"f04-recovery:{case.verification_id}"
        ),
        category="f04_recovery",
        summary=case.diagnosis_summary,
        observed_at=case.verified_at.isoformat(),
        facts=(
            MemoryFact(
                "incident_id",
                str(case.incident_id),
            ),
            MemoryFact(
                "source_run_id",
                str(case.source_run_id),
            ),
            MemoryFact(
                "source_kind",
                case.source_kind,
            ),
            MemoryFact(
                "affected_service",
                case.affected_service,
            ),
            MemoryFact(
                "action",
                case.action,
            ),
            MemoryFact(
                "faulty_version",
                case.faulty_version,
            ),
            MemoryFact(
                "rollback_version",
                case.rollback_version,
            ),
            MemoryFact(
                "recovered_version",
                case.recovered_version,
            ),
            MemoryFact(
                "config_error_count",
                case.current_version_error_count,
            ),
            MemoryFact(
                "log_error_count",
                case.log_error_count,
            ),
            MemoryFact(
                "dispatch_success_count",
                case.dispatch_success_count,
            ),
        ),
    )


def load_order_config_memory(
    incident: Incident,
) -> tuple[MemoryContext, ...]:
    """加载与当前 F04 调查相关的历史记忆。"""

    if incident.affected_service != "order-api":
        return ()

    cases = list_related_order_config_recovery_cases(
        incident.affected_service,
        exclude_incident_id=incident.incident_id,
        limit=3,
    )

    return tuple(
        to_order_config_memory_context(case)
        for case in cases
    )