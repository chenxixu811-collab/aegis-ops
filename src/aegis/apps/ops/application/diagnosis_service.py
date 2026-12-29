"""F01/F03 与 F02 Agent 调查编排、检查点及模型证据处理。"""

from contextlib import ExitStack
from uuid import UUID, uuid4
from dataclasses import dataclass

from aegis.harness.model_client import HistoricalCaseContext, ModelClient, ModelRequest
from aegis.harness.observability import loop_scope
from aegis.harness.runtime import AgentCheckpoint, AgentLoopResult, run_agent_loop

from ..adapters.prometheus import PrometheusMetricsReader
from ..adapters.order_config import OrderConfigReader
from ..agent.policy import (
    approve_processing_config_proposal,
    approve_resume_proposal,
    verify_order_pool_diagnosis,
    verify_order_config_diagnosis,
)
from ..agent.tools import (
    build_incident_tool_registry, build_order_incident_tool_registry,
    register_task_processing_stats,build_order_config_tool_registry,
)
from ..domain import (
    Incident,
    MetricsBackend,
    RecoveryPlan,
    OrderPoolDiagnosis,
    OrderConfigDiagnosis,
)
from ..log_analysis.recent_log_reader import RecentLogReader
from ..metrics import (
    MetricsReader,
    OrderIncidentMetricsReader,
    OrderConfigMetricsReader,
)
from ..repository import (
    find_backlog_agent_checkpoint_with_backend, list_related_recovery_cases,
    save_backlog_agent_checkpoint, save_backlog_agent_run,
    save_order_agent_run,save_order_config_agent_run,
)
from .backlog_service import _build_backlog_recovery_plan
from .errors import AgentCheckpointNotFoundError, AgentMetricsUnavailableError, IncidentNotFoundError
from .incident_service import get_incident
from .skill_service import (
    _validate_backlog_skills,
    _validate_order_skill,
    _validate_order_config_skill,
)

@dataclass(frozen=True)
class OrderInvestigationResult:
    """记录 F02 Agent 调查及确定性证据验证结果。"""

    incident_id: UUID
    agent_run_id: UUID
    run: AgentLoopResult
    validated_skill_ids: tuple[str, ...]
    verified_diagnosis: OrderPoolDiagnosis | None

    @property
    def confirmed(self) -> bool:
        """判断连接池耗尽故障是否已被证据确认。"""
        return self.verified_diagnosis is not None

def run_backlog_agent(
    incident_id: UUID,
    model: ModelClient,
    metrics: MetricsReader,
    *,
    agent_run_id: UUID | None = None,
    metrics_backend: MetricsBackend = "direct",
) -> tuple[AgentLoopResult, RecoveryPlan | None]:
    """运行积压诊断 Agent，并在证据充分时保存待审批计划。"""
    incident = get_incident(incident_id)
    if incident is None:
        raise IncidentNotFoundError(str(incident_id))

    run_id = agent_run_id if agent_run_id is not None else uuid4()
    tool_budget = 2
    if metrics_backend == "direct" and isinstance(metrics, PrometheusMetricsReader):
        tool_budget = 3
        
    related_cases = list_related_recovery_cases(
        incident.affected_service,
        exclude_incident_id=incident.incident_id,
        limit=3,
    )
    
    historical_cases = tuple(
        HistoricalCaseContext(
            case_id=case.verification_id,
            incident_summary=case.incident_summary,
            diagnosis_summary=case.diagnosis_summary,
            action=case.action,
            plan_reason=case.plan_reason,
            pending_tasks_after=case.pending_tasks_after,
            verified_at=case.verified_at.isoformat(),
        )
        for case in related_cases
    )
        
    checkpoint = AgentCheckpoint(
        remaining_model_turns=4,
        remaining_tool_calls=tool_budget,
        tool_calls=(),
        tool_results=(),
        historical_cases=historical_cases,
    )
    save_backlog_agent_checkpoint(
        incident_id, run_id, checkpoint, metrics_backend=metrics_backend
    )
    return _run_backlog_with_backend(
        incident, run_id, model, metrics, checkpoint, metrics_backend
    )


def resume_backlog_agent(
    incident_id: UUID,
    agent_run_id: UUID,
    model: ModelClient,
    metrics: MetricsReader,
) -> tuple[AgentLoopResult, RecoveryPlan | None]:
    incident = get_incident(incident_id)
    if incident is None:
        raise IncidentNotFoundError(str(incident_id))

    stored = find_backlog_agent_checkpoint_with_backend(incident_id, agent_run_id)
    if stored is None:
        raise AgentCheckpointNotFoundError(str(agent_run_id))

    checkpoint, metrics_backend = stored
    return _run_backlog_with_backend(
        incident, agent_run_id, model, metrics, checkpoint, metrics_backend
    )


def _run_backlog_with_backend(
    incident: Incident,
    agent_run_id: UUID,
    model: ModelClient,
    metrics: MetricsReader,
    checkpoint: AgentCheckpoint,
    metrics_backend: MetricsBackend,
) -> tuple[AgentLoopResult, RecoveryPlan | None]:
    with ExitStack() as resources:
        if metrics_backend == "mcp":
            try:
                from ..mcp_integration.metrics_client import open_mcp_metrics_reader

                metrics = resources.enter_context(open_mcp_metrics_reader())
            except Exception as exc:
                raise AgentMetricsUnavailableError("MCP metrics session unavailable") from exc

        return _continue_backlog_agent(
            incident, agent_run_id, model, metrics, checkpoint, metrics_backend
        )


def run_order_agent_diagnosis(
    incident: Incident,
    model: ModelClient,
    metrics: OrderIncidentMetricsReader,
    log_reader: RecentLogReader,
    *,
    max_model_turns: int = 5,
    max_tool_calls: int = 4,
) -> tuple[AgentLoopResult, tuple[str, ...]]:
    """运行 F02 订单服务 Agent 的只读故障调查。"""

    # 1. 构建事故专用工具注册表。
    registry = build_order_incident_tool_registry(
        incident,
        metrics,
        log_reader=log_reader,
    )

    # 2. 验证当前工具是否满足 F02 Skill 的要求。
    validated_skill_ids = _validate_order_skill(
        incident,
        registry,
    )

    # 3. 构建初始模型请求。
    request = ModelRequest(
        incident_summary=incident.summary,
        affected_service=incident.affected_service,
        tools=(),
    )

    # 4. 执行 Agent 调查循环。
    with loop_scope(incident_id=str(incident.incident_id), role="order_pool_agent"):
        run = run_agent_loop(
            model,
            registry,
            request,
            max_model_turns=max_model_turns,
            max_tool_calls=max_tool_calls,
        )

    # 5. 返回调查结果与已校验的 Skill。
    return run, validated_skill_ids

def investigate_order_incident(
    incident_id: UUID,
    model: ModelClient,
    metrics: OrderIncidentMetricsReader,
    log_reader: RecentLogReader,
    *,
    max_model_turns: int = 5,
    max_tool_calls: int = 4,
) -> OrderInvestigationResult:
    """运行 F02 事故调查并验证模型诊断证据。"""

    # 1. 读取已登记的事故。
    incident = get_incident(incident_id)

    if incident is None:
        raise IncidentNotFoundError(str(incident_id))
    
    # 2. 为本次独立调查生成唯一运行编号。
    agent_run_id = uuid4()

    # 3. 运行只读 Agent 调查。
    with loop_scope(agent_run_id=str(agent_run_id)):
        run, skill_ids = run_order_agent_diagnosis(
            incident,
            model,
            metrics,
            log_reader,
            max_model_turns=max_model_turns,
            max_tool_calls=max_tool_calls,
        )

    # 4. 进行确定性证据校验。
    verified = verify_order_pool_diagnosis(
        incident,
        run,
    )

    # 5. 持久化 Agent 的完整调查轨迹。
    save_order_agent_run(
        incident_id,
        run,
        agent_run_id=agent_run_id,
        validated_skill_ids=skill_ids,
        verified_diagnosis=verified,
    )

    # 6. 返回调查结果与运行编号。
    return OrderInvestigationResult(
        incident_id=incident_id,
        agent_run_id=agent_run_id,
        run=run,
        validated_skill_ids=skill_ids,
        verified_diagnosis=verified,
    )

def _continue_backlog_agent(
    incident: Incident,
    agent_run_id: UUID,
    model: ModelClient,
    metrics: MetricsReader,
    checkpoint: AgentCheckpoint,
    metrics_backend: MetricsBackend,
) -> tuple[AgentLoopResult, RecoveryPlan | None]:
    registry = build_incident_tool_registry(incident, metrics)
    initial_tool_budget = (
        checkpoint.remaining_tool_calls + len(checkpoint.tool_results)
    )

    supports_f03 = metrics_backend == "direct" and initial_tool_budget >= 3
    if supports_f03 and isinstance(metrics, PrometheusMetricsReader):
        register_task_processing_stats(registry, incident, metrics)

    validated_skill_ids = _validate_backlog_skills(
        incident, registry, supports_f03=supports_f03
    )
    

    request = ModelRequest(
        incident_summary=incident.summary,
        affected_service=incident.affected_service,
        tools=(),
        historical_cases=checkpoint.historical_cases,
    )
    latest_checkpoint = checkpoint

    def save_progress(progress: AgentCheckpoint) -> None:
        nonlocal latest_checkpoint
        save_backlog_agent_checkpoint(
            incident.incident_id, agent_run_id, progress, metrics_backend=metrics_backend
        )
        latest_checkpoint = progress

    with loop_scope(incident_id=str(incident.incident_id), agent_run_id=str(agent_run_id), role="backlog_agent"):
        run = run_agent_loop(
            model,
            registry,
            request,
            checkpoint=checkpoint,
            on_checkpoint=save_progress,
        )
    backlog_diagnosis = approve_resume_proposal(incident, run)
    slowdown_diagnosis = approve_processing_config_proposal(incident, run)

    plan = None
    if backlog_diagnosis is not None:
        plan = _build_backlog_recovery_plan(backlog_diagnosis)
    elif slowdown_diagnosis is not None:
        plan = RecoveryPlan(
            plan_id=uuid4(),
            incident_id=incident.incident_id,
            affected_service=incident.affected_service,
            action="restore_worker_processing_config",
            reason=(
                f"{slowdown_diagnosis.pending_tasks} pending tasks, "
                f"{slowdown_diagnosis.completion_rate_tasks_per_second:.3f} tasks/s, "
                f"{slowdown_diagnosis.mean_duration_seconds * 1000:.1f} ms mean processing time"
            ),
        )

    save_backlog_agent_run(
        incident.incident_id,
        run,
        agent_run_id=agent_run_id,
        checkpoint=latest_checkpoint,
        plan=plan,
        validated_skill_ids=validated_skill_ids,
    )
    return run, plan


def run_order_config_agent_diagnosis(
    incident: Incident,
    model: ModelClient,
    metrics: OrderConfigMetricsReader,
    config_reader: OrderConfigReader,
    log_reader: RecentLogReader,
    *,
    max_model_turns: int = 5,
    max_tool_calls: int = 4,
) -> tuple[AgentLoopResult, tuple[str, ...]]:
    """执行 F04 配置故障的只读 Agent 调查。"""

    # 1. 构建 F04 专用工具集合。
    registry = build_order_config_tool_registry(
        incident,
        metrics,
        config_reader,
        log_reader=log_reader,
    )

    # 2. 校验 Skill 及工具权限。
    validated_skill_ids = (
        _validate_order_config_skill(
            incident,
            registry,
        )
    )

    # 3. 构建初始模型请求。
    request = ModelRequest(
        incident_summary=incident.summary,
        affected_service=incident.affected_service,
        tools=(),
    )

    # 4. 使用通用 Harness 执行调查循环。
    with loop_scope(incident_id=str(incident.incident_id), role="order_config_agent"):
        run = run_agent_loop(
            model,
            registry,
            request,
            max_model_turns=max_model_turns,
            max_tool_calls=max_tool_calls,
        )

    # 5. 返回完整执行轨迹及 Skill 校验结果。
    return run, validated_skill_ids


@dataclass(frozen=True)
class OrderConfigInvestigationResult:
    """F04 Agent 调查结果及验证状态。"""

    incident_id: UUID
    agent_run_id: UUID
    run: AgentLoopResult

    validated_skill_ids: tuple[str, ...]

    verified_diagnosis: OrderConfigDiagnosis | None

    @property
    def confirmed(self) -> bool:
        return self.verified_diagnosis is not None
    
def investigate_order_config_incident(
    incident_id: UUID,
    model: ModelClient,
    metrics: OrderConfigMetricsReader,
    config_reader: OrderConfigReader,
    log_reader: RecentLogReader,
    *,
    max_model_turns: int = 5,
    max_tool_calls: int = 4,
) -> OrderConfigInvestigationResult:
    """执行 F04 调查、证据校验及 Trace 持久化。"""

    # 1. 查询已登记的事故。
    incident = get_incident(incident_id)

    if incident is None:
        raise IncidentNotFoundError(
            str(incident_id)
        )

    # 2. 生成本次调查的唯一运行编号。
    agent_run_id = uuid4()

    # 3. 运行 F04 Agent。
    with loop_scope(agent_run_id=str(agent_run_id)):
        run, skill_ids = run_order_config_agent_diagnosis(
            incident,
            model,
            metrics,
            config_reader,
            log_reader,
            max_model_turns=max_model_turns,
            max_tool_calls=max_tool_calls,
        )

    # 4. 对模型诊断进行确定性证据校验。
    verified = verify_order_config_diagnosis(
        incident,
        run,
    )

    # 5. 将调查记录持久化至 SQLite。
    save_order_config_agent_run(
        incident_id,
        run,
        agent_run_id=agent_run_id,
        validated_skill_ids=skill_ids,
        verified_diagnosis=verified,
    )

    # 6. 返回本次调查结果。
    return OrderConfigInvestigationResult(
        incident_id=incident_id,
        agent_run_id=agent_run_id,
        run=run,
        validated_skill_ids=skill_ids,
        verified_diagnosis=verified,
    )
    
