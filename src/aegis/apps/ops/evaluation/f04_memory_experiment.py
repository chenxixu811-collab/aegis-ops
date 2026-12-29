"""F04 Memory ON/OFF 配对对照实验。"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from time import perf_counter
from threading import Lock
from aegis.harness.multi_agent.contracts import ExecutionMode
from unittest.mock import Mock, patch

from aegis.harness.model_client import (
    ModelClient,
    ModelRequest,
    ToolCall,
    FinalDiagnosis,
)

from ..agent import policy

from ..agent.model_factory import (
    create_order_config_sub_agent_model,
)

from ..agent.multi_agent.coordinator import (
    run_f04_multi_agent,
)

from ..agent.multi_agent.verification import (
    verify_f04_multi_agent,
)

from .f04_replay import (
    F04ReplayCase,
    build_f04_replay_cases,
    build_f04_replay_readers,
)

@dataclass(frozen=True)
class MemoryExperimentResult:
    """记录一次 Memory 对照实验。"""

    case_id: str

    memory_enabled: bool
    memory_count: int

    expected_confirmed: bool
    confirmed: bool

    status: str

    model_calls: int
    tool_reads: int

    elapsed_seconds: float

    policy_reason: str | None
    merge_issue: str | None

    passed: bool
    cited_evidence_count: int = 0
    error_types: tuple[str, ...] = ()
    
class CountingModelClient:
    """对已有模型客户端进行调用次数统计。"""

    def __init__(
        self,
        model: ModelClient,
    ) -> None:
        self.model = model
        self.call_count = 0

    def decide(
        self,
        request: ModelRequest,
    ) -> ToolCall | FinalDiagnosis:

        self.call_count += 1

        return self.model.decide(request)
    
def evaluate_f04_memory_case(
    case: F04ReplayCase,
    *,
    memory_enabled: bool,
    model_factory: Callable[
        [str], ModelClient
    ] = create_order_config_sub_agent_model,
    execution_mode: ExecutionMode = "sequential",
) -> MemoryExperimentResult:
    """执行指定 Memory 配置下的 F04 调查。"""

    metrics, config_reader, log_reader = (
        build_f04_replay_readers(case)
    )

    historical_cases = (
        case.historical_cases
        if memory_enabled
        else ()
    )

    models: list[CountingModelClient] = []
    model_lock = Lock()

    def counted_factory(
        role: str,
    ) -> CountingModelClient:

        model = CountingModelClient(
            model_factory(role)
        )

        with model_lock:
            models.append(model)

        return model

    started = perf_counter()

    coordinator = run_f04_multi_agent(
        case.incident,
        metrics,
        config_reader,
        log_reader,
        model_factory=counted_factory,
        historical_cases=historical_cases,
        execution_mode=execution_mode,
    )

    # 固定离线证据回放的验证时钟。
    # 只在当前实验的验证阶段生效。
    with patch.object(
        policy,
        "datetime",
        wraps=datetime,
    ) as clock:

        clock.now.return_value = (
            case.snapshot_at
        )

        verification = verify_f04_multi_agent(
            case.incident,
            coordinator,
        )

    elapsed = perf_counter() - started

    policy_reason = (
        verification.policy_report.reason
        if verification.policy_report is not None
        else None
    )

    merge_issue = (
        verification.merge_issue.code
        if verification.merge_issue is not None
        else None
    )

    # 失败、超时或证据不足不视为正确的否定诊断。
    passed = (
        coordinator.status == "completed"
        and verification.merged_run is not None
        and verification.policy_report is not None
        and verification.confirmed
        == case.expected_confirmed
        and policy_reason == (
            None
            if case.expected_confirmed
            else "configuration_not_faulty"
        )
    )

    return MemoryExperimentResult(
        case_id=case.case_id,

        memory_enabled=memory_enabled,
        memory_count=len(historical_cases),

        expected_confirmed=(
            case.expected_confirmed
        ),

        confirmed=verification.confirmed,

        status=coordinator.status,

        model_calls=sum(
            model.call_count
            for model in models
        ),

        tool_reads=(
            metrics.get_order_config_window.call_count
            + metrics.get_connection_pool_snapshot.call_count
            + config_reader.read_order_config_history.call_count
            + log_reader.analyze_service_logs.call_count
        ),

        elapsed_seconds=elapsed,

        policy_reason=policy_reason,
        merge_issue=merge_issue,

        passed=passed,
        
        cited_evidence_count=(
            len(
                verification.merged_run
                .diagnosis.evidence_call_ids
            )
            if (
                verification.merged_run is not None
                and verification.merged_run.diagnosis
                is not None
            )
            else 0
        ),

        error_types=tuple(
            outcome.error
            for outcome in coordinator.outcomes
            if outcome.error is not None
        ),
    )
    
def run_f04_memory_experiment(
    *,
    model_factory: Callable[
        [str], ModelClient
    ] = create_order_config_sub_agent_model,
) -> tuple[MemoryExperimentResult, ...]:
    """在相同证据上执行 Memory 开关对照。"""

    results = []

    for index, case in enumerate(
        build_f04_replay_cases()
    ):
        # 交替执行顺序，减少固定顺序的影响。
        modes = (
            (False, True)
            if index % 2 == 0
            else (True, False)
        )

        for enabled in modes:
            results.append(
                evaluate_f04_memory_case(
                    case,
                    memory_enabled=enabled,
                    model_factory=model_factory,
                )
            )

    return tuple(results)