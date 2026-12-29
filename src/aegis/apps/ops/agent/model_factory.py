"""根据 Ops 事故场景构建模型客户端，注入业务指令与动作白名单。"""

import os

from aegis.harness.context import ContextBudget
from aegis.harness.deepseek_client import DeepSeekModelClient

from .prompts.inventory_worker import INVENTORY_DIAGNOSIS_PROMPT
from .prompts.order_api import F02_DIAGNOSIS_PROMPT, F04_DIAGNOSIS_PROMPT
from .multi_agent.roles import (
    F04_METRICS_AGENT,
    F04_CHANGE_AGENT,
)

from .prompts.order_config_sub_agents import (
    F04_METRICS_AGENT_PROMPT,
    F04_CHANGE_AGENT_PROMPT,
)

def _ops_context_budget() -> ContextBudget:
    """Local heuristic budget, configurable independently of the provider."""
    return ContextBudget(
        max_estimated_tokens=int(os.environ.get("AEGIS_CONTEXT_TOKEN_BUDGET", "65536")),
    )


def create_inventory_model_client() -> DeepSeekModelClient:
    """构建支持 F01、F03 恢复建议的库存服务诊断模型。"""
    return DeepSeekModelClient(
        context_budget=_ops_context_budget(),
        system_prompt=INVENTORY_DIAGNOSIS_PROMPT,
        allowed_actions=(
            "resume_worker",
            "restore_worker_processing_config",
        ),
    )


def create_order_model_client() -> DeepSeekModelClient:
    """构建当前仅允许只读调查、禁止提出恢复动作的 F02 模型。"""
    return DeepSeekModelClient(
        context_budget=_ops_context_budget(),
        system_prompt=F02_DIAGNOSIS_PROMPT,
        allowed_actions=(),
    )


def create_order_config_model_client() -> DeepSeekModelClient:
    """Read-only F04 model; recovery actions are not model-authorized."""
    return DeepSeekModelClient(
        context_budget=_ops_context_budget(),
        system_prompt=F04_DIAGNOSIS_PROMPT,
        allowed_actions=(),
    )


def create_order_config_sub_agent_model(
    role: str,
) -> DeepSeekModelClient:
    """根据 F04 子 Agent 角色创建独立模型客户端。"""

    prompts = {
        F04_METRICS_AGENT.role: F04_METRICS_AGENT_PROMPT,
        F04_CHANGE_AGENT.role: F04_CHANGE_AGENT_PROMPT,
    }

    if role not in prompts:
        raise ValueError(
            f"Unsupported sub-agent role: {role}"
        )

    return DeepSeekModelClient(
        context_budget=_ops_context_budget(),
        system_prompt=prompts[role],
        allowed_actions=(),
    )