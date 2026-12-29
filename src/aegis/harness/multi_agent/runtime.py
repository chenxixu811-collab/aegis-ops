"""通用子 Agent 运行机制。"""

from datetime import datetime, timezone
from uuid import uuid4

from ..model_client import ModelClient
from ..runtime import run_agent_loop
from ..observability import loop_scope
from ..tools import ToolRegistry

from .contracts import (
    SubAgentRun,
    SubAgentSpec,
    SubAgentTask,
)

def run_sub_agent(
    task: SubAgentTask,
    spec: SubAgentSpec,
    model: ModelClient,
    registry: ToolRegistry,
    *,
    deadline: float | None = None,
) -> SubAgentRun:
    """在独立上下文、工具权限和预算下运行子 Agent。"""

    # 1. 获取工具注册表实际暴露给模型的工具。
    actual_tools = {
        tool.name
        for tool in registry.model_tools()
    }

    # 2. 确保工具权限与角色定义完全一致。
    if actual_tools != set(spec.allowed_tools):
        raise ValueError(
            "Sub-agent tool permissions mismatch"
        )

    # 3. 创建独立的只读工具注册表。
    scoped_registry = registry.subset_read_only(
        spec.allowed_tools
    )

    # 4. 创建独立运行 ID，并记录启动时间。
    agent_run_id = uuid4()
    started_at = datetime.now(timezone.utc)

    # 5. 为当前子 Agent 创建全新的模型上下文。
    request = task.to_model_request()

    # 6. 复用通用 Agent Runtime 执行任务。
    with loop_scope(
        incident_id=str(task.incident_id),
        agent_run_id=str(agent_run_id),
        coordinator_run_id=str(task.parent_run_id),
        role=spec.role,
    ):
        result = run_agent_loop(
            model,
            scoped_registry,
            request,
            max_model_turns=spec.max_model_turns,
            max_tool_calls=spec.max_tool_calls,
            deadline=deadline,
        )

    # 7. 封装子 Agent 的完整运行记录。
    return SubAgentRun(
        agent_run_id=agent_run_id,
        task=task,
        spec=spec,
        started_at=started_at,
        finished_at=datetime.now(timezone.utc),
        result=result,
    )