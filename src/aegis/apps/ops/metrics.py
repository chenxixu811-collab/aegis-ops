from datetime import datetime, timezone
from typing import Protocol, runtime_checkable
from uuid import UUID, uuid4
from collections.abc import Callable
from aegis.harness.tools import ToolRegistry
from aegis.harness.runtime import run_operation

from .domain import (
    Evidence,
    Incident,
    WorkerProcessingSnapshot,
    ConnectionPoolSnapshot,
    OrderRequestWindow,
    ConnectionPoolWaitWindow,
    OrderConfigWindow,
)
from aegis.harness.state import Run



# Protocol 约定读取器要提供的方法，具体查询由适配器实现。
class MetricsReader(Protocol):
    """调查流程所需要的指标读取接口"""
    
    def get_pending_tasks(self,service:str) -> int:
        """返回指定服务当前的待处理任务"""
        ...
        
    def is_consumption_paused(self, service: str) -> bool:
        """读取指定服务的消费状态，已暂停时返回 True。"""
        ...
        
class WorkerProcessingMetricsReader(Protocol):
    def get_task_completion_rate(self, service: str) -> float:
        ...

    def get_mean_task_duration_seconds(self, service: str) -> float:
        ...
        
@runtime_checkable
class WorkerProcessingSnapshotReader(Protocol):
    def get_task_processing_snapshot(
        self, service: str
    ) -> WorkerProcessingSnapshot:
        ...

class OrderIncidentMetricsReader(Protocol):
    """F02 订单服务故障调查所需的指标读取接口。"""

    def get_connection_pool_snapshot(
        self,
        service: str,
    ) -> ConnectionPoolSnapshot:
        ...

    def get_order_request_window(
        self,
        service: str,
    ) -> OrderRequestWindow:
        ...

    def get_connection_pool_wait_window(
        self,
        service: str,
    ) -> ConnectionPoolWaitWindow:
        ...

class OrderConfigMetricsReader(Protocol):
    """F04 配置故障诊断所需的指标读取接口。"""

    def get_order_config_window(
        self,
        service: str,
    ) -> OrderConfigWindow:
        ...

    def get_connection_pool_snapshot(
        self,
        service: str,
    ) -> ConnectionPoolSnapshot:
        ...

class InvestigationMetricsReader(
    MetricsReader,
    OrderIncidentMetricsReader,
    OrderConfigMetricsReader,
    Protocol,
):
    """统一事故调查所需的指标读取接口。"""

    ...

def collect_backlog_evidence(
    incident:Incident,
    tools: ToolRegistry,
    *,
    on_finish: Callable[[Run], None] | None = None,
) -> Evidence:
    """通过 Harness 读取积压指标，再生成调查证据。"""
    def read_backlog() -> int:
        return tools.invoke(
            "read_pending_tasks",
            service=incident.affected_service
        )
    run,pending_tasks = run_operation(
        operation="read_pending_tasks",
        task = read_backlog,
        raise_on_error = True,
        on_finish=on_finish,
    )
    
    if pending_tasks is None:
        raise ValueError("Pending task count is missing")
    
    return Evidence(
        evidence_id=uuid4(),
        run_id=run.run_id,
        source="metrics",
        summary=f"{incident.affected_service} has {pending_tasks} pending tasks",
        collected_at=datetime.now(timezone.utc),
    )
