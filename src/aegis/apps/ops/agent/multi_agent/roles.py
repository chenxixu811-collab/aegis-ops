"""F04 配置故障调查的 Multi-Agent 角色配置。"""

from aegis.harness.multi_agent.contracts import SubAgentSpec

# 指标调查 Agent。
F04_METRICS_AGENT = SubAgentSpec(
    role="metrics_agent",
    allowed_tools=(
        "read_order_config_metrics",
        "read_connection_pool",
    ),
    max_model_turns=3,
    max_tool_calls=2,
)


# 配置变更与日志调查 Agent。
F04_CHANGE_AGENT = SubAgentSpec(
    role="change_agent",
    allowed_tools=(
        "read_order_config_history",
        "analyze_service_logs",
    ),
    max_model_turns=3,
    max_tool_calls=2,
)


# F04 协调器需要调度的全部子 Agent。
F04_SUB_AGENTS = (
    F04_METRICS_AGENT,
    F04_CHANGE_AGENT,
)