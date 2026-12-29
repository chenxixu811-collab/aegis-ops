from collections.abc import Iterator
from contextlib import contextmanager
from threading import Condition
from time import monotonic
from math import isfinite


class PoolExhaustedError(TimeoutError):
    """请求在规定时间内无法获得数据库连接。"""
    
class SimulatedConnectionPool:
    """模拟具有容量限制和等待超时的数据库连接池。"""

    def __init__(
        self,
        capacity: int = 4,
        timeout_seconds: float = 0.2,
    ) -> None:

        if type(capacity) is not int or capacity <= 0:
            raise ValueError("Capacity must be a positive integer")

        if not isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("Timeout must be positive and finite")

        self.capacity = capacity
        self.timeout_seconds = timeout_seconds

        # 正常请求正在使用的连接数量。
        self._active = 0

        # 为模拟故障而人为占用的连接数量。
        self._reserved = 0

        # 同时负责共享状态的互斥访问和连接等待通知。
        self._condition = Condition()
        
    @contextmanager
    def acquire(self) -> Iterator[None]:
        """获取一个模拟连接，并在操作结束后自动释放。"""

        deadline = monotonic() + self.timeout_seconds

        with self._condition:

            while self._active + self._reserved >= self.capacity:

                remaining = deadline - monotonic()

                if remaining <= 0:
                    raise PoolExhaustedError(
                        "Connection pool wait timed out"
                    )

                self._condition.wait(timeout=remaining)

            self._active += 1

        try:
            yield

        finally:
            with self._condition:
                self._active -= 1

                self._condition.notify_all()
                
    def set_reserved_slots(self, slots: int) -> None:
        """设置因故障而被人为占用的连接数量。"""

        if type(slots) is not int:
            raise ValueError("Reserved slots must be an integer")

        with self._condition:
            if not 0 <= slots <= self.capacity:
                raise ValueError("Invalid number of reserved slots")

            if self._active + slots > self.capacity:
                raise ValueError(
                    "Insufficient available slots for fault injection"
                )

            self._reserved = slots

            self._condition.notify_all()
    
    def release_reserved_slots(
        self, *, expected_capacity: int, expected_reserved_slots: int,
    ) -> None:
        """Compare and release simulated reservations under the same lock."""
        with self._condition:
            if (
                type(expected_capacity) is not int or type(expected_reserved_slots) is not int
                or expected_capacity != self.capacity
                or expected_reserved_slots <= 0
                or self._reserved != expected_reserved_slots
                or self._active + self._reserved != self.capacity
            ):
                raise ValueError("Pool state no longer matches the confirmed fault")
            self._reserved = 0
            self._condition.notify_all()

    def snapshot(self) -> dict[str, int]:
        """返回当前连接池状态的一致性快照。"""

        with self._condition:
            return {
                "capacity": self.capacity,
                "active": self._active,
                "reserved": self._reserved,
                "available": (
                    self.capacity
                    - self._active
                    - self._reserved
                ),
            }
            