"""恢复后的指标采样、处理速度比较与恢复结果验证。"""

# Python 标准库
from datetime import datetime, timezone
from math import isfinite
from uuid import UUID

# Harness 核心模块
from aegis.harness.state import RunStatus

# 业务领域模型
from ..domain import (
    RecoveryPlan,
    RecoveryVerification,
    OrderRecoveryVerification,
    OrderConfigRecoveryVerification,
    WORKER_SLOW_MEAN_DURATION_SECONDS,
)

# 恢复动作定义
from ..domain.recovery import (
    ORDER_POOL_RECOVERY_ACTION,
    ORDER_CONFIG_RECOVERY_ACTION,
)

# 指标读取接口
from ..metrics import (
    MetricsReader,
    WorkerProcessingSnapshotReader,
    OrderIncidentMetricsReader,
    OrderConfigMetricsReader,
)

# 外部服务适配器与日志读取器
from ..adapters.order_config import OrderConfigReader
from ..log_analysis.recent_log_reader import RecentLogReader

# 数据持久化接口
from ..repository import (
    find_processing_verification_baseline,
    save_processing_verification_baseline,
    find_recovery_plan,
    find_recovery_run,
    save_recovery_verification,
    find_order_recovery_source,
    save_order_recovery_verification,
    find_order_config_agent_trace,
    find_order_config_recovery_source,
    save_order_config_recovery_verification,
    find_order_config_multi_agent_recovery_source,
    find_f04_multi_agent_trace,
)

# 应用层异常
from .errors import (
    RecoveryPlanNotFoundError,
    RecoveryPlanNotVerifiableError,
    RecoveryNotNeededError,
)

from .recovery_service import (
    _validate_confirmed_order_config_multi_agent_trace,
)


def _verify_worker_processing(plan: RecoveryPlan, metrics: MetricsReader) -> str:
    run = find_recovery_run(plan.plan_id)
    if (
        plan.status != "executed"
        or run is None
        or run.status != RunStatus.SUCCEEDED
        or run.finished_at is None
    ):
        raise RecoveryPlanNotVerifiableError(
            "F03 verification requires a successful recovery run"
        )

    if not isinstance(metrics, WorkerProcessingSnapshotReader):
        raise LookupError("The metrics reader cannot read processing snapshots")

    current = metrics.get_task_processing_snapshot(plan.affected_service)
    if current.sampled_at <= run.finished_at:
        raise LookupError("Waiting for a scrape after the recovery finished")
    if current.histogram_created_at is None:
        raise LookupError("The processing histogram creation time is missing")

    baseline = find_processing_verification_baseline(plan.plan_id)
    if baseline is None:
        if save_processing_verification_baseline(plan.plan_id, current):
            return "waiting_for_samples"

        # Another request saved the baseline first.
        baseline = find_processing_verification_baseline(plan.plan_id)
        if baseline is None:
            raise LookupError("The processing baseline is unavailable")

    if (
        baseline.sampled_at <= run.finished_at
        or baseline.histogram_created_at != current.histogram_created_at
    ):
        raise LookupError("The processing snapshots cannot be compared")

    if current.sampled_at <= baseline.sampled_at:
        return "waiting_for_samples"

    completed = current.completed_tasks - baseline.completed_tasks
    duration = current.total_processing_seconds - baseline.total_processing_seconds
    if completed < 0 or duration < 0:
        raise LookupError("The processing counters decreased")
    if completed == 0:
        return "waiting_for_samples"

    mean_duration = duration / completed
    if mean_duration >= WORKER_SLOW_MEAN_DURATION_SECONDS:
        return "still_slow"
    return "recovered"


def verify_recovery_plan(
    plan_id: UUID,
    metrics: MetricsReader,
) -> RecoveryVerification:
    plan = find_recovery_plan(plan_id)
    if plan is None:
        raise RecoveryPlanNotFoundError(str(plan_id))

    if plan.affected_service != "inventory-worker":
        raise RecoveryPlanNotVerifiableError("Order recovery requires its own verification workflow")

    # 当前指标可以辅助核对超时结果，计划仍保留原来的执行状态。
    if plan.status not in ("executed", "execution_unknown"):
        raise RecoveryPlanNotVerifiableError(
            f"Plan cannot be verified from status '{plan.status}'"
        )
    processing_outcome = None
    if plan.action == "restore_worker_processing_config":
        processing_outcome = _verify_worker_processing(plan, metrics)

    # 从同一张工单确定要检查的服务。
    pending_tasks = metrics.get_pending_tasks(plan.affected_service)
    paused = metrics.is_consumption_paused(plan.affected_service)

    if paused:
        outcome = "still_paused"
    elif processing_outcome is not None:
        outcome = processing_outcome
    elif pending_tasks > 0:
        outcome = "draining"
    else:
        outcome = "recovered"

    result = RecoveryVerification(
        plan_id=plan.plan_id,
        affected_service=plan.affected_service,
        pending_tasks=pending_tasks,
        consumption_paused=paused,
        outcome=outcome,
        checked_at=datetime.now(timezone.utc),
    )
    save_recovery_verification(result)
    return result


def verify_order_recovery_plan(
    plan_id: UUID, metrics: OrderIncidentMetricsReader,
) -> OrderRecoveryVerification:
    """Require fresh post-execution metrics and actual successful requests for F02."""
    plan = find_recovery_plan(plan_id)
    if plan is None:
        raise RecoveryPlanNotFoundError(str(plan_id))
    if (
        plan.affected_service != "order-api" or plan.action != ORDER_POOL_RECOVERY_ACTION
        or plan.status != "executed" or find_order_recovery_source(plan_id) is None
    ):
        raise RecoveryPlanNotVerifiableError("F02 verification requires an executed source-bound plan")
    run = find_recovery_run(plan_id)
    if run is None or run.status != RunStatus.SUCCEEDED or run.finished_at is None:
        raise RecoveryPlanNotVerifiableError("F02 verification requires a successful execution record")

    pool = metrics.get_connection_pool_snapshot("order-api")
    requests = metrics.get_order_request_window("order-api")
    wait = metrics.get_connection_pool_wait_window("order-api")
    now = datetime.now(timezone.utc)
    if (
        any(not 0 <= (now - stamp).total_seconds() <= 30 for stamp in (
            pool.sampled_at, requests.ended_at, wait.ended_at,
        ))
        or not 45 <= requests.observed_seconds <= 60
        or not 45 <= wait.observed_seconds <= 60
        or (min(requests.ended_at, wait.ended_at)
            - max(requests.started_at, wait.started_at)).total_seconds() < 30
    ):
        raise LookupError("Order verification requires fresh, overlapping metric windows")

    if (
        pool.sampled_at <= run.finished_at
        or requests.started_at <= run.finished_at
        or wait.started_at <= run.finished_at
    ):
        outcome = "waiting_for_samples"
    elif (
        pool.reserved != 0 or pool.available <= 0
        or pool.capacity <= 0 or pool.active < 0
        or pool.active + pool.reserved + pool.available != pool.capacity
        or requests.pool_exhausted_count != 0 or requests.other_error_count != 0
        or wait.timeout_count != 0
    ):
        outcome = "not_recovered"
    elif requests.success_count <= 0 or wait.acquired_count <= 0:
        outcome = "waiting_for_samples"
    elif (
        wait.mean_acquired_wait_seconds is None
        or not isfinite(wait.mean_acquired_wait_seconds)
        or not 0 <= wait.mean_acquired_wait_seconds < 0.2
    ):
        outcome = "not_recovered"
    else:
        outcome = "recovered"

    result = OrderRecoveryVerification(
        plan_id=plan_id, affected_service=plan.affected_service,
        outcome=outcome, checked_at=now, pool=pool, requests=requests, wait=wait,
    )
    save_order_recovery_verification(result)
    return result


def _read_order_config_verification_evidence(
    plan: RecoveryPlan,
) -> dict:
    """读取独立恢复验证所需的原始 F04 诊断证据。"""

    # 1. 查询两种可能的调查来源。
    agent_run_id = find_order_config_recovery_source(
        plan.plan_id
    )

    coordinator_run_id = (
        find_order_config_multi_agent_recovery_source(
            plan.plan_id
        )
    )

    # 2. 拒绝存在双重调查来源的计划。
    if (
        agent_run_id is not None
        and coordinator_run_id is not None
    ):
        raise RecoveryPlanNotVerifiableError(
            "Conflicting F04 recovery sources"
        )

    # 3. 读取 Single-Agent 历史诊断记录。
    if agent_run_id is not None:
        trace = find_order_config_agent_trace(
            plan.incident_id,
            agent_run_id,
        )

        if (
            not isinstance(trace, dict)
            or trace.get("confirmed") is not True
            or trace.get("status") != "completed"
        ):
            raise RecoveryPlanNotVerifiableError(
                "F04 source diagnosis is unavailable"
            )

        evidence = trace.get("verified_diagnosis")

    # 4. 读取 Multi-Agent 历史诊断记录。
    elif coordinator_run_id is not None:
        try:
            trace = find_f04_multi_agent_trace(
                plan.incident_id,
                coordinator_run_id,
            )

            evidence, _ = (
                _validate_confirmed_order_config_multi_agent_trace(
                    plan.incident_id,
                    coordinator_run_id,
                    trace,
                )
            )

        except (
            RecoveryNotNeededError,
            TypeError,
            ValueError,
        ) as exc:
            raise RecoveryPlanNotVerifiableError(
                str(exc)
            ) from exc

    else:
        raise RecoveryPlanNotVerifiableError(
            "F04 source trace is missing"
        )

    # 5. 校验历史证据归属。
    if (
        not isinstance(evidence, dict)
        or evidence.get("incident_id") != str(plan.incident_id)
        or evidence.get("affected_service") != "order-api"
    ):
        raise RecoveryPlanNotVerifiableError(
            "Invalid F04 diagnosis"
        )

    # 6. 校验原始配置版本关系。
    faulty_version = evidence.get("faulty_version")
    rollback_version = evidence.get("rollback_version")

    if (
        type(faulty_version) is not int
        or type(rollback_version) is not int
        or rollback_version < 1
        or rollback_version != faulty_version - 1
    ):
        raise RecoveryPlanNotVerifiableError(
            "Invalid F04 verification version"
        )

    # 7. 校验历史配置变更时间。
    try:
        faulty_at = datetime.fromisoformat(
            evidence["faulty_changed_at"]
        )

        rollback_at = datetime.fromisoformat(
            evidence["rollback_changed_at"]
        )

        if (
            faulty_at.utcoffset() is None
            or rollback_at.utcoffset() is None
            or rollback_at > faulty_at
        ):
            raise ValueError(
                "Invalid revision timestamps"
            )

    except (KeyError, TypeError, ValueError) as exc:
        raise RecoveryPlanNotVerifiableError(
            "Invalid F04 verification timestamps"
        ) from exc

    return evidence

def verify_order_config_recovery_plan(
    plan_id: UUID,
    metrics: OrderConfigMetricsReader,
    config_reader: OrderConfigReader,
    log_reader: RecentLogReader,
) -> OrderConfigRecoveryVerification:
    """验证配置回滚后服务及订单分发是否真正恢复。"""

    # 1. 校验恢复计划。
    plan = find_recovery_plan(plan_id)

    if plan is None:
        raise RecoveryPlanNotFoundError(str(plan_id))

    if (
        plan.affected_service != "order-api"
        or plan.action != ORDER_CONFIG_RECOVERY_ACTION
        or plan.status != "executed"
    ):
        raise RecoveryPlanNotVerifiableError(
            "F04 verification requires an executed plan"
        )

    # 2. 必须存在成功执行的 Harness Run。
    run = find_recovery_run(plan_id)

    if (
        run is None
        or run.status != RunStatus.SUCCEEDED
        or run.operation != ORDER_CONFIG_RECOVERY_ACTION
        or run.finished_at is None
    ):
        raise RecoveryPlanNotVerifiableError(
            "F04 requires a successful execution record"
        )

    # 3. 读取可信的 Single-Agent 或 Multi-Agent 历史诊断。
    evidence = _read_order_config_verification_evidence(
        plan
    )

    # 配置回滚会创建一个新的配置版本。
    expected_version = evidence["faulty_version"] + 1

    # 4. 重新收集真实指标与业务日志。
    config = metrics.get_order_config_window("order-api")

    pool = metrics.get_connection_pool_snapshot("order-api")

    logs = log_reader.analyze_service_logs("order-api")

    history_evidence = config_reader.read_order_config_history(
        "order-api"
    )

    now = datetime.now(timezone.utc)

    # 5. 检查业务日志来源及观测时间。
    if (
        logs.get("source_type") != "live_snapshot"
        or logs.get("service") != "order-api"
    ):
        raise LookupError("Live order logs are required")

    log_started_at = datetime.fromisoformat(logs["started_at"])
    log_ended_at = datetime.fromisoformat(logs["ended_at"])

    events = logs["event_counts"]

    dispatch_success_count = events.get("order_dispatched", 0)
    request_failure_count = events.get("request_failed", 0)

    # 6. 校验配置历史和真实回滚版本。
    history = history_evidence["history"]

    current = history[-1]

    history_matches = (
        len(history) >= 3
        and current["version"] == expected_version
        and current["dispatch_target"] == "inventory-worker"
        and history[-2]["version"] == evidence["faulty_version"]
        and history[-2]["dispatch_target"] == "unavailable-worker"
        and datetime.fromisoformat(history[-2]["changed_at"])
            == datetime.fromisoformat(evidence["faulty_changed_at"])
        and history[-3]["version"] == evidence["rollback_version"]
        and history[-3]["dispatch_target"] == "inventory-worker"
        and datetime.fromisoformat(history[-3]["changed_at"])
            == datetime.fromisoformat(evidence["rollback_changed_at"])
        and run.started_at
            <= datetime.fromisoformat(current["changed_at"])
            <= run.finished_at
    )

    # 7. 要求指标与日志保持新鲜且相互重叠。
    if (
        any(
            not 0 <= (now - stamp).total_seconds() <= 30
            for stamp in (
                config.ended_at,
                pool.sampled_at,
                log_ended_at,
            )
        )
        or not 45 <= config.observed_seconds <= 60
        or not 45 <= (
            log_ended_at - log_started_at
        ).total_seconds() <= 60
        or (
            min(config.ended_at, log_ended_at)
            - max(config.started_at, log_started_at)
        ).total_seconds() < 30
    ):
        raise LookupError(
            "Fresh overlapping recovery evidence is required"
        )

    # 8. 根据确定性规则判断恢复结果。
    if not history_matches:
        outcome = "not_recovered"

    elif (
        config.started_at <= run.finished_at
        or pool.sampled_at <= run.finished_at
        or log_started_at <= run.finished_at
    ):
        outcome = "waiting_for_samples"

    elif (
        config.version != expected_version
        or not config.dispatch_config_valid
        or config.config_error_count != 0
        or config.current_version_error_count != 0
        or pool.capacity <= 0
        or pool.active < 0
        or pool.reserved != 0
        or pool.available <= 0
        or pool.active + pool.reserved + pool.available
            != pool.capacity
        or request_failure_count != 0
        or events.get("invalid_dispatch_target", 0) != 0
        or events.get("connection_pool_exhausted", 0) != 0
        or events.get("pool_wait_timeout", 0) != 0
    ):
        outcome = "not_recovered"

    elif dispatch_success_count <= 0:
        outcome = "waiting_for_samples"

    else:
        outcome = "recovered"

    # 9. 返回独立的恢复验证结果。
    result = OrderConfigRecoveryVerification(
        plan_id=plan_id,
        execution_run_id=run.run_id,
        affected_service="order-api",
        outcome=outcome,
        checked_at=now,
        expected_version=expected_version,
        observed_version=current["version"],
        history_matches=history_matches,
        config=config,
        pool=pool,
        log_started_at=log_started_at,
        log_ended_at=log_ended_at,
        dispatch_success_count=dispatch_success_count,
        request_failure_count=request_failure_count,
    )
    
     # 10. 保存验证结果。
    save_order_config_recovery_verification(result)

    return result
