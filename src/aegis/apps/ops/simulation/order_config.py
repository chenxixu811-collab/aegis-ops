from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Lock
from typing import Literal



DispatchTarget = Literal[
    "inventory-worker",
    "unavailable-worker",
]

@dataclass(frozen=True)
class OrderConfig:
    """记录某一个版本的订单服务配置。"""

    version: int

    dispatch_target: DispatchTarget

    changed_at: datetime


class OrderConfigManager:
    """管理当前配置及其历史版本。"""

    def __init__(self) -> None:
        self._lock = Lock()

        initial_config = OrderConfig(
            version=1,
            dispatch_target="inventory-worker",
            changed_at=datetime.now(timezone.utc),
        )

        self._history: list[OrderConfig] = [
            initial_config
        ]

    def get_current(self) -> OrderConfig:
        """读取当前生效的配置。"""

        with self._lock:
            return self._history[-1]

    def get_history(self) -> tuple[OrderConfig, ...]:
        """读取全部历史配置，避免外部修改记录。"""

        with self._lock:
            return tuple(self._history)

    def update(
        self,
        dispatch_target: DispatchTarget,
        *,
        expected_version: int,
    ) -> OrderConfig:
        """在当前版本符合预期时更新配置。"""

        if dispatch_target not in (
            "inventory-worker",
            "unavailable-worker",
        ):
            raise ValueError("Unsupported dispatch target")

        with self._lock:
            current = self._history[-1]

            if current.version != expected_version:
                raise ValueError(
                    "Configuration version conflict"
                )

            if current.dispatch_target == dispatch_target:
                return current

            updated = OrderConfig(
                version=current.version + 1,
                dispatch_target=dispatch_target,
                changed_at=datetime.now(timezone.utc),
            )

            self._history.append(updated)

            return updated
        
    def rollback(
        self,
        *,
        expected_version: int,
        expected_changed_at: datetime,
        rollback_version: int,
        rollback_changed_at: datetime,
    ) -> OrderConfig:
        """在配置版本及变更时间匹配时执行原子回滚。"""

        with self._lock:
            current = self._history[-1]

            # 1. 防止配置已被其他操作修改。
            if (
                current.version != expected_version
                or current.changed_at != expected_changed_at
            ):
                raise ValueError(
                    "Configuration version conflict"
                )

            # 2. 只允许恢复到紧邻的历史版本。
            if (
                len(self._history) < 2
                or rollback_version != expected_version - 1
            ):
                raise ValueError(
                    "Invalid rollback version"
                )

            previous = self._history[-2]

            # 3. 验证历史配置及当前故障状态。
            if (
                previous.version != rollback_version
                or previous.changed_at != rollback_changed_at
                or previous.dispatch_target != "inventory-worker"
                or current.dispatch_target != "unavailable-worker"
            ):
                raise ValueError(
                    "Unsafe rollback target"
                )

            # 4. 恢复历史配置内容，创建新版本。
            restored = OrderConfig(
                version=current.version + 1,
                dispatch_target=previous.dispatch_target,
                changed_at=datetime.now(timezone.utc),
            )

            self._history.append(restored)

            return restored