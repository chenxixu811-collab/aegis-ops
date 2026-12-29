from urllib.error import URLError
from collections.abc import Callable
from functools import partial
from uuid import UUID, uuid4
from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, HTTPException, Query, Response, status
from prometheus_client import CONTENT_TYPE_LATEST
from aegis.harness.observability import prometheus_payload, recent_loop_reports
from dataclasses import asdict, dataclass
from pathlib import Path

from aegis.harness.sandbox.docker_runner import DockerSandboxRunner

from .log_analysis.recent_log_reader import RecentLogReader

from .application.investigation_service import (
    RoutedInvestigationFailedError,
    investigate_incident,
)

from .application.recovery_service import (
    propose_routed_recovery,
)

from .application.errors import (
    InvestigationNotFoundError,
)

from aegis.harness.tools import ToolRegistry
from aegis.harness.runtime import AgentLoopResult
from aegis.harness.model_client import (
    ModelClient,
    ModelInsufficientBalanceError,
    ModelUnavailableError,
)
from .domain import MetricsBackend, RecoveryPlan
from .domain.recovery import ORDER_CONFIG_RECOVERY_ACTION
from .log_analysis.log_reader import LogAnalysisError
from .agent.model_factory import (
    create_inventory_model_client,
    create_order_model_client,
    create_order_config_model_client,
    create_order_config_sub_agent_model,
)
from .repository import (
    AgentCheckpointConflictError,
    find_backlog_agent_trace,
    find_backlog_workflow_progress,
    find_recovery_run,
    find_run,
    init_db,
    find_order_agent_trace,
    list_order_recovery_verifications,
    find_order_config_agent_trace,
    find_recovery_plan,
    list_order_config_recovery_verifications,
    find_f04_multi_agent_trace,
    find_routed_investigation,
)
from .service import (
    AgentCheckpointNotFoundError,
    AgentMetricsUnavailableError,
    create_incident,
    get_incident,
    IncidentNotFoundError, 
    collect_incident_backlog, 
    diagnose_backlog,
    propose_backlog_recovery,
    RecoveryNotNeededError,
    RecoveryPlanNotFoundError,
    RecoveryPlanNotPendingError,
    approve_recovery_plan,
    propose_order_recovery,
    RecoveryPlanNotExecutableError,
    RecoveryExecutionUnknownError,
    execute_recovery_plan,
    RecoveryPlanNotVerifiableError,
    verify_recovery_plan,
    verify_order_recovery_plan,
    get_incident_evidence,
    get_incident_overview,
    run_backlog_workflow,
    run_backlog_agent,
    resume_backlog_agent,
    AgentSkillConfigurationError,
    investigate_order_incident,
    investigate_order_config_incident,
    propose_order_config_recovery,
    verify_order_config_recovery_plan,
    investigate_f04_multi_agent,
    propose_order_config_multi_agent_recovery,
    )
from .adapters.prometheus import PrometheusMetricsReader
from .adapters.inventory_worker import InventoryWorkerClient
from .adapters.order_api import OrderApiClient
from .adapters.order_config import OrderConfigReader

from .schemas import (
    BacklogDiagnosisResponse,
    BacklogEvidenceResponse,
    CreateIncidentRequest,
    IncidentResponse,
    RecoveryPlanResponse,
    RecoveryVerificationResponse,
    RunResponse,
    IncidentOverviewResponse,
    RecoveryPlanWithRunResponse,
    RecoveryPlanEventResponse,
    BacklogWorkflowProgressResponse,
    BacklogWorkflowResponse,
    AgentDiagnosisResponse,
    BacklogAgentResponse,
    BacklogAgentTraceResponse,
    OrderAgentTraceResponse,
    OrderRecoveryVerificationResponse,
    OrderConfigAgentTraceResponse,
    OrderConfigRecoveryVerificationResponse,
    F04MultiAgentTraceResponse,
    RoutedInvestigationResponse,
)




@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


INCIDENT_WORKFLOW_TAG = "事故处理主流程"
DIAGNOSTICS_TAG = "独立查询与调试"

app = FastAPI(
    title="Aegis Ops",
    lifespan=lifespan,
    openapi_tags=[
        {"name": INCIDENT_WORKFLOW_TAG},
        {"name": DIAGNOSTICS_TAG},
    ],
)

# 读取器负责向 Prometheus 查询，路由把它交给业务函数使用。
metrics_reader = PrometheusMetricsReader("http://127.0.0.1:9090")
tools = ToolRegistry()
tools.register("read_pending_tasks", metrics_reader.get_pending_tasks)
# 配置 Worker 地址
worker_client = InventoryWorkerClient("http://127.0.0.1:8001")
order_client = OrderApiClient("http://127.0.0.1:8002")
@app.get("/metrics", include_in_schema=False)
def read_harness_metrics() -> Response:
    return Response(
        content=prometheus_payload(),
        headers={"Content-Type": CONTENT_TYPE_LATEST},
    )


@app.get("/observability/runs", tags=[DIAGNOSTICS_TAG])
def read_runtime_observations(
    limit: int = Query(default=20, ge=1, le=100),
) -> list[dict]:
    """Recent loop segments; no fresh model call or database mutation."""
    return recent_loop_reports(limit)


@app.post(
    "/incidents",
    tags=[INCIDENT_WORKFLOW_TAG],
    summary="登记事故",
    response_model=IncidentResponse,
    status_code=status.HTTP_201_CREATED,
)
def register_incident(request: CreateIncidentRequest) -> IncidentResponse:
    incident = create_incident(
        affected_service=request.affected_service,
        summary=request.summary,
    )   
    
    return IncidentResponse(
        incident_id=incident.incident_id,
        affected_service=incident.affected_service,
        summary=incident.summary,
        status=incident.status,
    )


@app.post(
    "/incidents/{incident_id}/workflows/backlog",
    tags=[INCIDENT_WORKFLOW_TAG],
    summary="采集证据、诊断并按需生成计划",
    response_model=BacklogWorkflowResponse,
)
def start_backlog_workflow(incident_id: UUID) -> BacklogWorkflowResponse:
    try:
        workflow_run, evidence, diagnosis, plan = run_backlog_workflow(
            incident_id, tools, metrics_reader
        )
    except IncidentNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Incident not found") from exc
    except (LookupError, URLError, TimeoutError, ValueError) as exc:
        raise HTTPException(
            status_code=503,
            detail="Backlog workflow metrics are unavailable",
        ) from exc

    return BacklogWorkflowResponse(
        workflow_run_id=workflow_run.run_id,
        evidence=BacklogEvidenceResponse.from_evidence(incident_id, evidence),
        diagnosis=BacklogDiagnosisResponse.model_validate(
            diagnosis, from_attributes=True
        ),
        plan=(
            RecoveryPlanResponse.model_validate(plan, from_attributes=True)
            if plan is not None
            else None
        ),
    )

def get_backlog_model_client() -> ModelClient:
    return create_inventory_model_client()

def get_order_model_client() -> ModelClient:
    """构建 F02 订单服务诊断模型。"""
    return create_order_model_client()


def get_order_config_model_client() -> ModelClient:
    """创建 F04 只读调查模型。"""

    return create_order_config_model_client()


def get_f04_multi_agent_model_factory() -> Callable[
    [str], ModelClient
]:
    """提供 F04 子 Agent 模型客户端工厂。"""

    return create_order_config_sub_agent_model


def get_order_config_reader() -> OrderConfigReader:
    """创建订单配置历史读取适配器。"""

    return OrderConfigReader(
        "http://127.0.0.1:8002"
    )
    

def get_order_log_reader() -> RecentLogReader:
    """构建 F02 真实日志读取器及 Docker Sandbox。"""

    project_root = Path(__file__).resolve().parents[4]

    analyzer_root = (
        project_root
        / "src"
        / "aegis"
        / "apps"
        / "ops"
        / "log_analysis"
    )

    snapshot_root = (
        project_root / "data" / "log_snapshots"
    )

    try:
        snapshot_root.mkdir(parents=True, exist_ok=True)

        runner = DockerSandboxRunner(
            analyzer_root=analyzer_root,
            input_root=snapshot_root,
        )

        return RecentLogReader(
            project_root=project_root,
            runner=runner,
        )

    except (OSError, ValueError) as exc:
        raise HTTPException(
            status_code=503,
            detail="Order log reader is unavailable",
        ) from exc

@dataclass(frozen=True)
class InvestigationFactories:
    """统一调查所需的延迟资源工厂。"""

    backlog_model_factory: Callable[[], ModelClient]
    order_model_factory: Callable[[], ModelClient]

    f04_model_factory: Callable[[str], ModelClient]

    config_reader_factory: Callable[[], OrderConfigReader]
    log_reader_factory: Callable[[], RecentLogReader]


def get_investigation_factories() -> InvestigationFactories:
    """提供工厂函数，不提前初始化调查资源。"""

    return InvestigationFactories(
        backlog_model_factory=get_backlog_model_client,
        order_model_factory=get_order_model_client,
        f04_model_factory=(
            lambda role: get_f04_multi_agent_model_factory()(role)
        ),
        config_reader_factory=get_order_config_reader,
        log_reader_factory=get_order_log_reader,
    )

@app.post(
    "/incidents/{incident_id}/workflows/backlog-agent",
    tags=[INCIDENT_WORKFLOW_TAG],
    summary="运行积压诊断 Agent",
    response_model=BacklogAgentResponse,
)
def start_backlog_agent(
    incident_id: UUID,
    agent_run_id: UUID | None = None,
    model: ModelClient = Depends(get_backlog_model_client),
    metrics_backend: MetricsBackend = "direct",
) -> BacklogAgentResponse:
    run_id = agent_run_id if agent_run_id is not None else uuid4()
    return _backlog_agent_response(
        incident_id,
        run_id,
        partial(
            run_backlog_agent, incident_id, model, metrics_reader,
            agent_run_id=run_id, metrics_backend=metrics_backend,
        ),
    )


@app.post(
    "/incidents/{incident_id}/workflows/backlog-agent/{agent_run_id}/resume",
    tags=[INCIDENT_WORKFLOW_TAG],
    summary="从检查点继续积压诊断",
    response_model=BacklogAgentResponse,
)
def resume_backlog_agent_route(
    incident_id: UUID,
    agent_run_id: UUID,
    model: ModelClient = Depends(get_backlog_model_client),
) -> BacklogAgentResponse:
    return _backlog_agent_response(
        incident_id,
        agent_run_id,
        partial(resume_backlog_agent, incident_id, agent_run_id, model, metrics_reader),
    )


@app.get(
    "/incidents/{incident_id}/workflows/backlog-agent/{agent_run_id}",
    tags=[DIAGNOSTICS_TAG],
    summary="回查积压诊断轨迹或中间检查点",
    response_model=BacklogAgentTraceResponse,
)
def read_backlog_agent_trace(
    incident_id: UUID, agent_run_id: UUID
) -> BacklogAgentTraceResponse:
    trace = find_backlog_agent_trace(incident_id, agent_run_id)
    if trace is None:
        raise HTTPException(status_code=404, detail="Agent run not found for this incident")
    return BacklogAgentTraceResponse.model_validate(trace)


def _backlog_agent_response(
    incident_id: UUID,
    agent_run_id: UUID,
    task: Callable[[], tuple[AgentLoopResult, RecoveryPlan | None]],
) -> BacklogAgentResponse:
    try:
        run, plan = task()
    except IncidentNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Incident not found") from exc
    except AgentCheckpointNotFoundError as exc:
        raise HTTPException(
            status_code=404, detail="No resumable checkpoint for this incident and run"
        ) from exc
    except AgentCheckpointConflictError as exc:
        raise HTTPException(
            status_code=409, detail="Agent run already exists or its checkpoint changed"
        ) from exc
    except AgentMetricsUnavailableError as exc:
        raise HTTPException(
            status_code=503,
            detail="MCP metrics session unavailable",
            headers={"X-Agent-Run-Id": str(agent_run_id)},
        ) from exc
    except ModelInsufficientBalanceError as exc:
        raise HTTPException(
            status_code=503,
            detail="Backlog diagnosis model account has insufficient balance",
        ) from exc
    except ModelUnavailableError as exc:
        raise HTTPException(
            status_code=503,
            detail="Backlog diagnosis model is temporarily unavailable",
        ) from exc
    except AgentSkillConfigurationError as exc:
        raise HTTPException(
            status_code=503,
            detail=str(exc),
            headers={"X-Agent-Run-Id": str(agent_run_id)},
        ) from exc

    return BacklogAgentResponse(
        incident_id=incident_id,
        agent_run_id=agent_run_id,
        status=run.status,
        diagnosis=(
            AgentDiagnosisResponse.model_validate(run.diagnosis, from_attributes=True)
            if run.diagnosis is not None
            else None
        ),
        plan=(
            RecoveryPlanResponse.model_validate(plan, from_attributes=True)
            if plan is not None
            else None
        ),
    )

@app.get(
    "/incidents/{incident_id}",
    tags=[DIAGNOSTICS_TAG],
    summary="查询事故基本信息",
    response_model=IncidentResponse,
)
def read_incident(incident_id:UUID) -> IncidentResponse:
    incident = get_incident(incident_id)
    
    if incident is None:
        raise HTTPException(status_code=404, detail="Incident not found")
    
    return IncidentResponse(
        incident_id=incident.incident_id,
        affected_service=incident.affected_service,
        summary=incident.summary,
        status=incident.status,
    )
    
    
# 从 URL 读取事故编号，每次 POST 都触发一次新的证据采集。
@app.post(
    "/incidents/{incident_id}/evidence/backlog",
    tags=[DIAGNOSTICS_TAG],
    summary="单独采集积压证据",
    response_model=BacklogEvidenceResponse,
)
def read_backlog_evidence(incident_id: UUID) -> BacklogEvidenceResponse:
    """接收事故编号，触发积压证据采集并返回结果。"""
    try:
        evidence = collect_incident_backlog(incident_id, tools)
    except IncidentNotFoundError as exc:
        # 事故不存在时，API 用 404 告诉调用方。
        raise HTTPException(status_code=404, detail="Incident not found") from exc
    except (LookupError, URLError, TimeoutError) as exc:
        # 缺少指标或查询失败时返回 503。成功读到 0 仍是有效结果。
        raise HTTPException(
            status_code=503,
            detail="Backlog metric is unavailable",
        ) from exc

    # 将内部证据对象转换为 HTTP 响应，并带上调用方提交的事故编号。
    return BacklogEvidenceResponse.from_evidence(incident_id, evidence)

@app.get(
    "/incidents/{incident_id}/evidence",
    tags=[DIAGNOSTICS_TAG],
    summary="查询历史证据",
    response_model=list[BacklogEvidenceResponse],
)
def read_incident_evidence(incident_id: UUID) -> list[BacklogEvidenceResponse]:
    try:
        evidence_items = get_incident_evidence(incident_id)
    except IncidentNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Incident not found") from exc

    return [
        BacklogEvidenceResponse.from_evidence(incident_id, evidence)
        for evidence in evidence_items
    ]

@app.get(
    "/incidents/{incident_id}/diagnosis/backlog",
    tags=[DIAGNOSTICS_TAG],
    summary="单独诊断当前积压",
    response_model=BacklogDiagnosisResponse,
)
def read_backlog_diagnosis(incident_id: UUID) -> BacklogDiagnosisResponse:
    """根据事故对应服务的积压数和暂停状态返回诊断建议。"""
    try:
        diagnosis = diagnose_backlog(incident_id, metrics_reader)
    except IncidentNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Incident not found") from exc
    except (LookupError, URLError, TimeoutError, ValueError) as exc:
        # 读不到有效指标时，告知调用方本次诊断不可用。
        raise HTTPException(
            status_code=503,
            detail="Backlog diagnosis metrics are unavailable",
        ) from exc

    return BacklogDiagnosisResponse(
        incident_id=diagnosis.incident_id,
        affected_service=diagnosis.affected_service,
        pending_tasks=diagnosis.pending_tasks,
        consumption_paused=diagnosis.consumption_paused,
        recommend_resume=diagnosis.recommend_resume,
    )
    

@app.post(
    "/incidents/{incident_id}/recovery-plans/backlog",
    tags=[DIAGNOSTICS_TAG],
    summary="单独创建恢复计划",
    response_model=RecoveryPlanResponse,
    status_code=201,
)
def create_backlog_recovery_plan(incident_id: UUID) -> RecoveryPlanResponse:
    try:
        plan = propose_backlog_recovery(incident_id, metrics_reader)
    except IncidentNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Incident not found") from exc
    except RecoveryNotNeededError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (LookupError, URLError, TimeoutError, ValueError) as exc:
        raise HTTPException(
            status_code=503,
            detail="Backlog diagnosis metrics are unavailable",
        ) from exc
        
    # asdict(plan) 把数据类转成字典，** 把字典字段展开成响应模型的参数
    return RecoveryPlanResponse(**asdict(plan))

@app.post(
    "/recovery-plans/{plan_id}/approve",
    tags=[INCIDENT_WORKFLOW_TAG],
    summary="审批恢复计划",
    response_model=RecoveryPlanResponse,
)
# 拿到 plan_id,接收人工审批请求
def approve_plan(plan_id: UUID) -> RecoveryPlanResponse:
    try:
        plan = approve_recovery_plan(plan_id)
    except RecoveryPlanNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Recovery plan not found") from exc
    except RecoveryPlanNotPendingError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return RecoveryPlanResponse(**asdict(plan))

@app.post(
    "/recovery-plans/{plan_id}/execute",
    tags=[INCIDENT_WORKFLOW_TAG],
    summary="执行已审批的恢复计划",
    response_model=RecoveryPlanResponse,
)
def execute_plan(plan_id: UUID) -> RecoveryPlanResponse:
    """执行一条已审批的恢复计划。"""
    try:
        plan = execute_recovery_plan(plan_id, worker_client, order_client)
    except RecoveryPlanNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Recovery plan not found") from exc
    except RecoveryPlanNotExecutableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RecoveryExecutionUnknownError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return RecoveryPlanResponse(**asdict(plan))

@app.post(
    "/recovery-plans/{plan_id}/verify",
    tags=[INCIDENT_WORKFLOW_TAG],
    summary="复查 Worker 和队列",
    response_model=RecoveryVerificationResponse,
)
def verify_plan(plan_id: UUID) -> RecoveryVerificationResponse:
    try:
        result = verify_recovery_plan(plan_id, metrics_reader)
    except RecoveryPlanNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Recovery plan not found") from exc
    except RecoveryPlanNotVerifiableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (LookupError, URLError, TimeoutError, ValueError) as exc:
        raise HTTPException(
            status_code=503,
            detail="Recovery verification metrics are unavailable",
        ) from exc

    return RecoveryVerificationResponse.model_validate(
        result, from_attributes=True
    )
    
    
@app.get(
    "/runs/{run_id}",
    tags=[DIAGNOSTICS_TAG],
    summary="按运行编号查询执行记录",
    response_model=RunResponse,
)
def read_run(run_id: UUID) -> RunResponse:
    """按运行编号查询已保存的 Harness 记录。"""
    run = find_run(run_id)

    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")

    return RunResponse(**asdict(run))

@app.get(
    "/recovery-plans/{plan_id}/run",
    tags=[DIAGNOSTICS_TAG],
    summary="按计划编号查询恢复记录",
    response_model=RunResponse,
)
def read_recovery_run(plan_id: UUID) -> RunResponse:
    """根据工单编号查询已记录的恢复执行。"""
    run = find_recovery_run(plan_id)
    if run is None:
        raise HTTPException(
            status_code=404,
            detail="No recovery run recorded for this plan",
        )
    return RunResponse(**asdict(run))

@app.get(
    "/incidents/{incident_id}/overview",
    tags=[INCIDENT_WORKFLOW_TAG],
    summary="查看事故概览",
    response_model=IncidentOverviewResponse,
)
def read_incident_overview(incident_id: UUID) -> IncidentOverviewResponse:
    try:
        incident, evidence_items, plans_with_runs, plan_events = get_incident_overview(
            incident_id
        )
    except IncidentNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Incident not found") from exc

    return IncidentOverviewResponse(
        incident=IncidentResponse.model_validate(incident, from_attributes=True),
        evidence=[
            BacklogEvidenceResponse.from_evidence(incident_id, item)
            for item in evidence_items
        ],
        recovery_plans=[
            RecoveryPlanWithRunResponse(
                plan=RecoveryPlanResponse.model_validate(
                    plan, from_attributes=True
                ),
                run=(
                    RunResponse.model_validate(run, from_attributes=True)
                    if run is not None
                    else None
                ),
                verifications=[
                    RecoveryVerificationResponse.model_validate(
                        verification, from_attributes=True
                    )
                    for verification in verifications
                ],
            )
            for plan, run, verifications in plans_with_runs
        ],
        plan_events=[
            RecoveryPlanEventResponse.model_validate(event, from_attributes=True)
            for event in plan_events
        ],
    )
    
@app.get(
    "/workflows/backlog/{workflow_run_id}",
    tags=[DIAGNOSTICS_TAG],
    summary="按流程编号查询审批进度",
    response_model=BacklogWorkflowProgressResponse,
)
def read_backlog_workflow_progress(
    workflow_run_id: UUID,
) -> BacklogWorkflowProgressResponse:
    progress = find_backlog_workflow_progress(workflow_run_id)
    if progress is None:
        raise HTTPException(status_code=404, detail="Backlog workflow not found")

    run_status, plan_id, plan_status = progress
    return BacklogWorkflowProgressResponse(
        workflow_run_id=workflow_run_id,
        run_status=run_status,
        plan_id=plan_id,
        plan_status=plan_status,
    )

@app.post(
    "/incidents/{incident_id}/workflows/order-agent",
    tags=[INCIDENT_WORKFLOW_TAG],
    summary="运行订单服务故障调查 Agent",
    response_model=OrderAgentTraceResponse,
)
def start_order_agent(
    incident_id: UUID,
    model: ModelClient = Depends(get_order_model_client),
    log_reader: RecentLogReader = Depends(get_order_log_reader),
) -> OrderAgentTraceResponse:

    incident = get_incident(incident_id)

    if incident is None:
        raise HTTPException(
            status_code=404,
            detail="Incident not found",
        )

    if incident.affected_service != "order-api":
        raise HTTPException(
            status_code=409,
            detail="F02 only supports order-api incidents",
        )

    try:
        result = investigate_order_incident(
            incident_id,
            model,
            metrics_reader,
            log_reader,
        )

    except IncidentNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail="Incident not found",
        ) from exc

    except ModelInsufficientBalanceError as exc:
        raise HTTPException(
            status_code=503,
            detail="Order diagnosis model has insufficient balance",
        ) from exc

    except ModelUnavailableError as exc:
        raise HTTPException(
            status_code=503,
            detail="Order diagnosis model is unavailable",
        ) from exc

    except AgentSkillConfigurationError as exc:
        raise HTTPException(
            status_code=503,
            detail="Order diagnosis skill unavailable",
        ) from exc

    trace = find_order_agent_trace(
        result.incident_id,
        result.agent_run_id,
    )

    if trace is None:
        raise HTTPException(
            status_code=500,
            detail="Investigation trace is unavailable",
        )

    return OrderAgentTraceResponse.model_validate(trace)

@app.get(
    "/incidents/{incident_id}/workflows/order-agent/{agent_run_id}",
    tags=[DIAGNOSTICS_TAG],
    summary="查询订单服务 Agent 调查轨迹",
    response_model=OrderAgentTraceResponse,
)
def read_order_agent_trace(
    incident_id: UUID,
    agent_run_id: UUID,
) -> OrderAgentTraceResponse:

    trace = find_order_agent_trace(
        incident_id,
        agent_run_id,
    )

    if trace is None:
        raise HTTPException(
            status_code=404,
            detail="Agent run not found for this incident",
        )

    return OrderAgentTraceResponse.model_validate(trace)


@app.post(
    "/incidents/{incident_id}/workflows/order-agent/{agent_run_id}/recovery-plan",
    tags=[INCIDENT_WORKFLOW_TAG],
    summary="根据已确认 F02 证据创建待审批恢复计划",
    response_model=RecoveryPlanResponse,
)
def create_order_recovery_plan(incident_id: UUID, agent_run_id: UUID) -> RecoveryPlanResponse:
    try:
        plan = propose_order_recovery(incident_id, agent_run_id)
    except IncidentNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Incident not found") from exc
    except RecoveryNotNeededError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return RecoveryPlanResponse(**asdict(plan))


@app.post(
    "/recovery-plans/{plan_id}/verify-order",
    tags=[INCIDENT_WORKFLOW_TAG],
    summary="按恢复完成后的独立业务指标验证 F02",
    response_model=OrderRecoveryVerificationResponse,
)
def verify_order_plan(plan_id: UUID) -> OrderRecoveryVerificationResponse:
    try:
        result = verify_order_recovery_plan(plan_id, metrics_reader)
    except RecoveryPlanNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Recovery plan not found") from exc
    except RecoveryPlanNotVerifiableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (LookupError, URLError, TimeoutError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="Order verification metrics unavailable") from exc
    return OrderRecoveryVerificationResponse.model_validate(result, from_attributes=True)


@app.get(
    "/recovery-plans/{plan_id}/order-verifications",
    tags=[DIAGNOSTICS_TAG],
    summary="查询 F02 恢复验证历史",
    response_model=list[OrderRecoveryVerificationResponse],
)
def read_order_verifications(plan_id: UUID) -> list[OrderRecoveryVerificationResponse]:
    return [
        OrderRecoveryVerificationResponse.model_validate(item, from_attributes=True)
        for item in list_order_recovery_verifications(plan_id)
    ]


@app.post(
    "/incidents/{incident_id}/workflows/order-config-agent",
    tags=[INCIDENT_WORKFLOW_TAG],
    summary="运行 F04 配置故障调查 Agent",
    response_model=OrderConfigAgentTraceResponse,
)
def start_order_config_agent(
    incident_id: UUID,
    model: ModelClient = Depends(
        get_order_config_model_client
    ),
    config_reader: OrderConfigReader = Depends(
        get_order_config_reader
    ),
    log_reader: RecentLogReader = Depends(
        get_order_log_reader
    ),
) -> OrderConfigAgentTraceResponse:

    incident = get_incident(incident_id)

    if incident is None:
        raise HTTPException(
            status_code=404,
            detail="Incident not found",
        )

    if incident.affected_service != "order-api":
        raise HTTPException(
            status_code=409,
            detail="F04 only supports order-api incidents",
        )

    try:
        result = investigate_order_config_incident(
            incident_id,
            model,
            metrics_reader,
            config_reader,
            log_reader,
        )

    except IncidentNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail="Incident not found",
        ) from exc

    except ModelInsufficientBalanceError as exc:
        raise HTTPException(
            status_code=503,
            detail="Configuration diagnosis model has insufficient balance",
        ) from exc

    except ModelUnavailableError as exc:
        raise HTTPException(
            status_code=503,
            detail="Configuration diagnosis model is unavailable",
        ) from exc

    except AgentSkillConfigurationError as exc:
        raise HTTPException(
            status_code=503,
            detail="F04 diagnosis skill unavailable",
        ) from exc

    trace = find_order_config_agent_trace(
        result.incident_id,
        result.agent_run_id,
    )

    if trace is None:
        raise HTTPException(
            status_code=500,
            detail="Investigation trace is unavailable",
        )

    return OrderConfigAgentTraceResponse.model_validate(
        trace
    )
    

@app.get(
    "/incidents/{incident_id}/workflows/order-config-agent/{agent_run_id}",
    tags=[DIAGNOSTICS_TAG],
    summary="查询 F04 Agent 调查轨迹",
    response_model=OrderConfigAgentTraceResponse,
)
def read_order_config_agent_trace(
    incident_id: UUID,
    agent_run_id: UUID,
) -> OrderConfigAgentTraceResponse:

    trace = find_order_config_agent_trace(
        incident_id,
        agent_run_id,
    )

    if trace is None:
        raise HTTPException(
            status_code=404,
            detail="Agent run not found for this incident",
        )

    return OrderConfigAgentTraceResponse.model_validate(
        trace
    )
    
@app.post(
    "/incidents/{incident_id}/workflows/order-config-agent/{agent_run_id}/recovery-plan",
    tags=[INCIDENT_WORKFLOW_TAG],
    summary="基于可信 F04 诊断创建配置回滚计划",
    response_model=RecoveryPlanResponse,
)
def create_order_config_recovery_plan(
    incident_id: UUID,
    agent_run_id: UUID,
) -> RecoveryPlanResponse:

    try:
        plan = propose_order_config_recovery(
            incident_id,
            agent_run_id,
        )

    except IncidentNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail="Incident not found",
        ) from exc

    except RecoveryNotNeededError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc

    return RecoveryPlanResponse(**asdict(plan))

@app.post(
    "/recovery-plans/{plan_id}/verify-order-config",
    tags=[INCIDENT_WORKFLOW_TAG],
    summary="验证 F04 配置回滚及业务恢复结果",
    response_model=OrderConfigRecoveryVerificationResponse,
)
def verify_order_config_plan(
    plan_id: UUID,
    config_reader: OrderConfigReader = Depends(
        get_order_config_reader
    ),
    log_reader: RecentLogReader = Depends(
        get_order_log_reader
    ),
) -> OrderConfigRecoveryVerificationResponse:

    try:
        result = verify_order_config_recovery_plan(
            plan_id,
            metrics_reader,
            config_reader,
            log_reader,
        )

    except RecoveryPlanNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail="Recovery plan not found",
        ) from exc

    except RecoveryPlanNotVerifiableError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc

    except (
        LookupError,
        URLError,
        TimeoutError,
        ValueError,
        LogAnalysisError,
    ) as exc:
        raise HTTPException(
            status_code=503,
            detail="F04 verification evidence unavailable",
        ) from exc

    return OrderConfigRecoveryVerificationResponse.model_validate(
        result,
        from_attributes=True,
    )
    
@app.get(
    "/recovery-plans/{plan_id}/order-config-verifications",
    tags=[DIAGNOSTICS_TAG],
    summary="查询 F04 恢复验证历史",
    response_model=list[
        OrderConfigRecoveryVerificationResponse
    ],
)
def read_order_config_verifications(
    plan_id: UUID,
) -> list[OrderConfigRecoveryVerificationResponse]:

    plan = find_recovery_plan(plan_id)

    if plan is None:
        raise HTTPException(
            status_code=404,
            detail="Recovery plan not found",
        )

    if (
        plan.affected_service != "order-api"
        or plan.action != ORDER_CONFIG_RECOVERY_ACTION
    ):
        raise HTTPException(
            status_code=409,
            detail="Not an F04 recovery plan",
        )

    results = list_order_config_recovery_verifications(
        plan_id
    )

    return [
        OrderConfigRecoveryVerificationResponse.model_validate(
            item,
            from_attributes=True,
        )
        for item in results
    ]
    
@app.post(
    "/incidents/{incident_id}/workflows/order-config-multi-agent",
    tags=[INCIDENT_WORKFLOW_TAG],
    summary="启动 F04 Multi-Agent 联合调查",
    response_model=F04MultiAgentTraceResponse,
)
def start_f04_multi_agent(
    incident_id: UUID,
    model_factory: Callable[
        [str], ModelClient
    ] = Depends(
        get_f04_multi_agent_model_factory
    ),
    config_reader: OrderConfigReader = Depends(
        get_order_config_reader
    ),
    log_reader: RecentLogReader = Depends(
        get_order_log_reader
    ),
) -> F04MultiAgentTraceResponse:

    # 1. 校验事故是否存在。
    incident = get_incident(incident_id)

    if incident is None:
        raise HTTPException(
            status_code=404,
            detail="Incident not found",
        )

    # 2. 校验调查场景。
    if incident.affected_service != "order-api":
        raise HTTPException(
            status_code=409,
            detail="F04 only supports order-api incidents",
        )

    # 3. 调用 Multi-Agent Application Service。
    try:
        trace = investigate_f04_multi_agent(
            incident_id,
            metrics_reader,
            config_reader,
            log_reader,
            model_factory=model_factory,
        )

    except IncidentNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail="Incident not found",
        ) from exc

    except AgentSkillConfigurationError as exc:
        raise HTTPException(
            status_code=503,
            detail="F04 diagnosis skill unavailable",
        ) from exc

    # 4. 返回结构化调查轨迹。
    return F04MultiAgentTraceResponse.model_validate(
        trace
    )
    
@app.get(
    "/incidents/{incident_id}/workflows/order-config-multi-agent/{coordinator_run_id}",
    tags=[DIAGNOSTICS_TAG],
    summary="查询 F04 Multi-Agent 调查轨迹",
    response_model=F04MultiAgentTraceResponse,
)
def read_f04_multi_agent_trace(
    incident_id: UUID,
    coordinator_run_id: UUID,
) -> F04MultiAgentTraceResponse:

    # 1. 从数据库读取已有调查记录。
    trace = find_f04_multi_agent_trace(
        incident_id,
        coordinator_run_id,
    )

    # 2. 记录不存在或事故 ID 不匹配时返回 404。
    if trace is None:
        raise HTTPException(
            status_code=404,
            detail="Multi-agent trace not found",
        )

    # 3. 返回已保存的调查结果。
    return F04MultiAgentTraceResponse.model_validate(
        trace
    )
    
@app.post(
    "/incidents/{incident_id}/workflows/"
    "order-config-multi-agent/{coordinator_run_id}/recovery-plan",
    tags=[INCIDENT_WORKFLOW_TAG],
    summary="根据 F04 Multi-Agent 诊断创建恢复计划",
    response_model=RecoveryPlanResponse,
)
def create_order_config_multi_agent_recovery_plan(
    incident_id: UUID,
    coordinator_run_id: UUID,
) -> RecoveryPlanResponse:
    """根据可信 Multi-Agent 调查创建待审批恢复计划。"""

    try:
        plan = propose_order_config_multi_agent_recovery(
            incident_id,
            coordinator_run_id,
        )

    except IncidentNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail="Incident not found",
        ) from exc

    except RecoveryNotNeededError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc

    return RecoveryPlanResponse(**asdict(plan))

@app.post(
    "/incidents/{incident_id}/investigations",
    tags=[INCIDENT_WORKFLOW_TAG],
    summary="自动路由并执行事故调查",
    response_model=RoutedInvestigationResponse,
)
def start_routed_investigation(
    incident_id: UUID,
    factories: InvestigationFactories = Depends(
        get_investigation_factories
    ),
) -> RoutedInvestigationResponse:
    """根据实时证据自动选择并执行事故调查流程。"""

    try:
        result = investigate_incident(
            incident_id,
            metrics_reader,
            backlog_model_factory=factories.backlog_model_factory,
            order_model_factory=factories.order_model_factory,
            f04_model_factory=factories.f04_model_factory,
            config_reader_factory=factories.config_reader_factory,
            log_reader_factory=factories.log_reader_factory,
        )

    except IncidentNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail="Incident not found",
        ) from exc

    except RoutedInvestigationFailedError as exc:
        cause = exc.__cause__

        # 已知的外部依赖不可用。
        if isinstance(
            cause,
            (
                ModelUnavailableError,
                AgentMetricsUnavailableError,
                AgentSkillConfigurationError,
            ),
        ):
            http_status = 503

        elif (
            isinstance(cause, HTTPException)
            and cause.status_code == 503
        ):
            http_status = 503

        else:
            http_status = 500

        # 返回调查编号，不暴露原始异常内容。
        raise HTTPException(
            status_code=http_status,
            detail={
                "code": "investigation_failed",
                "investigation_id": str(
                    exc.investigation_id
                ),
            },
        ) from exc

    return RoutedInvestigationResponse.model_validate(
        result,
        from_attributes=True,
    )
    
@app.get(
    "/incidents/{incident_id}/investigations/{investigation_id}",
    tags=[DIAGNOSTICS_TAG],
    summary="查询统一事故调查记录",
    response_model=RoutedInvestigationResponse,
)
def read_routed_investigation(
    incident_id: UUID,
    investigation_id: UUID,
) -> RoutedInvestigationResponse:
    """读取已持久化的事故调查记录。"""

    result = find_routed_investigation(
        incident_id,
        investigation_id,
    )

    if result is None:
        raise HTTPException(
            status_code=404,
            detail="Investigation not found",
        )

    return RoutedInvestigationResponse.model_validate(
        result,
        from_attributes=True,
    )
    
    
@app.post(
    "/incidents/{incident_id}/investigations/"
    "{investigation_id}/recovery-plan",
    tags=[INCIDENT_WORKFLOW_TAG],
    summary="根据统一调查结果获取恢复计划",
    response_model=RecoveryPlanResponse,
)
def create_routed_recovery_plan(
    incident_id: UUID,
    investigation_id: UUID,
) -> RecoveryPlanResponse:
    """从已确认的事故调查生成受控恢复计划。"""

    try:
        plan = propose_routed_recovery(
            incident_id,
            investigation_id,
        )

    except IncidentNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail="Incident not found",
        ) from exc

    except InvestigationNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail="Investigation not found",
        ) from exc

    except RecoveryNotNeededError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc

    return RecoveryPlanResponse(
        **asdict(plan)
    )