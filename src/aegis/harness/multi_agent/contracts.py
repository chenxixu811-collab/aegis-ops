"""Multi-Agent Harness 的角色、任务及运行结果定义。"""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID
from typing import Literal

ExecutionMode = Literal["sequential", "parallel"]

from ..memory import (
    MemoryEntry,
    validate_memory_snapshot,
)
from ..model_client import ModelRequest
from ..runtime import AgentLoopResult


@dataclass(frozen=True)
class SubAgentSpec:
    """定义子 Agent 的角色、工具权限及运行预算。"""

    role: str
    allowed_tools: tuple[str, ...]
    max_model_turns: int
    max_tool_calls: int

    def __post_init__(self) -> None:
        """Validate role, permissions and budgets before running a sub-agent."""
        if not self.role.strip():
            raise ValueError("Sub-agent role must not be empty")
        if (
            not self.allowed_tools
            or any(not name.strip() for name in self.allowed_tools)
            or len(set(self.allowed_tools)) != len(self.allowed_tools)
        ):
            raise ValueError("Invalid sub-agent tool permissions")
        if (
            type(self.max_model_turns) is not int
            or self.max_model_turns < 1
            or type(self.max_tool_calls) is not int
            or self.max_tool_calls < 1
        ):
            raise ValueError("Invalid sub-agent budget")


@dataclass(frozen=True)
class SubAgentTask:
    """记录协调器委派给子 Agent 的独立调查任务。"""

    task_id: UUID
    parent_run_id: UUID
    incident_id: UUID

    incident_summary: str
    affected_service: str

    # 当前调查开始时获得的历史记忆快照。
    historical_cases: tuple[MemoryEntry, ...] = ()
    
    def to_model_request(self) -> ModelRequest:
        """为当前任务创建独立的模型上下文。"""
        
        # 防止独立调用 Sub-Agent 绕过记忆约束。
        validate_memory_snapshot(
            self.historical_cases,
        )

        return ModelRequest(
            incident_summary=self.incident_summary,
            affected_service=self.affected_service,
            tools=(),
            tool_calls=(),
            tool_results=(),
            historical_cases=self.historical_cases,
        )
        
@dataclass(frozen=True)
class SubAgentRun:
    """记录一次子 Agent 执行及其所属的父任务。"""

    agent_run_id: UUID

    task: SubAgentTask
    spec: SubAgentSpec

    started_at: datetime
    finished_at: datetime

    result: AgentLoopResult

    @property
    def parent_run_id(self) -> UUID:
        """查询当前子 Agent 所属的协调器运行 ID。"""

        return self.task.parent_run_id

    @property
    def elapsed_seconds(self) -> float:
        """计算子 Agent 实际运行耗时。"""

        return (
            self.finished_at - self.started_at
        ).total_seconds()

    @property
    def completed(self) -> bool:
        """判断子 Agent 是否完成调查且未提出越权操作。"""

        return (
            self.result.status == "completed"
            and self.result.diagnosis is not None
            and self.result.diagnosis.suggested_action is None
        )
        
@dataclass(frozen=True)
class SubAgentOutcome:
    """记录一次子 Agent 调度的结果。"""

    task: SubAgentTask
    spec: SubAgentSpec
    run: SubAgentRun | None = None
    error: str | None = None

    @property
    def completed(self) -> bool:
        """判断子 Agent 是否正常完成。"""
        return (
            self.error is None
            and self.run is not None
            and self.run.completed
        )


@dataclass(frozen=True)
class CoordinatorRun:
    """记录 Coordinator 的完整调度过程。"""

    coordinator_run_id: UUID
    incident_id: UUID

    started_at: datetime
    finished_at: datetime

    outcomes: tuple[SubAgentOutcome, ...]
    execution_mode: ExecutionMode = "sequential"
    worker_count: int = 1

    @property
    def status(self) -> Literal[
        "completed",
        "partial",
        "failed",
    ]:
        """根据子 Agent 的完成情况计算整体状态。"""

        completed_count = sum(
            outcome.completed
            for outcome in self.outcomes
        )

        if completed_count == 0:
            return "failed"

        if completed_count == len(self.outcomes):
            return "completed"

        return "partial"

    @property
    def elapsed_seconds(self) -> float:
        """计算协调器整体运行耗时。"""
        return (
            self.finished_at - self.started_at
        ).total_seconds()
