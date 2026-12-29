from collections.abc import Callable
from dataclasses import replace,dataclass
from datetime import datetime, timezone
from typing import Literal, TypeVar
from uuid import uuid4
from time import monotonic

from .state import Run, RunStatus
from .model_client import (
    FinalDiagnosis,
    ModelClient,
    ModelRequest,
    ToolResult,
    ToolCall,
    ModelTimeoutError,
)
from .tools import ToolRegistry
from .memory import MemoryEntry
from .middleware import AgentMiddleware, MiddlewareChain
from .context import ContextBudgetExceeded
from .observability import observe_agent_loop


T = TypeVar("T")

def run_operation(
    operation:str,
    task: Callable[[],T],
    *,
    raise_on_error: bool = False,
    on_finish: Callable[[Run], None] | None = None,
) -> tuple[Run,T | None]:
    """执行一次操作,返回运行记录和操作结果"""
    run = Run(
        run_id=uuid4(),
        operation=operation,
        started_at=datetime.now(timezone.utc),
    )
    
    try:
        value = task()
    except Exception as exc:
        failed_run = replace(
            run,
            status=RunStatus.FAILED,
            finished_at=datetime.now(timezone.utc),
            error = f"{type(exc).__name__}: {exc}",
        )
        if on_finish is not None:
            on_finish(failed_run)
        
        if raise_on_error:
            raise
        return failed_run, None
    
    succeeded_run = replace(
        run,
        status=RunStatus.SUCCEEDED,
        finished_at=datetime.now(timezone.utc),
    )
    if on_finish is not None:
        on_finish(succeeded_run)
    return succeeded_run, value

@dataclass(frozen=True)
class AgentLoopResult:
    status: Literal[
        "completed",
        "budget_exhausted",
        "duplicate_call_id",
        "timed_out",
    ]
    diagnosis: FinalDiagnosis | None
    tool_results: tuple[ToolResult, ...]
    tool_calls: tuple[ToolCall, ...] = ()
    
@dataclass(frozen=True)
class AgentCheckpoint:
    remaining_model_turns: int
    remaining_tool_calls: int
    tool_calls: tuple[ToolCall, ...]
    tool_results: tuple[ToolResult, ...]
    # 保留 Agent 调查开始时获得的历史记忆。
    historical_cases: tuple[MemoryEntry, ...] = ()


@observe_agent_loop
def run_agent_loop(
    model: ModelClient,
    registry: ToolRegistry,
    request: ModelRequest,
    *,
    max_model_turns: int = 4,
    max_tool_calls: int = 2,
    checkpoint: AgentCheckpoint | None = None,
    on_checkpoint: Callable[[AgentCheckpoint], None] | None = None,
    deadline: float | None = None,
    middlewares: tuple[AgentMiddleware, ...] = (),
) -> AgentLoopResult:
    """在预算内收集工具结果，直到模型给出诊断。"""
    if max_model_turns < 1 or max_tool_calls < 0:
        raise ValueError("Invalid agent loop budget")
    
    if checkpoint is None:
        checkpoint = AgentCheckpoint(
            remaining_model_turns=max_model_turns,
            remaining_tool_calls=max(0, max_tool_calls - len(request.tool_results)),
            tool_calls=request.tool_calls,
            tool_results=request.tool_results,
            historical_cases=request.historical_cases,
        )

    pipeline = MiddlewareChain(middlewares)
    results = list(checkpoint.tool_results)
    calls = list(checkpoint.tool_calls)
    remaining_tool_calls = checkpoint.remaining_tool_calls
    seen_call_ids = {result.call_id for result in results}
    def deadline_exceeded() -> bool:
        """判断当前任务是否达到截止时间。"""
        return (
            deadline is not None
            and monotonic() >= deadline
        )

    def timeout_result() -> AgentLoopResult:
        """保留已经采集的证据并结束调查。"""
        return AgentLoopResult(
            status="timed_out",
            diagnosis=None,
            tool_results=tuple(results),
            tool_calls=tuple(calls),
        )
        
    request = replace(
        request,
        tools=registry.model_tools(),
        historical_cases=checkpoint.historical_cases,
    )
    
    for turns_left in reversed(range(checkpoint.remaining_model_turns)):
        # 每一轮都带上之前返回的所有工具结果。
        current_request = replace(
            request, 
            tool_results=tuple(results),
            tool_calls=tuple(calls),
        )
        # 模型调用前检查时间预算。
        if deadline_exceeded():
            return timeout_result()

        try:
            prepared_request = pipeline.prepare_model_request(current_request)
        except ContextBudgetExceeded:
            return AgentLoopResult(
                "budget_exhausted", None, tuple(results), tool_calls=tuple(calls),
            )
        if middlewares and deadline_exceeded():
            return timeout_result()

        try:
            decision = pipeline.decide(model, prepared_request)
        except ContextBudgetExceeded:
            return AgentLoopResult(
                "budget_exhausted", None, tuple(results), tool_calls=tuple(calls),
            )

        except (ModelTimeoutError, TimeoutError):
            # 保持原有未启用截止时间的调用行为。
            if deadline is None:
                raise

            return timeout_result()

        # 拒绝超过截止时间后返回的模型决策。
        if deadline_exceeded():
            return timeout_result()

        if isinstance(decision, FinalDiagnosis):
            return AgentLoopResult("completed", decision, tuple(results), tool_calls=tuple(calls))

        if decision.call_id in seen_call_ids:
            return AgentLoopResult("duplicate_call_id", None, tuple(results), tool_calls=tuple(calls))

        if remaining_tool_calls == 0:
            return AgentLoopResult("budget_exhausted", None, tuple(results), tool_calls=tuple(calls))

        if deadline_exceeded():
            return timeout_result()
        
        result = pipeline.execute_tool(registry, decision)
        calls.append(decision)
        results.append(result)
        seen_call_ids.add(decision.call_id)
        remaining_tool_calls -= 1
        if on_checkpoint is not None:
            on_checkpoint(
                AgentCheckpoint(
                    remaining_model_turns=turns_left,
                    remaining_tool_calls=remaining_tool_calls,
                    tool_calls=tuple(calls),
                    tool_results=tuple(results),
                    historical_cases=checkpoint.historical_cases,
                )
            )

        # 保存本轮工具结果后，检查是否超过时间预算。
        if deadline_exceeded():
            return timeout_result()

    return AgentLoopResult(
        "budget_exhausted",
        None,
        tuple(results),
        tool_calls=tuple(calls),
    )
