import json
import logging

from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Literal

from pydantic import JsonValue


# 实际模拟业务日志，与固定测试样本分开存放。
LOG_PATH = Path("data") / "logs" / "order_api.jsonl"

# 防止多个请求同时写入时造成日志内容交叉。
_write_lock = Lock()

logger = logging.getLogger(__name__)

LogLevel = Literal["INFO", "WARNING", "ERROR"]


def record_event(
    level: LogLevel,
    event: str,
    *,
    outcome: str | None = None,
    wait_seconds: float | None = None,
    config_version: int | None = None,
    previous_config_version: int | None = None,
    rollback_from_version: int | None = None,
    dispatch_target: str | None = None,
) -> None:
    """将 Order API 业务事件追加到结构化日志文件。"""

    record: dict[str, JsonValue] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "service": "order-api",
        "level": level,
        "event": event,
    }

    if outcome is not None:
        record["outcome"] = outcome

    if wait_seconds is not None:
        record["wait_seconds"] = wait_seconds
        
    if config_version is not None:
        record["config_version"] = config_version

    if previous_config_version is not None:
        record["previous_config_version"] = (
            previous_config_version
        )

    if rollback_from_version is not None:
        record["rollback_from_version"] = rollback_from_version

    if dispatch_target is not None:
        record["dispatch_target"] = dispatch_target

    line = json.dumps(
        record,
        ensure_ascii=False,
        allow_nan=False,
    )

    try:
        with _write_lock:
            LOG_PATH.parent.mkdir(
                parents=True,
                exist_ok=True,
            )

            with LOG_PATH.open(
                "a",
                encoding="utf-8",
            ) as file:
                file.write(line + "\n")

    except OSError:
        logger.warning(
            "Unable to write structured order event"
        )
