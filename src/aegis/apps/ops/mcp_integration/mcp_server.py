from typing import Literal

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel

from aegis.apps.ops.adapters.prometheus import PrometheusMetricsReader

server = FastMCP("aegis-ops-metrics")
metrics_reader = PrometheusMetricsReader("http://127.0.0.1:9090")



class PendingTaskResult(BaseModel):
    pending_tasks: int
    
class ConsumptionPausedResult(BaseModel):
    paused: bool
    
@server.tool()
def read_pending_tasks(
    service: Literal["inventory-worker"],
) -> PendingTaskResult:
    """读取指定Worker的待处理任务数"""
    return PendingTaskResult(
    pending_tasks=metrics_reader.get_pending_tasks(service),
)

@server.tool()
def read_consumption_paused(
    service: Literal["inventory-worker"],
) -> ConsumptionPausedResult:
    """读取指定 Worker 的消费暂停状态。"""
    return ConsumptionPausedResult(
    paused=metrics_reader.is_consumption_paused(service),
)

if __name__ == "__main__":
    server.run(transport="stdio")