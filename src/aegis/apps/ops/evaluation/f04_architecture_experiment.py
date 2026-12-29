"""F04 Single-Agent 与 Multi-Agent 对照实验。"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from time import perf_counter
from typing import Literal
from unittest.mock import patch

from aegis.harness.model_client import ModelClient
from aegis.harness.multi_agent.contracts import ExecutionMode

from ..agent import policy

from ..agent.model_factory import (
    create_order_config_model_client,
    create_order_config_sub_agent_model,
)

from ..application.diagnosis_service import (
    run_order_config_agent_diagnosis,
)

from .f04_replay import (
    F04ReplayCase,
    build_f04_replay_cases,
    build_f04_replay_readers,
)

from .f04_memory_experiment import (
    CountingModelClient,
    evaluate_f04_memory_case,
)

AgentArchitecture = Literal[
    "single_agent",
    "multi_agent",
]


@dataclass(frozen=True)
class ArchitectureExperimentResult:
    """记录一种 Agent 架构的实验结果。"""

    case_id: str
    architecture: AgentArchitecture

    expected_confirmed: bool
    confirmed: bool

    status: str

    model_calls: int
    tool_reads: int

    cited_evidence_count: int

    elapsed_seconds: float

    policy_reason: str | None
    merge_issue: str | None

    error_types: tuple[str, ...]

    passed: bool

def evaluate_f04_single_agent(
    case: F04ReplayCase,
    *,
    model_factory: Callable[
        [], ModelClient
    ] = create_order_config_model_client,
) -> ArchitectureExperimentResult:
    """Run single-agent diagnosis on a fixed evidence replay."""

    metrics, config_reader, log_reader = (
        build_f04_replay_readers(case)
    )

    model = None
    run = None
    policy_report = None

    status = "failed"
    error_types: tuple[str, ...] = ()

    started = perf_counter()

    try:
        model = CountingModelClient(
            model_factory()
        )

        run, _ = run_order_config_agent_diagnosis(
            case.incident,
            model,
            metrics,
            config_reader,
            log_reader,
            max_model_turns=6,
            max_tool_calls=4,
        )

        status = run.status

        # Freeze only the offline evidence verification clock.
        with patch.object(
            policy,
            "datetime",
            wraps=datetime,
        ) as clock:
            clock.now.return_value = case.snapshot_at

            policy_report = (
                policy.audit_order_config_diagnosis(
                    case.incident,
                    run,
                )
            )

    except Exception as exc:
        status = "failed"
        error_types = (type(exc).__name__,)

    elapsed = perf_counter() - started

    confirmed = (
        policy_report is not None
        and policy_report.verified_diagnosis is not None
    )

    policy_reason = (
        policy_report.reason
        if policy_report is not None
        else None
    )

    cited_evidence_count = 0

    if run is not None and run.diagnosis is not None:
        successful_ids = {
            result.call_id
            for result in run.tool_results
            if result.error is None
        }

        cited_evidence_count = len(
            successful_ids.intersection(
                run.diagnosis.evidence_call_ids
            )
        )

    passed = (
        status == "completed"
        and policy_report is not None
        and confirmed == case.expected_confirmed
        and policy_reason == (
            None
            if case.expected_confirmed
            else "configuration_not_faulty"
        )
    )

    return ArchitectureExperimentResult(
        case_id=case.case_id,
        architecture="single_agent",
        expected_confirmed=case.expected_confirmed,
        confirmed=confirmed,
        status=status,
        model_calls=model.call_count if model is not None else 0,
        tool_reads=(
            metrics.get_order_config_window.call_count
            + metrics.get_connection_pool_snapshot.call_count
            + config_reader.read_order_config_history.call_count
            + log_reader.analyze_service_logs.call_count
        ),
        cited_evidence_count=cited_evidence_count,
        elapsed_seconds=elapsed,
        policy_reason=policy_reason,
        merge_issue=None,
        error_types=error_types,
        passed=passed,
    )


def evaluate_f04_multi_agent(
    case: F04ReplayCase,
    *,
    model_factory: Callable[
        [str], ModelClient
    ] = create_order_config_sub_agent_model,
    execution_mode: ExecutionMode = "sequential",
) -> ArchitectureExperimentResult:
    """Run the existing multi-agent evaluation with memory disabled."""

    result = evaluate_f04_memory_case(
        case,
        memory_enabled=False,
        model_factory=model_factory,
        execution_mode=execution_mode,
    )

    return ArchitectureExperimentResult(
        case_id=result.case_id,
        architecture="multi_agent",
        expected_confirmed=result.expected_confirmed,
        confirmed=result.confirmed,
        status=result.status,
        model_calls=result.model_calls,
        tool_reads=result.tool_reads,
        cited_evidence_count=result.cited_evidence_count,
        elapsed_seconds=result.elapsed_seconds,
        policy_reason=result.policy_reason,
        merge_issue=result.merge_issue,
        error_types=result.error_types,
        passed=result.passed,
    )


def run_f04_architecture_experiment(
    *,
    single_model_factory: Callable[
        [], ModelClient
    ] = create_order_config_model_client,
    multi_model_factory: Callable[
        [str], ModelClient
    ] = create_order_config_sub_agent_model,
) -> tuple[ArchitectureExperimentResult, ...]:
    """Compare both architectures on the same cases."""

    results = []

    for index, case in enumerate(build_f04_replay_cases()):
        architectures = (
            ("single_agent", "multi_agent")
            if index % 2 == 0
            else ("multi_agent", "single_agent")
        )

        for architecture in architectures:
            if architecture == "single_agent":
                result = evaluate_f04_single_agent(
                    case,
                    model_factory=single_model_factory,
                )
            else:
                result = evaluate_f04_multi_agent(
                    case,
                    model_factory=multi_model_factory,
                )

            results.append(result)

    return tuple(results)
