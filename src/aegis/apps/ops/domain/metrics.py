"""指标快照、观察窗口及指标后端类型。"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

MetricsBackend = Literal["direct", "mcp"]
WORKER_SLOW_MEAN_DURATION_SECONDS = 0.30


@dataclass(frozen=True)
class WorkerProcessingSnapshot:
    sampled_at: datetime
    completed_tasks: int
    total_processing_seconds: float
    histogram_created_at: float | None = None


@dataclass(frozen=True)
class ConnectionPoolSnapshot:
    """同一时刻采集的连接池状态。"""

    sampled_at: datetime
    capacity: int
    active: int
    reserved: int
    available: int


@dataclass(frozen=True)
class OrderRequestWindow:
    """记录观察窗口内的订单业务请求统计。"""

    started_at: datetime
    ended_at: datetime

    success_count: int
    pool_exhausted_count: int
    other_error_count: int

    @property
    def observed_seconds(self) -> float:
        """返回实际观察时长，单位为秒。"""
        return (self.ended_at - self.started_at).total_seconds()

    @property
    def total_requests(self) -> int:
        """返回窗口内的业务请求总数。"""
        return (
            self.success_count
            + self.pool_exhausted_count
            + self.other_error_count
        )

    @property
    def pool_exhausted_ratio(self) -> float | None:
        """返回连接池耗尽导致的请求失败比例。"""
        if self.total_requests == 0:
            return None

        return self.pool_exhausted_count / self.total_requests


@dataclass(frozen=True)
class ConnectionPoolWaitWindow:
    """记录观察窗口内数据库连接等待情况。"""

    started_at: datetime
    ended_at: datetime

    acquired_count: int
    acquired_wait_seconds: float

    timeout_count: int
    timeout_wait_seconds: float

    @property
    def observed_seconds(self) -> float:
        """返回实际观察时长。"""
        return (self.ended_at - self.started_at).total_seconds()

    @property
    def mean_acquired_wait_seconds(self) -> float | None:
        """成功获取连接的平均等待时间。"""
        if self.acquired_count == 0:
            return None

        return self.acquired_wait_seconds / self.acquired_count

    @property
    def mean_timeout_wait_seconds(self) -> float | None:
        """连接获取超时的平均等待时间。"""
        if self.timeout_count == 0:
            return None

        return self.timeout_wait_seconds / self.timeout_count


@dataclass(frozen=True)
class OrderConfigWindow:
    """订单服务配置状态与错误请求观察窗口。"""

    started_at: datetime
    ended_at: datetime

    version: int
    dispatch_config_valid: bool

    config_error_count: int

    current_version_error_count: int
    current_version_first_sample_at: datetime

    @property
    def observed_seconds(self) -> float:
        return (
            self.ended_at - self.started_at
        ).total_seconds()