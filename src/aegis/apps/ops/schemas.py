from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field
from aegis.harness.model_client import (
    ToolCall,
    ToolResult,
)

from aegis.harness.memory import MemoryEntry
from aegis.harness.state import RunStatus

from aegis.harness.multi_agent.evidence import EvidenceIssue
from .agent.policy import F04PolicyReport

from typing import Literal

from .domain import (
    Evidence, MetricsBackend, ConnectionPoolSnapshot, OrderRequestWindow,
    ConnectionPoolWaitWindow,
    OrderConfigDiagnosis,
    OrderConfigWindow,
)

from .domain.investigation import InvestigationStatus
from .domain.routing import IncidentRoute

from aegis.harness.multi_agent.contracts import (
    SubAgentSpec,
    SubAgentTask,
)


class CreateIncidentRequest(BaseModel):
    affected_service: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    
    
class IncidentResponse(BaseModel):
    incident_id: UUID
    affected_service: str
    summary: str
    status: str
    

# API 返回的数据格式，额外带上调用方提交的事故编号。
class BacklogEvidenceResponse(BaseModel):
    """积压证据接口返回给调用方的数据格式。"""
    incident_id: UUID
    run_id: UUID
    evidence_id: UUID
    source: str
    summary: str
    collected_at: datetime

    @classmethod
    def from_evidence(
        cls, incident_id: UUID, evidence: Evidence
    ) -> "BacklogEvidenceResponse":
        return cls(
            incident_id=incident_id,
            run_id=evidence.run_id,
            evidence_id=evidence.evidence_id,
            source=evidence.source,
            summary=evidence.summary,
            collected_at=evidence.collected_at,
        )


class BacklogDiagnosisResponse(BaseModel):
    """返回两项监控读数和基于它们生成的恢复建议。"""

    incident_id: UUID
    affected_service: str
    pending_tasks: int
    consumption_paused: bool
    recommend_resume: bool
    
class RecoveryPlanResponse(BaseModel):
    """将待审批计划返回给调用方。"""

    plan_id: UUID
    incident_id: UUID
    affected_service: str
    action: str
    reason: str
    status: str
    
class AgentDiagnosisResponse(BaseModel):
    summary: str
    evidence_call_ids: tuple[str, ...]
    suggested_action: str | None


class BacklogAgentResponse(BaseModel):
    incident_id: UUID
    agent_run_id: UUID
    status: Literal["completed", "budget_exhausted", "duplicate_call_id"]
    diagnosis: AgentDiagnosisResponse | None
    plan: RecoveryPlanResponse | None


class BacklogAgentTraceResponse(BaseModel):
    incident_id: UUID
    agent_run_id: UUID
    plan_id: UUID | None
    metrics_backend: MetricsBackend
    validated_skill_ids: list[str] | None
    historical_cases: list[MemoryEntry] | None
    status: Literal["in_progress", "completed", "budget_exhausted", "duplicate_call_id"]
    recorded_at: datetime | None
    diagnosis: AgentDiagnosisResponse | None
    tool_calls: list[ToolCall]
    tool_results: list[ToolResult]
    remaining_model_turns: int | None
    remaining_tool_calls: int | None
    
class RecoveryVerificationResponse(BaseModel):
    plan_id: UUID
    affected_service: str
    pending_tasks: int
    consumption_paused: bool
    outcome: str
    checked_at: datetime
    
class RunResponse(BaseModel):
    """返回一次 Harness 运行的状态、时间和错误。"""

    run_id: UUID
    operation: str
    status: RunStatus
    started_at: datetime
    finished_at: datetime | None
    error: str | None
    
    
class RecoveryPlanWithRunResponse(BaseModel):
    plan: RecoveryPlanResponse
    run: RunResponse | None
    verifications: list[RecoveryVerificationResponse]

class RecoveryPlanEventResponse(BaseModel):
    plan_id: UUID
    event_type: str
    occurred_at: datetime

class IncidentOverviewResponse(BaseModel):
    incident: IncidentResponse
    evidence: list[BacklogEvidenceResponse]
    recovery_plans: list[RecoveryPlanWithRunResponse]
    plan_events: list[RecoveryPlanEventResponse]
    
class BacklogWorkflowProgressResponse(BaseModel):
    workflow_run_id: UUID
    run_status: RunStatus
    plan_id: UUID | None
    plan_status: str | None


class BacklogWorkflowResponse(BaseModel):
    workflow_run_id: UUID
    evidence: BacklogEvidenceResponse
    diagnosis: BacklogDiagnosisResponse
    plan: RecoveryPlanResponse | None
    
    
class OrderPoolDiagnosisResponse(BaseModel):
    """通过确定性证据验证的连接池故障诊断。"""

    incident_id: UUID
    affected_service: str
    capacity: int
    reserved_slots: int
    pool_exhausted_count: int
    timeout_count: int
    mean_timeout_wait_seconds: float
    log_exhausted_count: int
    evidence_call_ids: tuple[str, ...]
    verified_at: datetime


class OrderAgentTraceResponse(BaseModel):
    """F02 Agent 完整调查轨迹。"""

    incident_id: UUID
    agent_run_id: UUID

    status: Literal[
        "completed",
        "budget_exhausted",
        "duplicate_call_id",
    ]

    confirmed: bool
    recorded_at: datetime

    diagnosis: AgentDiagnosisResponse | None
    verified_diagnosis: OrderPoolDiagnosisResponse | None

    tool_calls: list[ToolCall]
    tool_results: list[ToolResult]

    validated_skill_ids: list[str]


class OrderRecoveryVerificationResponse(BaseModel):
    plan_id: UUID
    affected_service: str
    outcome: Literal["waiting_for_samples", "not_recovered", "recovered"]
    checked_at: datetime
    pool: ConnectionPoolSnapshot
    requests: OrderRequestWindow
    wait: ConnectionPoolWaitWindow
    
class OrderConfigAgentTraceResponse(BaseModel):
    """F04 Agent 调查轨迹响应。"""

    incident_id: UUID
    agent_run_id: UUID

    status: Literal[
        "completed",
        "budget_exhausted",
        "duplicate_call_id",
    ]

    confirmed: bool
    recorded_at: datetime

    diagnosis: AgentDiagnosisResponse | None
    verified_diagnosis: OrderConfigDiagnosis | None

    tool_calls: list[ToolCall]
    tool_results: list[ToolResult]

    validated_skill_ids: list[str]


class OrderConfigRecoveryVerificationResponse(BaseModel):
    """F04 配置回滚恢复验证响应。"""

    plan_id: UUID
    execution_run_id: UUID
    affected_service: str

    outcome: Literal[
        "waiting_for_samples",
        "not_recovered",
        "recovered",
    ]

    checked_at: datetime

    expected_version: int
    observed_version: int
    history_matches: bool

    config: OrderConfigWindow
    pool: ConnectionPoolSnapshot

    log_started_at: datetime
    log_ended_at: datetime

    dispatch_success_count: int
    request_failure_count: int
    
class AgentLoopTraceResponse(BaseModel):
    """Agent Runtime 的调查轨迹。"""

    status: Literal[
        "completed",
        "budget_exhausted",
        "duplicate_call_id",
        "timed_out",
    ]

    diagnosis: AgentDiagnosisResponse | None

    tool_calls: list[ToolCall]
    tool_results: list[ToolResult]


class SubAgentRunTraceResponse(BaseModel):
    """单个子 Agent 的独立运行记录。"""

    agent_run_id: UUID

    task: SubAgentTask
    spec: SubAgentSpec

    started_at: datetime
    finished_at: datetime
    elapsed_seconds: float

    result: AgentLoopTraceResponse


class SubAgentOutcomeResponse(BaseModel):
    """一次子 Agent 调度结果。"""

    task: SubAgentTask
    spec: SubAgentSpec

    run: SubAgentRunTraceResponse | None
    error: str | None

    completed: bool


class CoordinatorTraceResponse(BaseModel):
    """Coordinator 父级运行记录。"""

    coordinator_run_id: UUID
    incident_id: UUID

    started_at: datetime
    finished_at: datetime

    outcomes: list[SubAgentOutcomeResponse]
    execution_mode: Literal["sequential", "parallel"] = "sequential"
    worker_count: int = 1


class F04MultiAgentTraceResponse(BaseModel):
    """F04 Multi-Agent 完整调查响应。"""

    coordinator_run_id: UUID
    incident_id: UUID

    status: Literal[
        "completed",
        "partial",
        "failed",
    ]

    confirmed: bool
    elapsed_seconds: float
    recorded_at: datetime

    validated_skill_ids: list[str]

    coordinator: CoordinatorTraceResponse

    merged_run: AgentLoopTraceResponse | None

    verified_diagnosis: OrderConfigDiagnosis | None
    
    # Harness 层证据聚合失败原因。
    merge_issue: EvidenceIssue | None = None

    # Ops 应用层确定性业务验证报告。
    policy_report: F04PolicyReport | None = None
    
    
class RoutedInvestigationResponse(BaseModel):
    """统一事故调查接口的响应模型。"""

    investigation_id: UUID
    incident_id: UUID

    route: IncidentRoute

    status: InvestigationStatus
    dispatched: bool

    run_id: UUID | None = None
    confirmed: bool | None = None

    recovery_plan_id: UUID | None = None

    failure_type: str | None = None
    finished_at: datetime | None = None