"""通用 Multi-Agent 协调与任务调度机制。"""

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from uuid import UUID, uuid4

from math import isfinite
from time import monotonic

from ..memory import (
    MemoryEntry,
    validate_memory_snapshot,
)
from ..model_client import ModelClient
from ..tools import ToolRegistry

from .contracts import (
    CoordinatorRun,
    ExecutionMode,
    SubAgentOutcome,
    SubAgentSpec,
    SubAgentTask,
)

from .runtime import run_sub_agent


_logger = logging.getLogger(__name__)
_SAFE_FAILURE_CODES = {
    "Tool call ID does not match its result": "tool_result_id_mismatch",
    "Model returned no available function call": "unavailable_function_call",
    "Diagnosis proposes a disallowed recovery action": "disallowed_recovery_action",
    "Diagnosis cites an unavailable tool result": "unavailable_evidence_reference",
    "Sub-agent tool permissions mismatch": "tool_permissions_mismatch",
    "Invalid agent loop budget": "invalid_agent_budget",
}


def run_coordinator(
    *,
    incident_id: UUID,
    incident_summary: str,
    affected_service: str,
    specs: tuple[SubAgentSpec, ...],
    registries: Mapping[str, ToolRegistry],
    model_factory: Callable[[str], ModelClient],
    max_total_model_turns: int,
    max_total_tool_calls: int,
    max_sub_agent_seconds: float = 60.0,
    max_total_seconds: float = 120.0,
    historical_cases: tuple[MemoryEntry, ...] = (),
    execution_mode: ExecutionMode = "sequential",
    max_workers: int = 2,
) -> CoordinatorRun:
    """统一调度多个相互独立的子 Agent。"""
    
    # 调度前校验历史记忆，避免非法上下文进入模型。
    validate_memory_snapshot(
        historical_cases,
    )
    
    if execution_mode not in ("sequential", "parallel"):
        raise ValueError("Invalid coordinator execution mode")
    if type(max_workers) is not int or not 1 <= max_workers <= 32:
        raise ValueError("Invalid coordinator worker count")

    for limit in (
        max_sub_agent_seconds,
        max_total_seconds,
    ):
        if (
            type(limit) not in (int, float)
            or not isfinite(limit)
            or limit <= 0
        ):
            raise ValueError(
                "Invalid coordinator time budget"
            )

    # 1. 校验角色及工具注册表配置。
    if any(type(limit) is not int or limit < 1 for limit in (
        max_total_model_turns, max_total_tool_calls,
    )):
        raise ValueError("Invalid coordinator budget")

    roles = tuple(spec.role for spec in specs)

    if not roles or len(set(roles)) != len(roles):
        raise ValueError(
            "Invalid coordinator agent roles"
        )

    if set(roles) != set(registries):
        raise ValueError(
            "Coordinator registry roles mismatch"
        )

    # 2. 校验各角色的工具权限。
    for spec in specs:
        actual_tools = {
            tool.name
            for tool in registries[spec.role].model_tools()
        }

        if actual_tools != set(spec.allowed_tools):
            raise ValueError(
                f"Tool permissions mismatch: {spec.role}"
            )

    # 3. 计算所有子 Agent 的预算上限。
    required_model_turns = sum(
        spec.max_model_turns
        for spec in specs
    )

    required_tool_calls = sum(
        spec.max_tool_calls
        for spec in specs
    )

    # 4. 防止任务总预算超出 Coordinator 限制。
    if required_model_turns > max_total_model_turns:
        raise ValueError(
            "Coordinator model budget exceeded"
        )

    if required_tool_calls > max_total_tool_calls:
        raise ValueError(
            "Coordinator tool budget exceeded"
        )

    # 5. 创建父级运行记录。
    coordinator_run_id = uuid4()
    started_at = datetime.now(timezone.utc)
    
    coordinator_deadline = (
        monotonic() + max_total_seconds
    )
    

    def execute_role(spec: SubAgentSpec) -> SubAgentOutcome:
        # Each role has a separate task/context and a fixed local budget.
        task = SubAgentTask(
            task_id=uuid4(),
            parent_run_id=coordinator_run_id,
            incident_id=incident_id,
            incident_summary=incident_summary,
            affected_service=affected_service,
            historical_cases=historical_cases,
        )
        if monotonic() >= coordinator_deadline:
            return SubAgentOutcome(
                task=task, spec=spec, error="CoordinatorDeadlineExceeded",
            )

        sub_agent_deadline = min(
            coordinator_deadline, monotonic() + max_sub_agent_seconds,
        )
        try:
            model = model_factory(spec.role)
            run = run_sub_agent(
                task=task,
                spec=spec,
                model=model,
                registry=registries[spec.role],
                deadline=sub_agent_deadline,
            )
            # A worker may return after its deadline. Preserve collected
            # evidence, but never publish a late success in parallel mode.
            if (
                execution_mode == "parallel"
                and run.result.status == "completed"
                and monotonic() >= sub_agent_deadline
            ):
                run = replace(run, result=replace(
                    run.result, status="timed_out", diagnosis=None,
                ))
            return SubAgentOutcome(task=task, spec=spec, run=run)
        except Exception as exc:
            reason = (
                _SAFE_FAILURE_CODES.get(str(exc), "unclassified")
                if type(exc) is ValueError else "unclassified"
            )
            _logger.warning(
                "Sub-agent failed: role=%s error_type=%s reason=%s",
                spec.role, type(exc).__name__, reason,
            )
            return SubAgentOutcome(
                task=task, spec=spec, error=type(exc).__name__,
            )

    if execution_mode == "parallel":
        worker_count = min(max_workers, len(specs))
        # Join all workers before returning: no detached background reads.
        # Python threads cannot forcibly stop an in-flight blocking call;
        # deadline checks reject late results, not hard-cancel the call.
        with ThreadPoolExecutor(
            max_workers=worker_count, thread_name_prefix="aegis-sub-agent",
        ) as executor:
            futures = [executor.submit(execute_role, spec) for spec in specs]
            outcomes = tuple(future.result() for future in futures)
    else:
        worker_count = 1
        outcomes = tuple(execute_role(spec) for spec in specs)

    # 7. 返回 Coordinator 完整调度记录。
    return CoordinatorRun(
        coordinator_run_id=coordinator_run_id,
        incident_id=incident_id,
        started_at=started_at,
        finished_at=datetime.now(timezone.utc),
        outcomes=outcomes,
        execution_mode=execution_mode,
        worker_count=worker_count,
    )
