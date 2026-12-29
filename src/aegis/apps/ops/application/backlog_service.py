"""库存积压的规则诊断、计划构建与规则基线工作流。"""

from uuid import UUID, uuid4

from aegis.harness.runtime import run_operation
from aegis.harness.state import Run
from aegis.harness.tools import ToolRegistry

from ..domain import BacklogDiagnosis, Evidence, RecoveryPlan
from ..metrics import MetricsReader
from ..repository import save_recovery_plan, save_run
from .errors import IncidentNotFoundError, RecoveryNotNeededError
from .incident_service import collect_incident_backlog, get_incident


def diagnose_backlog(
    incident_id: UUID,
    metrics: MetricsReader,
) -> BacklogDiagnosis:
    incident = get_incident(incident_id)
    if incident is None:
        raise IncidentNotFoundError(str(incident_id))

    service = incident.affected_service
    pending_tasks = metrics.get_pending_tasks(service)
    paused = metrics.is_consumption_paused(service)

    return BacklogDiagnosis(
        incident_id=incident_id,
        affected_service=service,
        pending_tasks=pending_tasks,
        consumption_paused=paused,
        # 有任务在等且消费已暂停时，才建议恢复消费。
        recommend_resume=pending_tasks > 0 and paused,
    )


def propose_backlog_recovery(
    incident_id: UUID,
    metrics: MetricsReader,
) -> RecoveryPlan:
    diagnosis = diagnose_backlog(incident_id, metrics)
    return _create_plan_from_backlog_diagnosis(diagnosis)


def _build_backlog_recovery_plan(
    diagnosis: BacklogDiagnosis,
) -> RecoveryPlan:
    if not diagnosis.recommend_resume:
        raise RecoveryNotNeededError(
            "Recovery requires pending tasks and paused consumption"
        )

    return RecoveryPlan(
        plan_id=uuid4(),
        incident_id=diagnosis.incident_id,
        affected_service=diagnosis.affected_service,
        action="resume_worker",
        reason=f"{diagnosis.pending_tasks} pending tasks and consumption is paused",
    )


def _create_plan_from_backlog_diagnosis(
    diagnosis: BacklogDiagnosis,
) -> RecoveryPlan:
    plan = _build_backlog_recovery_plan(diagnosis)
    save_recovery_plan(plan)
    return plan


def run_backlog_workflow(
    incident_id: UUID,
    tools: ToolRegistry,
    metrics: MetricsReader,
) -> tuple[Run, Evidence, BacklogDiagnosis, RecoveryPlan | None]:
    """完成审批前的步骤，并记录这次流程执行。"""
    if get_incident(incident_id) is None:
        raise IncidentNotFoundError(str(incident_id))

    created_plan_id: UUID | None = None

    def prepare_recovery() -> tuple[Evidence, BacklogDiagnosis, RecoveryPlan | None]:
        nonlocal created_plan_id

        evidence = collect_incident_backlog(incident_id, tools)
        diagnosis = diagnose_backlog(incident_id, metrics)

        plan = None
        if diagnosis.recommend_resume:
            plan = _create_plan_from_backlog_diagnosis(diagnosis)
            created_plan_id = plan.plan_id

        return evidence, diagnosis, plan

    def save_workflow_run(run: Run) -> None:
        save_run(run, plan_id=created_plan_id)

    workflow_run, result = run_operation(
        operation="prepare_backlog_recovery",
        task=prepare_recovery,
        raise_on_error=True,
        on_finish=save_workflow_run,
    )

    if result is None:
        raise RuntimeError("Backlog workflow returned no result")

    evidence, diagnosis, plan = result
    return workflow_run, evidence, diagnosis, plan
