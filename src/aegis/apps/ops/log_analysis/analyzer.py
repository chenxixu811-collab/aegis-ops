import json
import sys

from collections import Counter
from pathlib import Path


def analyze_log_file(log_path: Path) -> dict[str, object]:
    """读取固定日志文件并统计结构化日志事件。"""

    level_counts = Counter()
    event_counts = Counter()
    total_lines = 0
    config_events = []

    with log_path.open("r", encoding="utf-8") as file:
        for line in file:
            if not line.strip():
                continue

            record = json.loads(line)

            level_counts[record["level"]] += 1
            event_counts[record["event"]] += 1

            if record["event"] in {
                "configuration_changed", "invalid_dispatch_target",
            }:
                if len(config_events) >= 200:
                    raise ValueError("Configuration log evidence exceeds event limit")
                event = {
                    "event": record["event"],
                    "timestamp": record["timestamp"],
                    "config_version": record["config_version"],
                    "dispatch_target": record["dispatch_target"],
                }
                if record["event"] == "configuration_changed":
                    event["previous_config_version"] = record["previous_config_version"]
                config_events.append(event)

            total_lines += 1

    return {
        "total_lines": total_lines,
        "level_counts": dict(level_counts),
        "event_counts": dict(event_counts),
        "config_events": config_events,
    }


def main() -> None:
    """读取命令行参数并输出 JSON 分析结果。"""

    if len(sys.argv) != 2:
        raise SystemExit(
            "Usage: analyzer.py <log_file>"
        )

    log_path = Path(sys.argv[1])

    result = analyze_log_file(log_path)

    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()