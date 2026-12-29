from collections.abc import Callable

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from aegis.harness.tools import ToolRegistry

from ..adapters.order_config import OrderConfigReader
from ..domain import ConnectionPoolSnapshot, Incident
from ..metrics import (
    MetricsReader,
    WorkerProcessingMetricsReader,
    OrderIncidentMetricsReader,
    OrderConfigMetricsReader,
)
from ..log_analysis.log_reader import FixtureLogReader
from ..log_analysis.recent_log_reader import RecentLogReader

class ServiceMetricArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    service: str = Field(
        min_length=1,
        pattern=r"\S",
        description="The service affected by the incident",
    )


def build_incident_tool_registry(
    incident: Incident, metrics: MetricsReader
) -> ToolRegistry:
    """为单个事故注册模型可见的只读指标工具。"""
    registry = ToolRegistry()
    scope = {"service": incident.affected_service}
    registry.register_read_only(
        "read_pending_tasks",
        metrics.get_pending_tasks,
        description="Read the number of pending tasks for the incident service.",
        parameters=ServiceMetricArguments,
        scoped_arguments=scope,
    )
    registry.register_read_only(
        "read_consumption_paused",
        metrics.is_consumption_paused,
        description="Check whether the incident service has paused consumption.",
        parameters=ServiceMetricArguments,
        scoped_arguments=scope,
    )
    return registry


def register_task_processing_stats(
    registry: ToolRegistry,
    incident: Incident,
    metrics: WorkerProcessingMetricsReader,
) -> None:
    def read_task_processing_stats(service: str) -> dict[str, JsonValue]:
        rate = metrics.get_task_completion_rate(service)
        return {
            "window_seconds": 60,
            "completion_rate_tasks_per_second": rate,
            "mean_duration_seconds": (
                metrics.get_mean_task_duration_seconds(service)
                if rate > 0
                else None
            ),
        }

    registry.register_read_only(
        "read_task_processing_stats",
        read_task_processing_stats,
        description="Read recent task completion rate and mean processing time.",
        parameters=ServiceMetricArguments,
        scoped_arguments={"service": incident.affected_service},
    )
    
def register_log_analysis_tool(
    registry: ToolRegistry,
    incident: Incident,
    log_reader: FixtureLogReader,
) -> None:
    """为支持日志分析的事故注册只读日志工具。"""

    if incident.affected_service != "order-api":
        return

    registry.register_read_only(
        "analyze_service_logs",
        log_reader.analyze_service_logs,
        description=(
            "Analyze a predefined synthetic log sample "
            "for the incident service and return log "
            "level and event statistics."
        ),
        parameters=ServiceMetricArguments,
        scoped_arguments={
            "service": incident.affected_service,
        },
    )
    
def register_order_connection_pool_tool(
    registry: ToolRegistry,
    incident: Incident,
    read_snapshot: Callable[[str], ConnectionPoolSnapshot],
) -> None:
    """Register the shared, scoped Order API connection-pool reader."""
    if incident.affected_service != "order-api":
        return
    scope = {"service": incident.affected_service}

    def read_connection_pool(service: str) -> dict[str, JsonValue]:
        snapshot = read_snapshot(service)

        return {
            "service": service,
            "sampled_at": snapshot.sampled_at.isoformat(),
            "capacity": snapshot.capacity,
            "active": snapshot.active,
            "reserved": snapshot.reserved,
            "available": snapshot.available,
        }

    registry.register_read_only(
        "read_connection_pool",
        read_connection_pool,
        description=(
            "Read the current database connection pool capacity, "
            "active, reserved and available slots."
        ),
        parameters=ServiceMetricArguments,
        scoped_arguments=scope,
    )


def register_recent_order_log_tool(
    registry: ToolRegistry,
    incident: Incident,
    log_reader: RecentLogReader,
) -> None:
    """Register the shared, scoped live-snapshot log analysis tool."""
    if incident.affected_service != "order-api":
        return
    registry.register_read_only(
        "analyze_service_logs",
        log_reader.analyze_service_logs,
        description=(
            "Analyze a snapshot of the incident service's "
            "structured business logs from the last 60 seconds "
            "inside an isolated sandbox. Return log level and "
            "event counts. An empty snapshot does not establish "
            "that the service is healthy."
        ),
        parameters=ServiceMetricArguments,
        scoped_arguments={"service": incident.affected_service},
    )


def build_order_incident_tool_registry(
    incident: Incident,
    metrics: OrderIncidentMetricsReader,
    *,
    log_reader: RecentLogReader | None = None,
) -> ToolRegistry:
    """为 F02 订单服务事故注册只读调查工具。"""

    registry = ToolRegistry()

    # 不向其他服务的事故暴露订单服务工具。
    if incident.affected_service != "order-api":
        return registry

    scope = {"service": incident.affected_service}

    def read_order_requests(service: str) -> dict[str, JsonValue]:
        window = metrics.get_order_request_window(service)

        return {
            "service": service,
            "started_at": window.started_at.isoformat(),
            "ended_at": window.ended_at.isoformat(),
            "observed_seconds": window.observed_seconds,
            "success_count": window.success_count,
            "pool_exhausted_count": window.pool_exhausted_count,
            "other_error_count": window.other_error_count,
            "total_requests": window.total_requests,
            "pool_exhausted_ratio": window.pool_exhausted_ratio,
        }

    def read_pool_wait(service: str) -> dict[str, JsonValue]:
        window = metrics.get_connection_pool_wait_window(service)

        return {
            "service": service,
            "started_at": window.started_at.isoformat(),
            "ended_at": window.ended_at.isoformat(),
            "observed_seconds": window.observed_seconds,
            "acquired_count": window.acquired_count,
            "timeout_count": window.timeout_count,
            "mean_acquired_wait_seconds": (
                window.mean_acquired_wait_seconds
            ),
            "mean_timeout_wait_seconds": (
                window.mean_timeout_wait_seconds
            ),
        }

    register_order_connection_pool_tool(
        registry, incident, metrics.get_connection_pool_snapshot,
    )

    registry.register_read_only(
        "read_order_requests",
        read_order_requests,
        description=(
            "Read recent business request counts, including "
            "successful requests, connection pool exhaustion "
            "errors and other errors."
        ),
        parameters=ServiceMetricArguments,
        scoped_arguments=scope,
    )

    registry.register_read_only(
        "read_pool_wait",
        read_pool_wait,
        description=(
            "Read recent database connection acquisition counts "
            "and mean wait times for successful acquisitions "
            "and timeouts."
        ),
        parameters=ServiceMetricArguments,
        scoped_arguments=scope,
    )

    if log_reader is not None:
        register_recent_order_log_tool(registry, incident, log_reader)

    return registry
def register_order_config_history_tool(
    registry: ToolRegistry,
    incident: Incident,
    config_reader: OrderConfigReader,
) -> None:
    """注册只读的订单配置历史工具。"""

    if incident.affected_service != "order-api":
        return

    registry.register_read_only(
        "read_order_config_history",
        config_reader.read_order_config_history,
        description=(
            "Read current and historical order-api "
            "configuration revisions and change timestamps."
        ),
        parameters=ServiceMetricArguments,
        scoped_arguments={
            "service": incident.affected_service,
        },
    )


def build_order_config_tool_registry(
    incident: Incident,
    metrics: OrderConfigMetricsReader,
    config_reader: OrderConfigReader,
    *,
    log_reader: RecentLogReader | None = None,
) -> ToolRegistry:
    """构建 F04 配置故障调查的只读工具集合。"""

    registry = ToolRegistry()

    if incident.affected_service != "order-api":
        return registry

    register_order_config_history_tool(
        registry,
        incident,
        config_reader,
    )

    def read_order_config_metrics(
        service: str,
    ) -> dict[str, JsonValue]:

        window = metrics.get_order_config_window(
            service
        )

        return {
            "service": service,
            "started_at": (
                window.started_at.isoformat()
            ),
            "ended_at": (
                window.ended_at.isoformat()
            ),
            "observed_seconds": (
                window.observed_seconds
            ),
            "version": window.version,
            "dispatch_config_valid": (
                window.dispatch_config_valid
            ),
            "config_error_count": (
                window.config_error_count
            ),
            "current_version_error_count": (
                window.current_version_error_count
            ),
            "current_version_first_sample_at": (
                window.current_version_first_sample_at
                .isoformat()
            ),
        }

    registry.register_read_only(
        "read_order_config_metrics",
        read_order_config_metrics,
        description=(
            "Read the current configuration version, "
            "configuration validity and recent "
            "configuration-related error counts."
        ),
        parameters=ServiceMetricArguments,
        scoped_arguments={
            "service": incident.affected_service,
        },
    )

    register_order_connection_pool_tool(
        registry,
        incident,
        metrics.get_connection_pool_snapshot,
    )

    if log_reader is not None:
        register_recent_order_log_tool(
            registry,
            incident,
            log_reader,
        )

    return registry