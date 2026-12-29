from queue import Empty, Queue
from uuid import UUID, uuid4
from threading import Lock
from time import perf_counter, sleep

from pydantic import BaseModel, Field
from ..adapters.order_api import OrderApiClient
from fastapi import FastAPI, HTTPException, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Gauge,
    generate_latest,
    Histogram
)

app = FastAPI(title="Aegis Inventory Worker")

# 存放等待处理的任务 ID，任务消费后会从队列中移除。
pending_tasks: Queue[UUID] = Queue()

# 记录 Worker 已接受的所有任务 ID，防止重复提交导致重复入队。
accepted_task_ids: set[UUID] = set()

# 记录与业务订单关联的任务 ID，用于区分订单任务和独立模拟任务。
order_task_ids: set[UUID] = set()

# 记录 Worker 已完成实际处理的订单任务 ID。
# 即使完成通知失败，也不需要重新执行任务。
processed_order_task_ids: set[UUID] = set()

# 记录已成功通知 Order API 的任务 ID，避免不必要的重复回调。
notified_order_task_ids: set[UUID] = set()

# 初始化订单服务客户端，用于向 Order API 发送任务完成通知。
order_client = OrderApiClient(
    "http://127.0.0.1:8002"
)

# Worker 启动时默认允许消费任务。
consumption_paused = False

# 延迟配置
processing_delay_ms = 0

# 让暂停、恢复和取任务按顺序执行，避免暂停期间取走任务。
consumption_lock = Lock()

# 单独注册这个业务指标，让 /metrics 只暴露本文件注册的指标。
registry = CollectorRegistry()
pending_tasks_gauge = Gauge(
    "aegis_pending_tasks",
    "Number of tasks waiting to be processed",
    labelnames=["service"],
    registry=registry,
)

# Gauge 表示一个可升可降的读数。service 标签让查询端能按服务筛选。
# 传入 qsize 方法本身，指标库在每次生成指标时调用它，读取当前队列长度。
pending_tasks_gauge.labels(service="inventory-worker").set_function(
    pending_tasks.qsize
)

def read_consumption_paused() -> int:
    # 读取与暂停、恢复接口共用的状态。True 转成 1，False 转成 0。
    with consumption_lock:
        return int(consumption_paused)


consumption_paused_gauge = Gauge(
    "aegis_worker_consumption_paused",  # Prometheus 查询时使用的指标名
    "Whether the worker has paused task consumption",
    labelnames=["service"],
    registry=registry,  # 和原来的积压指标放在同一个注册表里
)

task_processing_duration = Histogram(
    "aegis_worker_task_processing_duration_seconds",
    "Time spent processing an inventory task",
    labelnames=["service"],
    registry=registry,
).labels(service="inventory-worker")


consumption_paused_gauge.labels(service="inventory-worker").set_function(
    read_consumption_paused
)

class ProcessingDelayRequest(BaseModel):
    delay_ms: int = Field(ge=0, le=5000, strict=True)
    
@app.put("/worker/processing-delay")
def set_processing_delay(
    request: ProcessingDelayRequest,
) -> ProcessingDelayRequest:
    global processing_delay_ms

    with consumption_lock:
        processing_delay_ms = request.delay_ms

    return request

def _enqueue_task_once(
    task_id: UUID,
    *,
    order_managed: bool = False,
) -> None:
    """保证同一任务只入队一次，并记录任务类型。"""

    with consumption_lock:
        if task_id in accepted_task_ids:
            if (task_id in order_task_ids) != order_managed:
                raise HTTPException(
                    status_code=409,
                    detail="Task type conflict",
                )

            return
        
        pending_tasks.put(task_id)
        accepted_task_ids.add(task_id)

        if order_managed:
            order_task_ids.add(task_id)

@app.put("/tasks/{task_id}")
def enqueue_task_by_id(
    task_id: UUID,
) -> dict[str, UUID]:
    """接收与订单关联的库存处理任务，重复请求不会重复入队。"""

    _enqueue_task_once(
        task_id,
        order_managed=True,
    )

    return {"task_id": task_id}


@app.post("/tasks", status_code=201)
def enqueue_task() -> dict[str, UUID]:
    """自动生成任务编号，兼容原有模拟流程。"""
    task_id = uuid4()
    _enqueue_task_once(task_id)
    return {"task_id": task_id}

def _notify_order_completion(task_id: UUID) -> None:
    """通知订单服务，并记录通知是否成功。"""

    with consumption_lock:
        if task_id not in order_task_ids:
            raise HTTPException(
                status_code=404,
                detail="Order task not found",
            )

        if task_id not in processed_order_task_ids:
            raise HTTPException(
                status_code=409,
                detail="Task has not been processed",
            )

        if task_id in notified_order_task_ids:
            return

    try:
        order_client.complete_task(task_id)

    except (OSError, ValueError, RuntimeError) as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "message": "Completion notification unconfirmed",
                "task_id": str(task_id),
                "processing_completed": True,
            },
        ) from exc

    with consumption_lock:
        notified_order_task_ids.add(task_id)


@app.post("/tasks/process-next")
def process_next_task() -> dict[str, UUID]:
    with consumption_lock:
        if consumption_paused:
            raise HTTPException(
                status_code=409,
                detail="Worker consumption is paused",
            )

        try:
            task_id = pending_tasks.get_nowait()
        except Empty as exc:
            raise HTTPException(
                status_code=404,
                detail="No pending tasks",
            ) from exc

        delay_ms = processing_delay_ms

    started_at = perf_counter()
    if delay_ms:
        sleep(delay_ms / 1000)

    task_processing_duration.observe(perf_counter() - started_at)
    
    pending_tasks.task_done()

    with consumption_lock:
        is_order_task = task_id in order_task_ids

        if is_order_task:
            processed_order_task_ids.add(task_id)

    if is_order_task:
        _notify_order_completion(task_id)

    return {"task_id": task_id}

@app.get("/metrics")
def metrics() -> Response:
    """将当前指标转成 Prometheus 可以抓取的格式。"""
    return Response(
        content=generate_latest(registry),
        media_type=CONTENT_TYPE_LATEST,
    )
    
@app.post("/worker/pause")
def pause_worker() -> dict[str, bool]:
    """暂停消费，队列仍然接收新任务。"""
    global consumption_paused

    with consumption_lock:
        consumption_paused = True

    return {"paused": True}

@app.post("/worker/resume")
def resume_worker() -> dict[str, bool]:
    """重新允许消费队列中的任务。"""
    global consumption_paused

    with consumption_lock:
        consumption_paused = False

    return {"paused": False}

@app.put("/tasks/{task_id}/completion")
def retry_task_completion(
    task_id: UUID,
) -> dict[str, UUID]:
    """重新通知订单服务，不重复执行业务任务。"""

    _notify_order_completion(task_id)

    return {"task_id": task_id}