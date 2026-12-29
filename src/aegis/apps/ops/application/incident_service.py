"""事故登记、证据采集与事故概览。"""

from uuid import UUID, uuid4

from aegis.harness.state import Run
from aegis.harness.tools import ToolRegistry

from ..domain import Evidence, Incident, RecoveryPlan, RecoveryPlanEvent, RecoveryVerification
from ..metrics import collect_backlog_evidence
from ..repository import (
    find_incident, find_recovery_run, list_incident_evidence,
    list_incident_plan_events, list_incident_recovery_plans,
    list_recovery_verifications, save_incident, save_incident_evidence, save_run,
)
from .errors import IncidentNotFoundError


def create_incident(affected_service: str, summary: str) -> Incident:
    """根据受影响的服务和告警描述创建事故记录"""

    incident = Incident(
        incident_id=uuid4(),
        affected_service=affected_service,
        summary=summary,
    )
    save_incident(incident)
    return incident


def get_incident(incident_id: UUID) -> Incident | None:
    """根据事故ID获取事故记录"""
    return find_incident(incident_id)


def collect_incident_backlog(
    incident_id: UUID,
    tools: ToolRegistry,
) -> Evidence:
    # 从数据库里的事故记录确定要查哪个服务。
    incident = get_incident(incident_id)
    if incident is None:
        raise IncidentNotFoundError(str(incident_id))

    # 同一起事故可以多次采集，每次使用新的 run_id。
    evidence = collect_backlog_evidence(incident, tools, on_finish=save_run)
    save_incident_evidence(incident_id, evidence)
    return evidence


def get_incident_evidence(incident_id: UUID) -> list[Evidence]:
    """先确认事故存在，再返回它的历史证据。"""
    if get_incident(incident_id) is None:
        raise IncidentNotFoundError(str(incident_id))

    return list_incident_evidence(incident_id)


def get_incident_overview(
    incident_id: UUID,
) -> tuple[
    Incident, 
    list[Evidence], 
    list[tuple[RecoveryPlan, Run | None, list[RecoveryVerification]]],
    list[RecoveryPlanEvent],
]:
    """汇总事故、历史证据以及各计划对应的恢复执行记录。"""
    incident = get_incident(incident_id)
    if incident is None:
        raise IncidentNotFoundError(str(incident_id))

    evidence_items = list_incident_evidence(incident_id)
    plans = list_incident_recovery_plans(incident_id)

    # 计划可以先创建，等执行并保存记录后才会查到 Run。
    plans_with_runs = [
        (
            plan,
            find_recovery_run(plan.plan_id),
            list_recovery_verifications(plan.plan_id),
        )
        for plan in plans
    ]
    plan_events = list_incident_plan_events(incident_id)
    return incident, evidence_items, plans_with_runs, plan_events
