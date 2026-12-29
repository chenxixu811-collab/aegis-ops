from pydantic import JsonValue

from math import isfinite

from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Literal

from aegis.harness.runtime import AgentLoopResult

from ..domain import (
    BacklogDiagnosis,
    Incident,
    WorkerSlowdownDiagnosis,
    WORKER_SLOW_MEAN_DURATION_SECONDS,
    OrderPoolDiagnosis,
    OrderConfigDiagnosis,
)


def approve_resume_proposal(
    incident: Incident,
    run: AgentLoopResult,
) -> BacklogDiagnosis | None:
    """证据足以支持恢复时，返回供建单使用的诊断。"""
    diagnosis = run.diagnosis
    if run.status != "completed" or diagnosis is None:
        return None
    if (
        diagnosis.suggested_action != "resume_worker"
        or incident.affected_service != "inventory-worker"
    ):
        return None
    observed = _read_cited_evidence(incident, run)
    if observed is None:
        return None

    pending = observed.get("read_pending_tasks")
    paused = observed.get("read_consumption_paused")
    if type(pending) is not int or pending <= 0 or paused is not True:
        return None

    return BacklogDiagnosis(
        incident_id=incident.incident_id,
        affected_service=incident.affected_service,
        pending_tasks=pending,
        consumption_paused=True,
        recommend_resume=True,
    )


def _read_cited_evidence(
    incident: Incident,
    run: AgentLoopResult,
) -> dict[str, JsonValue] | None:
    """按工具名返回本次事故中引用的有效工具结果。"""
    diagnosis = run.diagnosis
    if diagnosis is None:
        return None

    calls_by_id = {call.call_id: call for call in run.tool_calls}
    results_by_id = {result.call_id: result for result in run.tool_results}
    if (
        len(calls_by_id) != len(run.tool_calls)
        or len(results_by_id) != len(run.tool_results)
    ):
        return None

    observed: dict[str, JsonValue] = {}
    for call_id in diagnosis.evidence_call_ids:
        call = calls_by_id.get(call_id)
        result = results_by_id.get(call_id)

        if call is None or result is None or result.error is not None:
            return None
        if call.arguments.get("service") != incident.affected_service:
            return None
        if call.name in observed:
            return None

        observed[call.name] = result.output

    return observed


def approve_processing_config_proposal(
    incident: Incident,
    run: AgentLoopResult,
) -> WorkerSlowdownDiagnosis | None:
    diagnosis = run.diagnosis
    if (
        run.status != "completed"
        or diagnosis is None
        or diagnosis.suggested_action != "restore_worker_processing_config"
        or incident.affected_service != "inventory-worker"
    ):
        return None

    observed = _read_cited_evidence(incident, run)
    if observed is None:
        return None

    pending = observed.get("read_pending_tasks")
    paused = observed.get("read_consumption_paused")
    stats = observed.get("read_task_processing_stats")

    if type(pending) is not int or pending <= 0 or paused is not False:
        return None
    if not isinstance(stats, dict) or stats.get("window_seconds") != 60:
        return None

    rate = stats.get("completion_rate_tasks_per_second")
    mean = stats.get("mean_duration_seconds")
    if type(rate) not in (int, float) or not isfinite(rate) or rate <= 0:
        return None
    if type(mean) not in (int, float) or not isfinite(mean) or mean < WORKER_SLOW_MEAN_DURATION_SECONDS:
        return None

    return WorkerSlowdownDiagnosis(
        pending_tasks=pending,
        completion_rate_tasks_per_second=float(rate),
        mean_duration_seconds=float(mean),
    )
    
def _parse_evidence_time(value: JsonValue) -> datetime | None:
    """解析工具证据中的带时区时间戳。"""

    if not isinstance(value, str):
        return None

    try:
        timestamp = datetime.fromisoformat(value)

    except ValueError:
        return None

    if timestamp.tzinfo is None:
        return None

    return timestamp.astimezone(timezone.utc)

def _read_recent_window(
    evidence: dict[str, JsonValue],
    now: datetime,
) -> tuple[datetime, datetime] | None:
    """校验证据观察窗口及其时效性。"""

    started_at = _parse_evidence_time(
        evidence.get("started_at")
    )

    ended_at = _parse_evidence_time(
        evidence.get("ended_at")
    )

    if started_at is None or ended_at is None:
        return None

    duration = (ended_at - started_at).total_seconds()

    if not 45 <= duration <= 60:
        return None

    age = (now - ended_at).total_seconds()

    if not 0 <= age <= 30:
        return None

    return started_at, ended_at

def verify_order_pool_diagnosis(
    incident: Incident,
    run: AgentLoopResult,
) -> OrderPoolDiagnosis | None:
    """根据真实工具证据确认模拟连接池耗尽故障。"""

    diagnosis = run.diagnosis

    if (
        run.status != "completed"
        or diagnosis is None
        or incident.affected_service != "order-api"
        or diagnosis.suggested_action is not None
    ):
        return None

    # 1. 验证模型引用的工具调用证据。
    observed = _read_cited_evidence(incident, run)

    if observed is None:
        return None

    pool = observed.get("read_connection_pool")
    requests = observed.get("read_order_requests")
    wait = observed.get("read_pool_wait")
    logs = observed.get("analyze_service_logs")

    if (
        not isinstance(pool, dict)
        or not isinstance(requests, dict)
        or not isinstance(wait, dict)
        or not isinstance(logs, dict)
    ):
        return None

    for evidence in (pool, requests, wait, logs):
        if evidence.get("service") != incident.affected_service:
            return None

    # 2. 校验当前连接池状态。
    capacity = pool.get("capacity")
    active = pool.get("active")
    reserved = pool.get("reserved")
    available = pool.get("available")

    if (
        type(capacity) is not int
        or type(active) is not int
        or type(reserved) is not int
        or type(available) is not int
    ):
        return None

    if (
        capacity <= 0
        or active < 0
        or reserved <= 0
        or available != 0
        or active + reserved + available != capacity
    ):
        return None

    # 3. 校验实际业务请求失败证据。
    failed = requests.get("pool_exhausted_count")

    if type(failed) is not int or failed <= 0:
        return None

    # 4. 校验连接获取超时证据。
    timeout_count = wait.get("timeout_count")
    mean_timeout = wait.get("mean_timeout_wait_seconds")

    if type(timeout_count) is not int or timeout_count <= 0:
        return None

    if (
        type(mean_timeout) not in (int, float)
        or not isfinite(mean_timeout)
        or mean_timeout < 0.2
    ):
        return None

    # 5. 校验真实业务日志证据。
    if logs.get("source_type") != "live_snapshot":
        return None

    events = logs.get("event_counts")

    if not isinstance(events, dict):
        return None

    exhausted_events = events.get("connection_pool_exhausted")
    timeout_events = events.get("pool_wait_timeout")

    if (
        type(exhausted_events) is not int
        or exhausted_events <= 0
        or type(timeout_events) is not int
        or timeout_events <= 0
    ):
        return None

    # 6. 校验证据是否足够新鲜且具有共同观察时间。
    now = datetime.now(timezone.utc)

    pool_time = _parse_evidence_time(pool.get("sampled_at"))

    if pool_time is None:
        return None

    pool_age = (now - pool_time).total_seconds()

    if not 0 <= pool_age <= 30:
        return None

    request_window = _read_recent_window(requests, now)
    wait_window = _read_recent_window(wait, now)
    log_window = _read_recent_window(logs, now)

    if (
        request_window is None
        or wait_window is None
        or log_window is None
    ):
        return None

    windows = (
        request_window,
        wait_window,
        log_window,
    )

    overlap_start = max(window[0] for window in windows)
    overlap_end = min(window[1] for window in windows)

    overlap_seconds = (
        overlap_end - overlap_start
    ).total_seconds()

    if overlap_seconds < 30:
        return None

    # 7. 返回经过校验的诊断对象。
    return OrderPoolDiagnosis(
        incident_id=incident.incident_id,
        affected_service=incident.affected_service,
        capacity=capacity,
        reserved_slots=reserved,
        pool_exhausted_count=failed,
        timeout_count=timeout_count,
        mean_timeout_wait_seconds=float(mean_timeout),
        log_exhausted_count=exhausted_events,
        evidence_call_ids=diagnosis.evidence_call_ids,
        verified_at=now,
    )

F04PolicyIssue = Literal[
    "invalid_investigation",
    "insufficient_evidence",
    "invalid_history",
    "invalid_time_evidence",
    "stale_evidence",
    "configuration_not_faulty",
    "no_healthy_rollback",
    "version_conflict",
    "configuration_conflict",
    "insufficient_business_errors",
    "invalid_pool_snapshot",
    "concurrent_pool_fault",
    "invalid_log_evidence",
    "window_overlap_insufficient",
    "log_metric_conflict",
    "insufficient_log_evidence",
]


@dataclass(frozen=True)
class F04PolicyReport:
    """F04 确定性业务证据验证报告。"""

    verified_diagnosis: OrderConfigDiagnosis | None = None

    reason: F04PolicyIssue | None = None

    evidence_call_ids: tuple[str, ...] = ()

    @property
    def confirmed(self) -> bool:
        """判断故障是否得到确定性确认。"""
        return (
            self.verified_diagnosis is not None
            and self.reason is None
        )
        

def audit_order_config_diagnosis(
    incident: Incident,
    run: AgentLoopResult,
) -> F04PolicyReport:
    """验证 F04 证据一致性并返回结构化报告。"""

    diagnosis = run.diagnosis

    def reject(
        reason: F04PolicyIssue,
        *sources: str,
    ) -> F04PolicyReport:
        """记录拒绝原因以及相关证据 ID。"""

        cited_ids = (
            set(diagnosis.evidence_call_ids)
            if diagnosis is not None
            else set()
        )

        return F04PolicyReport(
            reason=reason,
            evidence_call_ids=tuple(
                call.call_id
                for call in run.tool_calls
                if call.name in sources
                and call.call_id in cited_ids
            ),
        )

    # 1. 校验调查状态及服务范围。
    if (
        run.status != "completed"
        or diagnosis is None
        or diagnosis.suggested_action is not None
        or incident.affected_service != "order-api"
    ):
        return reject("invalid_investigation")

    observed = _read_cited_evidence(
        incident,
        run,
    )

    history_tool = "read_order_config_history"
    metrics_tool = "read_order_config_metrics"
    pool_tool = "read_connection_pool"
    log_tool = "analyze_service_logs"

    required = {
        history_tool,
        metrics_tool,
        pool_tool,
        log_tool,
    }

    if observed is None or set(observed) != required:
        return reject("insufficient_evidence")

    history_evidence = observed[history_tool]
    metrics = observed[metrics_tool]
    pool = observed[pool_tool]
    logs = observed[log_tool]

    if not all(
        isinstance(item, dict)
        and item.get("service") == "order-api"
        for item in (
            history_evidence, metrics, pool, logs
        )
    ):
        return reject("insufficient_evidence")

    assert isinstance(history_evidence, dict)
    assert isinstance(metrics, dict)
    assert isinstance(pool, dict)
    assert isinstance(logs, dict)

    # 所有证据使用同一个验证时刻。
    now = datetime.now(timezone.utc)

    # 2. 校验配置历史。
    history = history_evidence.get("history")
    version = history_evidence.get("current_version")

    observed_at = _parse_evidence_time(
        history_evidence.get("observed_at")
    )

    if (
        not isinstance(history, list)
        or len(history) < 2
        or type(version) is not int
        or version != len(history)
    ):
        return reject("invalid_history", history_tool)

    if observed_at is None or observed_at > now:
        return reject("invalid_time_evidence", history_tool)

    if (now - observed_at).total_seconds() > 30:
        return reject("stale_evidence", history_tool)

    timestamps = []

    for index, revision in enumerate(history, start=1):
        if (
            not isinstance(revision, dict)
            or type(revision.get("version")) is not int
            or revision["version"] != index
            or revision.get("dispatch_target") not in (
                "inventory-worker",
                "unavailable-worker",
            )
        ):
            return reject("invalid_history", history_tool)

        changed_at = _parse_evidence_time(
            revision.get("changed_at")
        )

        if (
            changed_at is None
            or changed_at > observed_at
            or (
                timestamps
                and changed_at < timestamps[-1]
            )
        ):
            return reject("invalid_time_evidence", history_tool)

        timestamps.append(changed_at)

    current, previous = history[-1], history[-2]

    if current["dispatch_target"] != "unavailable-worker":
        return reject("configuration_not_faulty", history_tool)

    if previous["dispatch_target"] != "inventory-worker":
        return reject("no_healthy_rollback", history_tool)

    faulty_changed_at = timestamps[-1]
    rollback_changed_at = timestamps[-2]

    # 3. 检查指标与配置历史是否一致。
    if (
        type(metrics.get("version")) is not int
        or metrics["version"] != version
    ):
        return reject(
            "version_conflict",
            history_tool,
            metrics_tool,
        )

    if metrics.get("dispatch_config_valid") is not False:
        return reject(
            "configuration_conflict",
            history_tool,
            metrics_tool,
        )

    total = metrics.get("config_error_count")
    failed = metrics.get("current_version_error_count")

    if (
        type(total) is not int
        or type(failed) is not int
        or not 0 < failed <= total
    ):
        return reject(
            "insufficient_business_errors",
            metrics_tool,
        )

    window = _read_recent_window(metrics, now)

    if window is None:
        ended_at = _parse_evidence_time(
            metrics.get("ended_at")
        )

        if (
            ended_at is not None
            and (now - ended_at).total_seconds() > 30
        ):
            return reject(
                "stale_evidence", metrics_tool
            )

        return reject(
            "invalid_time_evidence", metrics_tool
        )

    first_sample = _parse_evidence_time(
        metrics.get("current_version_first_sample_at")
    )

    if (
        first_sample is None
        or not window[0] <= first_sample <= window[1]
        or faulty_changed_at > first_sample
    ):
        return reject(
            "invalid_time_evidence",
            history_tool,
            metrics_tool,
        )

    # 4. 验证连接池，排除并发故障。
    pool_time = _parse_evidence_time(
        pool.get("sampled_at")
    )

    capacity, active, reserved, available = (
        pool.get(key)
        for key in (
            "capacity", "active", "reserved", "available"
        )
    )

    if (
        any(
            type(value) is not int
            for value in (
                capacity, active, reserved, available
            )
        )
        or capacity <= 0
        or active < 0
        or reserved < 0
        or available < 0
        or active + reserved + available != capacity
    ):
        return reject(
            "invalid_pool_snapshot", pool_tool
        )

    if reserved != 0 or available <= 0:
        return reject(
            "concurrent_pool_fault", pool_tool
        )

    if (
        pool_time is None
        or pool_time > now
        or pool_time < faulty_changed_at
    ):
        return reject(
            "invalid_time_evidence",
            history_tool,
            pool_tool,
        )

    if (now - pool_time).total_seconds() > 30:
        return reject("stale_evidence", pool_tool)

    # 5. 校验日志来源及时间窗口。
    log_window = _read_recent_window(logs, now)

    events = logs.get("event_counts")
    config_events = logs.get("config_events")

    if (
        logs.get("source_type") != "live_snapshot"
        or not isinstance(events, dict)
        or not isinstance(config_events, list)
    ):
        return reject("invalid_log_evidence", log_tool)

    if log_window is None:
        ended_at = _parse_evidence_time(
            logs.get("ended_at")
        )

        if (
            ended_at is not None
            and (now - ended_at).total_seconds() > 30
        ):
            return reject("stale_evidence", log_tool)

        return reject("invalid_time_evidence", log_tool)

    if any(
        type(events.get(key, 0)) is not int
        or events.get(key, 0) != 0
        for key in (
            "connection_pool_exhausted",
            "pool_wait_timeout",
        )
    ):
        return reject(
            "concurrent_pool_fault",
            pool_tool,
            log_tool,
        )

    # 6. 计算指标与日志窗口的交集。
    overlap_start = max(
        window[0], log_window[0]
    )

    overlap_end = min(
        window[1], log_window[1]
    )

    overlap_seconds = (
        overlap_end - overlap_start
    ).total_seconds()

    if overlap_seconds < 30:
        return reject(
            "window_overlap_insufficient",
            metrics_tool,
            log_tool,
        )

    # 7. 验证当前版本对应的真实错误日志。
    matched = 0
    error_records = 0

    for entry in config_events:
        if not isinstance(entry, dict):
            return reject("invalid_log_evidence", log_tool)

        event_time = _parse_evidence_time(
            entry.get("timestamp")
        )

        event_version = entry.get("config_version")

        if (
            event_time is None
            or not log_window[0] <= event_time <= log_window[1]
        ):
            return reject("invalid_time_evidence", log_tool)

        if (
            type(event_version) is not int
            or not 1 <= event_version <= version
        ):
            return reject(
                "version_conflict",
                history_tool,
                log_tool,
            )

        if entry.get("event") == "invalid_dispatch_target":
            error_records += 1

            if entry.get("dispatch_target") != "unavailable-worker":
                return reject(
                    "configuration_conflict", log_tool
                )

            if (
                event_version == version
                and max(first_sample, overlap_start)
                < event_time <= overlap_end
            ):
                matched += 1

        elif entry.get("event") == "configuration_changed":
            if (
                event_version == version
                and entry.get("dispatch_target")
                != "unavailable-worker"
            ):
                return reject(
                    "configuration_conflict",
                    history_tool,
                    log_tool,
                )

        else:
            return reject("invalid_log_evidence", log_tool)

    log_error_count = events.get(
        "invalid_dispatch_target"
    )

    if (
        type(log_error_count) is not int
        or log_error_count != error_records
        or matched > failed
    ):
        return reject(
            "log_metric_conflict",
            metrics_tool,
            log_tool,
        )

    if matched <= 0:
        return reject(
            "insufficient_log_evidence",
            log_tool,
        )

    # 8. 所有证据通过，确认 F04 根因。
    verified = OrderConfigDiagnosis(
        incident_id=incident.incident_id,
        affected_service=incident.affected_service,
        faulty_version=version,
        faulty_changed_at=faulty_changed_at,
        rollback_version=version - 1,
        rollback_changed_at=rollback_changed_at,
        current_version_error_count=failed,
        log_error_count=matched,
        evidence_call_ids=diagnosis.evidence_call_ids,
        verified_at=now,
    )

    return F04PolicyReport(
        verified_diagnosis=verified,
        evidence_call_ids=diagnosis.evidence_call_ids,
    )


def verify_order_config_diagnosis(
    incident: Incident,
    run: AgentLoopResult,
) -> OrderConfigDiagnosis | None:
    """兼容原有 F04 确定性验证接口。"""

    report = audit_order_config_diagnosis(
        incident,
        run,
    )

    return report.verified_diagnosis