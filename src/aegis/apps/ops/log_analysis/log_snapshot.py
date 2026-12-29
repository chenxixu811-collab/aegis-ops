import json

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from collections.abc import Iterator

from .log_reader import LogAnalysisError


@dataclass(frozen=True)
class RecentLogSnapshot:
    """记录一次临时日志快照的信息。"""

    path: Path
    started_at: datetime
    ended_at: datetime
    record_count: int


@contextmanager
def capture_recent_order_logs(
    project_root: Path,
) -> Iterator[RecentLogSnapshot]:
    """生成最近 60 秒的订单服务日志快照。"""

    project_root = project_root.resolve(strict=True)

    source_path = (
        project_root
        / "data"
        / "logs"
        / "order_api.jsonl"
    )

    snapshot_root = (
        project_root
        / "data"
        / "log_snapshots"
    )

    ended_at = datetime.now(timezone.utc)
    started_at = ended_at - timedelta(seconds=60)

    # 限制单次读取的日志文件大小。
    max_bytes = 1024 * 1024

    try:
        with source_path.open("rb") as file:
            raw = file.read(max_bytes + 1)

    except OSError as exc:
        raise LogAnalysisError(
            "Order service logs are unavailable"
        ) from exc

    if len(raw) > max_bytes:
        raise LogAnalysisError("Order log file exceeds size limit")

    # 日志可能正在写入，拒绝不完整的最后一行。
    if raw and not raw.endswith(b"\n"):
        raise LogAnalysisError("Incomplete log record")

    records = []

    allowed_levels = {"INFO", "WARNING", "ERROR"}

    allowed_events = {
        "connection_acquired",
        "pool_wait_timeout",
        "connection_pool_exhausted",
        "request_completed",
        "request_failed",
        "configuration_changed",
        "invalid_dispatch_target",
        "order_dispatched",
    }

    try:
        for line in raw.decode("utf-8").splitlines():
            if not line.strip():
                continue

            record = json.loads(line)

            timestamp = datetime.fromisoformat(
                record["timestamp"]
            )

            if timestamp.tzinfo is None:
                raise ValueError("Log timestamp is not timezone-aware")

            if record["service"] != "order-api":
                raise ValueError("Unexpected log service")

            # 只采集指定时间范围内的日志。
            if not started_at <= timestamp <= ended_at:
                continue

            if record["level"] not in allowed_levels:
                raise ValueError("Unexpected log level")

            if record["event"] not in allowed_events:
                raise ValueError("Unexpected log event")

            # 仅保留分析器需要的字段。
            sanitized: dict[str, object] = {
                "timestamp": timestamp.isoformat(),
                "service": "order-api",
                "level": record["level"],
                "event": record["event"],
            }
            if record["event"] in {
                "configuration_changed", "invalid_dispatch_target",
            }:
                version = record.get("config_version")
                target = record.get("dispatch_target")
                if type(version) is not int or version < 1:
                    raise ValueError("Invalid log configuration version")
                if target not in ("inventory-worker", "unavailable-worker"):
                    raise ValueError("Invalid log dispatch target")
                sanitized["config_version"] = version
                sanitized["dispatch_target"] = target
                if record["event"] == "configuration_changed":
                    previous = record.get("previous_config_version")
                    if type(previous) is not int or previous < 1 or previous + 1 != version:
                        raise ValueError("Invalid log configuration transition")
                    sanitized["previous_config_version"] = previous
                elif target != "unavailable-worker":
                    raise ValueError("Configuration error log has a valid target")
            records.append(sanitized)

    except (ValueError, TypeError, KeyError) as exc:
        raise LogAnalysisError(
            "Invalid structured order log"
        ) from exc

    snapshot_root.mkdir(parents=True, exist_ok=True)

    # 使用独立的临时目录保存本次诊断所需的快照。
    with TemporaryDirectory(
        prefix="order-",
        dir=snapshot_root,
    ) as directory:

        snapshot_path = Path(directory) / "snapshot.jsonl"

        with snapshot_path.open(
            "w",
            encoding="utf-8",
        ) as file:

            for record in records:
                file.write(
                    json.dumps(record, ensure_ascii=False) + "\n"
                )

        yield RecentLogSnapshot(
            path=snapshot_path,
            started_at=started_at,
            ended_at=ended_at,
            record_count=len(records),
        )