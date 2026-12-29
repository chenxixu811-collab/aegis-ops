"""F04 配置故障的 Multi-Agent 调查入口。"""

from collections.abc import Callable

from aegis.harness.model_client import ModelClient
from aegis.harness.memory import MemoryEntry


from aegis.harness.multi_agent.contracts import (
    CoordinatorRun,
    ExecutionMode,
)

from aegis.harness.multi_agent.coordinator import (
    run_coordinator,
)

from ...domain import Incident

from ...metrics import OrderConfigMetricsReader

from ...adapters.order_config import OrderConfigReader

from ...log_analysis.recent_log_reader import RecentLogReader

from ..model_factory import (
    create_order_config_sub_agent_model,
)

from .roles import F04_SUB_AGENTS

from .tool_scopes import (
    build_f04_sub_agent_registries,
)

def run_f04_multi_agent(
    incident: Incident,
    metrics: OrderConfigMetricsReader,
    config_reader: OrderConfigReader,
    log_reader: RecentLogReader,
    *,
    model_factory: Callable[
        [str], ModelClient
    ] = create_order_config_sub_agent_model,
    historical_cases: tuple[MemoryEntry, ...] = (),
    execution_mode: ExecutionMode = "sequential",
) -> CoordinatorRun:
    """通过多个子 Agent 完成 F04 故障调查。"""

    # 1. 构建各子 Agent 独立的工具注册表。
    registries = build_f04_sub_agent_registries(
        incident,
        metrics,
        config_reader,
        log_reader,
    )

    # 2. 调用通用 Coordinator 统一调度。
    return run_coordinator(
        incident_id=incident.incident_id,
        incident_summary=incident.summary,
        affected_service=incident.affected_service,
        specs=F04_SUB_AGENTS,
        registries=registries,
        model_factory=model_factory,
        max_total_model_turns=6,
        max_total_tool_calls=4,
        historical_cases=historical_cases,
        execution_mode=execution_mode,
    )