"""F04 Multi-Agent 调查应用服务。"""

import os
from collections.abc import Callable
from uuid import UUID

from aegis.harness.model_client import ModelClient

from ..adapters.order_config import OrderConfigReader

from ..metrics import OrderConfigMetricsReader

from ..log_analysis.recent_log_reader import (
    RecentLogReader,
)

from ..agent.model_factory import (
    create_order_config_sub_agent_model,
)

from ..agent.tools import (
    build_order_config_tool_registry,
)

from ..agent.multi_agent.coordinator import (
    run_f04_multi_agent,
)

from ..agent.multi_agent.verification import (
    verify_f04_multi_agent,
)

from ..repository import (
    save_f04_multi_agent_run,
    find_f04_multi_agent_trace,
)

from .incident_service import get_incident
from .memory_service import load_order_config_memory

from .skill_service import (
    _validate_order_config_skill,
)

from .errors import (
    IncidentNotFoundError,
    AgentSkillConfigurationError,
)


def investigate_f04_multi_agent(
    incident_id: UUID,
    metrics: OrderConfigMetricsReader,
    config_reader: OrderConfigReader,
    log_reader: RecentLogReader,
    *,
    model_factory: Callable[
        [str], ModelClient
    ] = create_order_config_sub_agent_model,
) -> dict[str, object]:
    """执行完整的 F04 Multi-Agent 调查工作流。"""

    # 1. 查询已经登记的事故。
    incident = get_incident(incident_id)

    if incident is None:
        raise IncidentNotFoundError(
            str(incident_id)
        )

    if incident.affected_service != "order-api":
        raise AgentSkillConfigurationError(
            "F04 only supports order-api incidents"
        )

    # 2. 复用原有 Skill 校验机制。
    registry = build_order_config_tool_registry(
        incident,
        metrics,
        config_reader,
        log_reader=log_reader,
    )

    validated_skill_ids = (
        _validate_order_config_skill(
            incident,
            registry,
        )
    )

    # 3. 加载当前调查所需的历史记忆快照。
    historical_cases = load_order_config_memory(
        incident,
    )

    # 4. 调用 Multi-Agent Coordinator。
    coordinator = run_f04_multi_agent(
        incident,
        metrics,
        config_reader,
        log_reader,
        model_factory=model_factory,
        historical_cases=historical_cases,
        execution_mode=os.environ.get("AEGIS_F04_EXECUTION_MODE", "sequential"),
    )
    
    # 4. 聚合证据并验证根因。
    verification = verify_f04_multi_agent(
        incident,
        coordinator,
    )

    # 5. 保存完整调查轨迹。
    save_f04_multi_agent_run(
        coordinator,
        merged_run=verification.merged_run,
        verified_diagnosis=verification.verified_diagnosis,
        validated_skill_ids=validated_skill_ids,
        merge_issue=verification.merge_issue,
        policy_report=verification.policy_report,
    )

    # 6. 从数据库读取已经持久化的结果。
    trace = find_f04_multi_agent_trace(
        incident_id,
        coordinator.coordinator_run_id,
    )

    if trace is None:
        raise RuntimeError(
            "Multi-agent trace was not persisted"
        )

    return trace