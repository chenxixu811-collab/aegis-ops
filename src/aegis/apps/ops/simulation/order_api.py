from contextlib import asynccontextmanager, contextmanager
from time import monotonic
from . import order_store
from . import order_event_log
from starlette.concurrency import run_in_threadpool
from uuid import UUID

from fastapi import FastAPI, HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from ..adapters.inventory_worker import InventoryWorkerClient
from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi import Response

from .order_config import (
    DispatchTarget,
    OrderConfig,
    OrderConfigManager,
)

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)

from prometheus_client.core import GaugeMetricFamily
from .connection_pool import (
    SimulatedConnectionPool,
    PoolExhaustedError,
)
from . import order_store


@asynccontextmanager
async def lifespan(app: FastAPI):
    order_store.init_order_db()
    yield


app = FastAPI(
    title="Aegis Order API",
    lifespan=lifespan,
)

worker_client = InventoryWorkerClient(
    "http://127.0.0.1:8001"
)

# 管理订单服务当前配置及历史版本。
order_config_manager = OrderConfigManager()

# 模拟订单服务的数据库连接池。
connection_pool = SimulatedConnectionPool(
    capacity=4,
    timeout_seconds=0.2,
)

class UpdateOrderConfigRequest(BaseModel):
    """模拟订单服务配置变更请求。"""

    model_config = ConfigDict(extra="forbid")

    dispatch_target: DispatchTarget

    expected_version: int = Field(
        ge=1,
        strict=True,
    )


@app.get("/simulation/config")
def get_order_config() -> OrderConfig:
    """读取当前生效的订单服务配置。"""

    return order_config_manager.get_current()


@app.get("/simulation/config/history")
def get_order_config_history() -> tuple[OrderConfig, ...]:
    """读取订单服务的历史配置版本。"""

    return order_config_manager.get_history()


@app.put("/simulation/config")
def update_order_config(
    request: UpdateOrderConfigRequest,
) -> OrderConfig:
    """模拟一次版本化配置变更并记录日志。"""

    try:
        updated = order_config_manager.update(
            request.dispatch_target,
            expected_version=request.expected_version,
        )

    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc

    # 只有真正创建新版本时才记录变更日志。
    if updated.version > request.expected_version:
        order_event_log.record_event(
            "INFO",
            "configuration_changed",
            config_version=updated.version,
            previous_config_version=request.expected_version,
            dispatch_target=updated.dispatch_target,
        )

    return updated
        
class RollbackOrderConfigRequest(BaseModel):
    """配置回滚请求，仅接受经过验证的版本信息。"""

    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=2, strict=True)
    expected_changed_at: AwareDatetime

    rollback_version: int = Field(ge=1, strict=True)
    rollback_changed_at: AwareDatetime


@app.put("/simulation/config/rollback")
def rollback_order_config(
    request: RollbackOrderConfigRequest,
) -> OrderConfig:
    """执行受版本约束的模拟配置回滚。"""

    try:
        restored = order_config_manager.rollback(
            expected_version=request.expected_version,
            expected_changed_at=request.expected_changed_at,
            rollback_version=request.rollback_version,
            rollback_changed_at=request.rollback_changed_at,
        )

    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc

    # 记录回滚产生的新配置版本。
    order_event_log.record_event(
        "INFO",
        "configuration_changed",
        config_version=restored.version,
        previous_config_version=request.expected_version,
        rollback_from_version=request.rollback_version,
        dispatch_target=restored.dispatch_target,
    )

    return restored
    

class ReleaseReservationsRequest(BaseModel):
    """Expected state for the simulated recovery compare-and-release."""

    model_config = ConfigDict(extra="forbid")
    expected_capacity: int = Field(gt=0, strict=True)
    expected_reserved_slots: int = Field(gt=0, strict=True)


class ReservedSlotsRequest(BaseModel):
    """设置模拟故障占用的连接数量。"""

    model_config = ConfigDict(extra="forbid")

    reserved_slots: int = Field(
        ge=0,
        strict=True,
    )
    
# Order API 独立的 Prometheus 指标注册表。
metrics_registry = CollectorRegistry()

class OrderConfigCollector:
    """根据当前配置生成 Prometheus 指标。"""

    def collect(self):
        config = order_config_manager.get_current()

        version_metric = GaugeMetricFamily(
            "aegis_order_config_version",
            "Current order configuration version",
            labels=["service"],
        )

        version_metric.add_metric(
            ["order-api"],
            config.version,
        )

        valid_metric = GaugeMetricFamily(
            "aegis_order_dispatch_config_valid",
            "Whether order dispatch configuration is valid",
            labels=["service"],
        )
        valid_metric.add_metric(
            ["order-api"],
            int(config.dispatch_target == "inventory-worker"),
        )

        yield version_metric
        yield valid_metric


metrics_registry.register(OrderConfigCollector())

dispatch_config_errors = Counter(
    "aegis_order_dispatch_config_errors_total",
    "Order dispatch failures caused by invalid configuration",
    labelnames=["service"],
    registry=metrics_registry,
)

dispatch_config_errors.labels(service="order-api")


class OrderPoolCollector:
    """采集连接池的一致性状态快照。"""

    def collect(self):
        snapshot = connection_pool.snapshot()

        metric = GaugeMetricFamily(
            "aegis_order_pool_slots",
            "Simulated database connection pool slots",
            labels=["service", "state"],
        )

        for state, value in snapshot.items():
            metric.add_metric(
                ["order-api", state],
                value,
            )

        yield metric


# 将连接池指标采集器加入 Prometheus 注册表。
metrics_registry.register(
    OrderPoolCollector()
)

# 记录请求获取连接配额所花费的等待时间。
pool_wait_duration = Histogram(
    "aegis_order_pool_wait_seconds",
    "Time spent waiting for a database connection slot",
    labelnames=["service", "outcome"],
    buckets=(
        0.005,
        0.01,
        0.025,
        0.05,
        0.1,
        0.15,
        0.2,
        0.25,
        0.5,
        1.0,
    ),
    registry=metrics_registry,
)


for outcome in ("acquired", "timeout"):
    pool_wait_duration.labels(
        service="order-api",
        outcome=outcome,
    )

# 统计不同结果类型的业务请求次数。
business_requests = Counter(
    "aegis_order_business_requests_total",
    "Completed order API business requests by outcome",
    labelnames=["service", "outcome"],
    registry=metrics_registry,
)


# 提前初始化三种请求结果对应的 Counter。
for outcome in (
    "success",
    "pool_exhausted",
    "other_error",
):
    business_requests.labels(
        service="order-api",
        outcome=outcome,
    )

@app.exception_handler(PoolExhaustedError)
async def handle_pool_exhaustion(
    request: Request,
    exc: PoolExhaustedError,
) -> JSONResponse:
    """统一处理连接池等待超时异常。"""
    
    # 标记当前请求因为连接池耗尽而失败。
    request.state.pool_exhausted = True
    
    await run_in_threadpool(
        order_event_log.record_event,
        "ERROR",
        "connection_pool_exhausted",
        outcome="pool_exhausted",
    )
    
    return JSONResponse(
        status_code=503,
        content={
            "detail": {
                "code": "connection_pool_exhausted",
                "message": "Database connection pool wait timed out",
            }
        },
    )

@contextmanager
def _database_access():
    """获取连接，记录等待指标和结构化日志。"""

    started_at = monotonic()
    acquired = False

    try:
        with connection_pool.acquire():
            acquired = True

            wait_seconds = monotonic() - started_at

            pool_wait_duration.labels(
                service="order-api",
                outcome="acquired",
            ).observe(wait_seconds)

            order_event_log.record_event(
                "INFO",
                "connection_acquired",
                wait_seconds=wait_seconds,
            )

            yield

    except PoolExhaustedError:
        if not acquired:
            wait_seconds = monotonic() - started_at

            pool_wait_duration.labels(
                service="order-api",
                outcome="timeout",
            ).observe(wait_seconds)

            order_event_log.record_event(
                "WARNING",
                "pool_wait_timeout",
                wait_seconds=wait_seconds,
            )

        raise

def _dispatch_order(order: order_store.Order) -> None:
    """分发订单对应的库存处理任务。"""

    if order.status == "completed":
        return
    
    config = order_config_manager.get_current()

    # 错误的服务目标会导致订单任务无法分发。
    if config.dispatch_target != "inventory-worker":
        dispatch_config_errors.labels(
            service="order-api",
        ).inc()

        order_event_log.record_event(
            "ERROR",
            "invalid_dispatch_target",
            outcome="config_error",
            config_version=config.version,
            dispatch_target=config.dispatch_target,
        )
        raise HTTPException(
            status_code=503,
            detail={
                "code": "invalid_dispatch_target",
                "message": "Order dispatch configuration is invalid",
                "config_version": config.version,
                "order_id": str(order.order_id),
                "task_id": str(order.task_id),
            },
        )
        
    try:
        worker_client.enqueue_task(order.task_id)

    except (OSError, ValueError, RuntimeError) as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "message": "Task dispatch could not be confirmed",
                "order_id": str(order.order_id),
                "task_id": str(order.task_id),
            },
        ) from exc
        
    # 只有 Worker 确认接收任务后才记录分发成功。
    order_event_log.record_event(
        "INFO",
        "order_dispatched",
        config_version=config.version,
        dispatch_target=config.dispatch_target,
    )

class CreateOrderRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
    )

    sku: str = Field(
        min_length=1,
        strict=True,
    )

    quantity: int = Field(
        gt=0,
        strict=True,
    )


class OrderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    order_id: UUID
    task_id: UUID
    sku: str
    quantity: int
    status: order_store.OrderStatus
    
@app.post(
    "/orders",
    response_model=OrderResponse,
    status_code=201,
)
def create_order_route(
    request: CreateOrderRequest,
) -> OrderResponse:
    with _database_access():
        order = order_store.create_order(
            sku=request.sku,
            quantity=request.quantity,
        )
    
    _dispatch_order(order)

    return OrderResponse.model_validate(order)

@app.get(
    "/orders/{order_id}",
    response_model=OrderResponse,
)
def get_order_route(
    order_id: UUID,
) -> OrderResponse:
    with _database_access():
        order = order_store.get_order(order_id)

    if order is None:
        raise HTTPException(
            status_code=404,
            detail="Order not found",
        )

    return OrderResponse.model_validate(order)

@app.put(
    "/orders/{order_id}/dispatch",
    response_model=OrderResponse,
)
def retry_order_dispatch(
    order_id: UUID,
) -> OrderResponse:
    with _database_access():
        order = order_store.get_order(order_id)

    if order is None:
        raise HTTPException(
            status_code=404,
            detail="Order not found",
        )

    _dispatch_order(order)

    return OrderResponse.model_validate(order)

@app.put(
    "/tasks/{task_id}/completion",
    response_model=OrderResponse,
)
def complete_task_route(
    task_id: UUID,
) -> OrderResponse:
    """接收 Worker 的任务完成通知。"""

    with _database_access():
        order = order_store.complete_order_by_task_id(
            task_id
        )

    if order is None:
        raise HTTPException(
            status_code=404,
            detail="Order task not found",
        )

    return OrderResponse.model_validate(order)

@app.get("/simulation/connection-pool")
def get_connection_pool_status() -> dict[str, int]:
    """查询模拟连接池的当前状态。"""

    return connection_pool.snapshot()

@app.put("/simulation/connection-pool/reserved-slots")
def set_connection_pool_reserved_slots(
    request: ReservedSlotsRequest,
) -> dict[str, int]:
    """设置模拟故障占用的连接数量。"""

    if request.reserved_slots > connection_pool.capacity:
        raise HTTPException(
            status_code=422,
            detail="Reserved slots exceed pool capacity",
        )

    try:
        connection_pool.set_reserved_slots(
            request.reserved_slots
        )

    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail="Insufficient available connection slots",
        ) from exc

    return connection_pool.snapshot()

# 需要统计请求结果的业务路由。
BUSINESS_ROUTES = {
    "/orders",
    "/orders/{order_id}",
    "/orders/{order_id}/dispatch",
    "/tasks/{task_id}/completion",
}


@app.middleware("http")
async def record_business_request(
    request: Request,
    call_next,
):
    """记录每次业务请求的处理结果。"""

    status_code = 500

    try:
        response = await call_next(request)

        status_code = response.status_code

        return response

    finally:
        route = request.scope.get("route")

        if getattr(route, "path", None) in BUSINESS_ROUTES:
            if getattr(request.state, "pool_exhausted", False):
                outcome = "pool_exhausted"

            elif 200 <= status_code < 400:
                outcome = "success"

            else:
                outcome = "other_error"

            business_requests.labels(
                service="order-api",
                outcome=outcome,
            ).inc()
            
            if outcome == "success":
                await run_in_threadpool(
                    order_event_log.record_event,
                    "INFO",
                    "request_completed",
                    outcome=outcome,
                )

            else:
                level = "ERROR" if status_code >= 500 else "WARNING"

                await run_in_threadpool(
                    order_event_log.record_event,
                    level,
                    "request_failed",
                    outcome=outcome,
                )
            
@app.get("/metrics")
def metrics() -> Response:
    """暴露 Order API 的 Prometheus 指标。"""

    return Response(
        content=generate_latest(metrics_registry),
        media_type=CONTENT_TYPE_LATEST,
    )


@app.put("/simulation/connection-pool/recovery")
def release_pool_reservations(request: ReleaseReservationsRequest) -> dict[str, int]:
    """Release only simulated reservations; never close active connections."""
    try:
        connection_pool.release_reserved_slots(
            expected_capacity=request.expected_capacity,
            expected_reserved_slots=request.expected_reserved_slots,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return connection_pool.snapshot()
