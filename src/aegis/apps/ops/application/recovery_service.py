"""恢复计划审批、执行与中断状态核对。"""

from dataclasses import replace
from datetime import datetime, timezone
from functools import partial
from urllib.error import URLError
from uuid import UUID, uuid4

from aegis.harness.runtime import run_operation
from aegis.harness.state import RunStatus

from ..adapters.inventory_worker import InventoryWorkerClient
from ..adapters.order_api import OrderApiClient
from ..domain.recovery import ORDER_POOL_RECOVERY_ACTION, ORDER_CONFIG_RECOVERY_ACTION

from ..domain import RecoveryPlan
from ..repository import (
    approve_pending_plan, claim_worker_recovery, find_recovery_plan,
    find_recovery_run, finish_worker_recovery, save_run,
    find_incident, find_order_agent_trace, find_order_recovery_source,
    save_order_recovery_plan, claim_order_recovery,
    find_order_config_agent_trace,
    save_order_config_recovery_plan, find_order_config_recovery_source,
    claim_order_config_recovery,find_f04_multi_agent_trace,
    save_order_config_multi_agent_recovery_plan,find_order_config_multi_agent_recovery_source,
    find_routed_investigation,
    find_backlog_agent_trace,
)
from .errors import (
    RecoveryExecutionUnknownError, RecoveryPlanNotExecutableError,
    RecoveryPlanNotFoundError, RecoveryPlanNotPendingError,
    IncidentNotFoundError, RecoveryNotNeededError,
    InvestigationNotFoundError,
)


# Freshness bound for authorizing simulated F02 recovery.
ORDER_RECOVERY_MAX_AGE_SECONDS = 120

ORDER_CONFIG_RECOVERY_MAX_AGE_SECONDS = 120


def _confirmed_order_evidence(incident_id: UUID, agent_run_id: UUID) -> dict:
    trace = find_order_agent_trace(incident_id, agent_run_id)
    if trace is None or trace.get("status") != "completed" or trace.get("confirmed") is not True:
        raise RecoveryNotNeededError("A confirmed F02 trace for this incident is required")
    evidence, diagnosis = trace.get("verified_diagnosis"), trace.get("diagnosis")
    if (
        not isinstance(evidence, dict) or not isinstance(diagnosis, dict)
        or evidence.get("incident_id") != str(incident_id)
        or evidence.get("affected_service") != "order-api"
        or diagnosis.get("suggested_action") is not None
    ):
        raise RecoveryNotNeededError("Invalid or unsafe F02 diagnosis")
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(evidence["verified_at"])).total_seconds()
    except (KeyError, TypeError, ValueError) as exc:
        raise RecoveryNotNeededError("Invalid F02 evidence timestamp") from exc
    if not 0 <= age <= ORDER_RECOVERY_MAX_AGE_SECONDS:
        raise RecoveryNotNeededError("F02 evidence expired; investigate again")
    capacity, reserved = evidence.get("capacity"), evidence.get("reserved_slots")
    if (
        type(capacity) is not int or type(reserved) is not int or not 0 < reserved <= capacity
        or any(type(evidence.get(key)) is not int or evidence[key] <= 0 for key in (
            "pool_exhausted_count", "timeout_count", "log_exhausted_count",
        ))
    ):
        raise RecoveryNotNeededError("F02 evidence does not support recovery")
    return evidence


def propose_order_recovery(incident_id: UUID, agent_run_id: UUID) -> RecoveryPlan:
    """Convert fresh verified F02 evidence to a pending human-approved plan."""
    incident = find_incident(incident_id)
    if incident is None:
        raise IncidentNotFoundError(str(incident_id))
    if incident.affected_service != "order-api":
        raise RecoveryNotNeededError("F02 only supports order-api")
    evidence = _confirmed_order_evidence(incident_id, agent_run_id)
    plan = RecoveryPlan(
        plan_id=uuid4(), incident_id=incident_id, affected_service="order-api",
        action=ORDER_POOL_RECOVERY_ACTION,
        reason=(
            f"Verified F02 trace {agent_run_id}: {evidence['reserved_slots']} "
            f"simulated reservations, {evidence['pool_exhausted_count']} failed requests"
        ),
    )
    try:
        return save_order_recovery_plan(plan, agent_run_id)
    except ValueError as exc:
        raise RecoveryNotNeededError(str(exc)) from exc


def _confirmed_order_config_evidence(
    incident_id: UUID,
    agent_run_id: UUID,
) -> dict:
    """读取并校验可信且尚未过期的 F04 诊断证据。"""

    # 1. 检查事故是否存在及服务范围是否正确。
    incident = find_incident(incident_id)

    if incident is None:
        raise IncidentNotFoundError(str(incident_id))

    if incident.affected_service != "order-api":
        raise RecoveryNotNeededError(
            "F04 only supports order-api"
        )

    # 2. 读取已经持久化的诊断记录。
    trace = find_order_config_agent_trace(
        incident_id,
        agent_run_id,
    )

    if (
        trace is None
        or trace.get("status") != "completed"
        or trace.get("confirmed") is not True
        or trace.get("validated_skill_ids") != ["f04"]
    ):
        raise RecoveryNotNeededError(
            "A confirmed F04 diagnosis is required"
        )

    return _validate_order_config_evidence(
        incident_id,
        evidence=trace.get("verified_diagnosis"),
        diagnosis=trace.get("diagnosis"),
    )


def _validate_order_config_evidence(
    incident_id: UUID,
    *,
    evidence: object,
    diagnosis: object,
) -> dict:
    """统一校验 F04 恢复证据的安全性和有效性。"""
    # 3. 校验诊断来源及权限边界。
    if (
        not isinstance(evidence, dict)
        or not isinstance(diagnosis, dict)
        or evidence.get("incident_id") != str(incident_id)
        or evidence.get("affected_service") != "order-api"
        or diagnosis.get("suggested_action") is not None
    ):
        raise RecoveryNotNeededError(
            "Invalid or unsafe F04 diagnosis"
        )

    # 4. 检查诊断证据是否仍处于有效期。
    try:
        verified_at = datetime.fromisoformat(
            evidence["verified_at"]
        )

        age = (
            datetime.now(timezone.utc) - verified_at
        ).total_seconds()

    except (KeyError, TypeError, ValueError) as exc:
        raise RecoveryNotNeededError(
            "Invalid F04 evidence timestamp"
        ) from exc

    if not 0 <= age <= ORDER_CONFIG_RECOVERY_MAX_AGE_SECONDS:
        raise RecoveryNotNeededError(
            "F04 evidence expired; investigate again"
        )

    # 5. 校验故障版本与回滚版本。
    faulty_version = evidence.get("faulty_version")
    rollback_version = evidence.get("rollback_version")

    if (
        type(faulty_version) is not int
        or type(rollback_version) is not int
        or rollback_version < 1
        or rollback_version != faulty_version - 1
        or any(
            type(evidence.get(key)) is not int
            or evidence[key] <= 0
            for key in (
                "current_version_error_count",
                "log_error_count",
            )
        )
    ):
        raise RecoveryNotNeededError(
            "Invalid F04 rollback evidence"
        )

    # 6. 创建待人工审批的配置回滚计划。
    return evidence

def _confirmed_order_config_multi_agent_evidence(
    incident_id: UUID,
    coordinator_run_id: UUID,
) -> dict:
    """读取并校验已确认的 F04 Multi-Agent 恢复证据。"""

    # 1. 校验事故存在性与服务范围。
    incident = find_incident(incident_id)

    if incident is None:
        raise IncidentNotFoundError(str(incident_id))

    if incident.affected_service != "order-api":
        raise RecoveryNotNeededError(
            "F04 only supports order-api"
        )

    # 2. 读取已持久化的 Multi-Agent 调查记录。
    trace = find_f04_multi_agent_trace(
        incident_id,
        coordinator_run_id,
    )
    
    evidence, diagnosis = (
        _validate_confirmed_order_config_multi_agent_trace(
            incident_id,
            coordinator_run_id,
            trace,
        )
    )

    # 恢复授权必须执行完整的业务与时效性校验。
    return _validate_order_config_evidence(
        incident_id,
        evidence=evidence,
        diagnosis=diagnosis,
    )


def _validate_confirmed_order_config_multi_agent_trace(
    incident_id: UUID,
    coordinator_run_id: UUID,
    trace: object,
) -> tuple[dict, dict]:
    """校验已确认的 Multi-Agent 历史诊断记录。"""

    # 3. 校验调查状态、事故归属和 Skill。
    if (
        not isinstance(trace, dict)
        or trace.get("incident_id") != str(incident_id)
        or trace.get("coordinator_run_id")
        != str(coordinator_run_id)
        or trace.get("status") != "completed"
        or trace.get("confirmed") is not True
        or trace.get("validated_skill_ids") != ["f04"]
    ):
        raise RecoveryNotNeededError(
            "A confirmed F04 Multi-Agent trace is required"
        )

    # 4. 存在证据聚合问题时，禁止生成恢复计划。
    if trace.get("merge_issue") is not None:
        raise RecoveryNotNeededError(
            "Multi-Agent evidence aggregation failed"
        )

    merged_run = trace.get("merged_run")
    policy_report = trace.get("policy_report")
    evidence = trace.get("verified_diagnosis")

    # 5. 必须具有完整的聚合结果和确定性验证报告。
    if (
        not isinstance(merged_run, dict)
        or merged_run.get("status") != "completed"
        or not isinstance(policy_report, dict)
        or not isinstance(evidence, dict)
    ):
        raise RecoveryNotNeededError(
            "Multi-Agent verification report is missing"
        )

    # 6. 验证报告必须明确通过，且与最终诊断一致。
    if (
        "reason" not in policy_report
        or policy_report["reason"] is not None
        or policy_report.get("verified_diagnosis")
        != evidence
    ):
        raise RecoveryNotNeededError(
            "Multi-Agent policy verification failed"
        )

    # 7. 读取聚合后的诊断结果。
    diagnosis = merged_run.get("diagnosis")

    if not isinstance(diagnosis, dict):
        raise RecoveryNotNeededError(
            "Merged Multi-Agent diagnosis is missing"
        )

    # 8. 校验聚合证据与验证报告引用的一致性。
    evidence_ids = evidence.get("evidence_call_ids")

    if (
        not isinstance(evidence_ids, list)
        or not evidence_ids
        or any(
            not isinstance(call_id, str) or not call_id
            for call_id in evidence_ids
        )
        or len(set(evidence_ids)) != len(evidence_ids)
        or policy_report.get("evidence_call_ids")
        != evidence_ids
        or diagnosis.get("evidence_call_ids")
        != evidence_ids
    ):
        raise RecoveryNotNeededError(
            "Multi-Agent evidence references mismatch"
        )

   # 返回经过结构和一致性校验的原始诊断数据。
    return evidence, diagnosis

def propose_order_config_recovery(
    incident_id: UUID,
    agent_run_id: UUID,
) -> RecoveryPlan:
    """根据可信的 F04 诊断创建待审批恢复计划。"""

    evidence = _confirmed_order_config_evidence(
        incident_id,
        agent_run_id,
    )

    faulty_version = evidence["faulty_version"]
    rollback_version = evidence["rollback_version"]
    plan = RecoveryPlan(
        plan_id=uuid4(),
        incident_id=incident_id,
        affected_service="order-api",
        action=ORDER_CONFIG_RECOVERY_ACTION,
        reason=(
            f"Verified F04 trace {agent_run_id}: "
            f"rollback configuration from version "
            f"{faulty_version} to version {rollback_version}"
        ),
    )

    # 7. 持久化计划及诊断来源。
    try:
        return save_order_config_recovery_plan(
            plan,
            agent_run_id,
        )

    except ValueError as exc:
        raise RecoveryNotNeededError(str(exc)) from exc


def build_order_config_multi_agent_recovery_plan(
    incident_id: UUID,
    coordinator_run_id: UUID,
) -> RecoveryPlan:
    """根据可信 Multi-Agent 证据构建待审批恢复计划。"""

    # 1. 获取经过安全校验的恢复证据。
    evidence = (
        _confirmed_order_config_multi_agent_evidence(
            incident_id,
            coordinator_run_id,
        )
    )

    # 2. 提取故障版本与目标回滚版本。
    faulty_version = evidence["faulty_version"]
    rollback_version = evidence["rollback_version"]

    # 3. 构建恢复计划，但不执行任何恢复操作。
    return RecoveryPlan(
        plan_id=uuid4(),
        incident_id=incident_id,
        affected_service="order-api",
        action=ORDER_CONFIG_RECOVERY_ACTION,
        reason=(
            f"Verified F04 Multi-Agent trace "
            f"{coordinator_run_id}: "
            f"rollback configuration from version "
            f"{faulty_version} to version "
            f"{rollback_version}"
        ),
        status="pending_approval",
    )

def propose_order_config_multi_agent_recovery(
    incident_id: UUID,
    coordinator_run_id: UUID,
) -> RecoveryPlan:
    """创建并持久化经过安全校验的 Multi-Agent 恢复计划。"""

    # 1. 根据确定性验证证据构建待审批恢复计划。
    plan = build_order_config_multi_agent_recovery_plan(
        incident_id,
        coordinator_run_id,
    )

    # 2. 原子化保存恢复计划及其调查来源。
    try:
        return save_order_config_multi_agent_recovery_plan(
            plan,
            coordinator_run_id,
        )

    except ValueError as exc:
        raise RecoveryNotNeededError(str(exc)) from exc


def propose_routed_recovery(
    incident_id: UUID,
    investigation_id: UUID,
) -> RecoveryPlan:
    """根据已验证的统一调查结果获取恢复计划。"""

    # 1. 读取已持久化的调查记录。
    investigation = find_routed_investigation(
        incident_id,
        investigation_id,
    )

    if investigation is None:
        raise InvestigationNotFoundError(
            str(investigation_id)
        )

    # 2. 校验调查是否具备恢复资格。
    if (
        investigation.status != "completed"
        or investigation.confirmed is not True
        or investigation.run_id is None
        or investigation.failure_type is not None
    ):
        raise RecoveryNotNeededError(
            "A completed and confirmed investigation is required"
        )

    target = investigation.route.target
    service = investigation.route.affected_service

    # 3. F01 / F03：读取已有恢复计划。
    if (
        target == "backlog_agent"
        and service == "inventory-worker"
    ):
        plan_id = investigation.recovery_plan_id

        if plan_id is None:
            raise RecoveryNotNeededError(
                "Backlog investigation has no recovery plan"
            )

        trace = find_backlog_agent_trace(
            incident_id,
            investigation.run_id,
        )

        # 校验恢复计划确实来自此次 Agent 调查。
        if (
            trace is None
            or trace.get("status") != "completed"
            or trace.get("plan_id") != str(plan_id)
        ):
            raise RecoveryNotNeededError(
                "Invalid backlog recovery source"
            )

        plan = find_recovery_plan(plan_id)

        if (
            plan is None
            or plan.incident_id != incident_id
            or plan.affected_service != service
            or plan.action not in (
                "resume_worker",
                "restore_worker_processing_config",
            )
        ):
            raise RecoveryNotNeededError(
                "Invalid backlog recovery plan"
            )

        return plan

    # 4. F02：复用连接池恢复计划服务。
    if (
        target == "order_pool_agent"
        and service == "order-api"
    ):
        return propose_order_recovery(
            incident_id,
            investigation.run_id,
        )

    # 5. F04：复用 Multi-Agent 配置回滚服务。
    if (
        target == "order_config_multi_agent"
        and service == "order-api"
    ):
        return propose_order_config_multi_agent_recovery(
            incident_id,
            investigation.run_id,
        )

    # 6. 未知或不支持的恢复路径一律拒绝。
    raise RecoveryNotNeededError(
        "Investigation route does not support recovery"
    )

def _confirmed_order_config_plan_evidence(
    plan: RecoveryPlan,
) -> dict:
    """根据恢复计划的实际来源重新校验 F04 诊断证据。"""

    # 1. 校验恢复计划的服务与动作范围。
    if (
        plan.affected_service != "order-api"
        or plan.action != ORDER_CONFIG_RECOVERY_ACTION
    ):
        raise RecoveryNotNeededError(
            "Invalid F04 recovery plan"
        )

    # 2. 分别查询 Single-Agent 与 Multi-Agent 来源。
    agent_run_id = find_order_config_recovery_source(
        plan.plan_id
    )

    coordinator_run_id = (
        find_order_config_multi_agent_recovery_source(
            plan.plan_id
        )
    )

    # 3. 拒绝存在双重调查来源的恢复计划。
    if (
        agent_run_id is not None
        and coordinator_run_id is not None
    ):
        raise RecoveryNotNeededError(
            "Conflicting F04 recovery sources"
        )

    # 4. 根据 Single-Agent 来源校验原始诊断证据。
    if agent_run_id is not None:
        return _confirmed_order_config_evidence(
            plan.incident_id,
            agent_run_id,
        )

    # 5. 根据 Multi-Agent 来源校验原始诊断证据。
    if coordinator_run_id is not None:
        return _confirmed_order_config_multi_agent_evidence(
            plan.incident_id,
            coordinator_run_id,
        )

    # 6. 没有合法调查来源时禁止恢复。
    raise RecoveryNotNeededError(
        "F04 plan has no confirmed source trace"
    )
    

def approve_recovery_plan(
    plan_id: UUID,
) -> RecoveryPlan:
    """审批恢复计划，并检查 F04 证据的可信性。"""
    # 1. 查询恢复计划。
    current = find_recovery_plan(plan_id)

    if current is None:
        raise RecoveryPlanNotFoundError(str(plan_id))

    # 2. 只有等待审批的计划才能被批准。
    if current.status != "pending_approval":
        raise RecoveryPlanNotPendingError(
            f"Plan cannot be approved from status "
            f"'{current.status}'"
        )

    # 3. F04 恢复计划必须重新验证调查证据。
    if current.action == ORDER_CONFIG_RECOVERY_ACTION:

        try:
            _confirmed_order_config_plan_evidence(
                current
            )

        except (
            RecoveryNotNeededError,
            IncidentNotFoundError,
        ) as exc:
            raise RecoveryPlanNotPendingError(
                str(exc)
            ) from exc

    # 4. 原子化完成审批状态转换。
    plan, updated = approve_pending_plan(plan_id)

    if plan is None:
        raise RecoveryPlanNotFoundError(str(plan_id))

    if not updated:
        raise RecoveryPlanNotPendingError(
            f"Plan cannot be approved from status "
            f"'{plan.status}'"
        )

    return plan


def execute_recovery_plan(
    plan_id: UUID,
    worker_client: InventoryWorkerClient,
    order_client: OrderApiClient | None = None,
) -> RecoveryPlan:
    current = find_recovery_plan(plan_id)
    if current is None:
        raise RecoveryPlanNotFoundError(str(plan_id))

    if current.action == ORDER_CONFIG_RECOVERY_ACTION:
        # F04: approval and source evidence are required before claiming execution.
        if (
            current.status != "approved"
            or current.affected_service != "order-api"
            or order_client is None
        ):
            raise RecoveryPlanNotExecutableError(
                "F04 recovery requires explicit approval and an Order API adapter"
            )

         # 根据计划实际来源重新校验 F04 恢复证据。
        try:
            evidence = _confirmed_order_config_plan_evidence(
                current
            )

        except (
            RecoveryNotNeededError,
            IncidentNotFoundError,
        ) as exc:
            raise RecoveryPlanNotExecutableError(
                str(exc)
            ) from exc

        # Validate the CAS inputs before claiming the plan, so malformed evidence
        # cannot leave it stuck in executing without making a request.
        try:
            faulty_at = datetime.fromisoformat(evidence["faulty_changed_at"])
            rollback_at = datetime.fromisoformat(evidence["rollback_changed_at"])
            if faulty_at.utcoffset() is None or rollback_at.utcoffset() is None or rollback_at > faulty_at:
                raise ValueError("Invalid revision timestamps")
        except (KeyError, TypeError, ValueError) as exc:
            raise RecoveryPlanNotExecutableError("Invalid F04 revision timestamps") from exc

        task = partial(
            order_client.rollback_config,
            expected_version=evidence["faulty_version"],
            expected_changed_at=evidence["faulty_changed_at"],
            rollback_version=evidence["rollback_version"],
            rollback_changed_at=evidence["rollback_changed_at"],
        )
        plan, claimed = claim_order_config_recovery(plan_id)

    elif current.affected_service == "order-api" and current.action == ORDER_POOL_RECOVERY_ACTION:
        if current.status != "approved" or order_client is None:
            raise RecoveryPlanNotExecutableError("F02 recovery requires explicit approval and an Order API adapter")
        source_run = find_order_recovery_source(plan_id)
        if source_run is None:
            raise RecoveryPlanNotExecutableError("F02 plan has no confirmed source trace")
        try:
            evidence = _confirmed_order_evidence(current.incident_id, source_run)
        except RecoveryNotNeededError as exc:
            raise RecoveryPlanNotExecutableError(str(exc)) from exc
        plan, claimed = claim_order_recovery(plan_id)
        task = partial(
            order_client.release_pool_reservations,
            expected_capacity=evidence["capacity"],
            expected_reserved_slots=evidence["reserved_slots"],
        )
    else:
        plan, claimed = claim_worker_recovery(plan_id)
        if current.action == "restore_worker_processing_config":
            task = worker_client.restore_processing_config
        else:
            task = worker_client.resume_consumption

    if plan is None:
        raise RecoveryPlanNotFoundError(str(plan_id))
    if not claimed:
        raise RecoveryPlanNotExecutableError(
            f"Plan cannot be executed from status '{plan.status}' "
            f"for action '{plan.action}' on '{plan.affected_service}'"
        )

    try:
        run_operation(
            operation=plan.action,
            task=task,
            raise_on_error=True,
            on_finish=partial(save_run, plan_id=plan_id),
        )
    except (URLError, TimeoutError, ValueError, RuntimeError) as exc:
        finish_worker_recovery(plan_id, "execution_unknown")
        raise RecoveryExecutionUnknownError(
            f"Recovery could not be confirmed for action '{plan.action}'"
        ) from exc

    finish_worker_recovery(plan_id, "executed")
    return replace(plan, status="executed")


def reconcile_interrupted_recovery(plan_id: UUID) -> RecoveryPlan:
    """在原执行进程停止后，根据已保存的 Run 核对中断计划。"""
    plan = find_recovery_plan(plan_id)
    if plan is None:
        raise RecoveryPlanNotFoundError(str(plan_id))

    # 已经核对过的计划，重复查询时直接返回。
    if plan.status in ("executed", "execution_unknown"):
        return plan

    if plan.status != "executing":
        raise RecoveryPlanNotExecutableError(
            f"Plan cannot be reconciled from status '{plan.status}'"
        )

    run = find_recovery_run(plan_id)
    final_status = (
        "executed"
        if run is not None and run.status == RunStatus.SUCCEEDED
        else "execution_unknown"
    )

    finish_worker_recovery(plan_id, final_status)
    return replace(plan, status=final_status)
