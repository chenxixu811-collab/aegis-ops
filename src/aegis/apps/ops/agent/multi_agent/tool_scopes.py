"""为 F04 子 Agent 构建相互隔离的只读工具注册表。"""

from aegis.harness.tools import ToolRegistry

from ...domain import Incident
from ...metrics import OrderConfigMetricsReader
from ...adapters.order_config import OrderConfigReader
from ...log_analysis.recent_log_reader import RecentLogReader

from ..tools import build_order_config_tool_registry

from .roles import (
    F04_METRICS_AGENT,
    F04_CHANGE_AGENT,
)


def build_f04_sub_agent_registries(
    incident: Incident,
    metrics: OrderConfigMetricsReader,
    config_reader: OrderConfigReader,
    log_reader: RecentLogReader,
) -> dict[str, ToolRegistry]:
    """根据子 Agent 角色构建独立工具注册表。"""

    # 1. 限制 F04 的事故服务范围。
    if incident.affected_service != "order-api":
        raise ValueError(
            "F04 only supports order-api"
        )

    # 2. 复用已有的 F04 完整工具注册表。
    parent_registry = build_order_config_tool_registry(
        incident,
        metrics,
        config_reader,
        log_reader=log_reader,
    )

    # 3. 构建 Metrics Agent 的工具注册表。
    metrics_registry = parent_registry.subset_read_only(
        F04_METRICS_AGENT.allowed_tools
    )

    # 4. 构建 Change Agent 的工具注册表。
    change_registry = parent_registry.subset_read_only(
        F04_CHANGE_AGENT.allowed_tools
    )

    # 5. 按角色名称返回各自独立的注册表。
    return {
        F04_METRICS_AGENT.role: metrics_registry,
        F04_CHANGE_AGENT.role: change_registry,
    }