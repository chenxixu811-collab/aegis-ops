from pathlib import Path
from typing import Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    PositiveInt,
    model_validator,
    ConfigDict,
    NonNegativeInt,
    ValidationError,
    JsonValue,
)

from aegis.harness.sandbox.docker_runner import (
    DockerSandboxRunner,
)

class LogAnalysisError(RuntimeError):
    """日志分析失败，无法获得可靠的日志证据。"""
    
class ConfigLogEvent(BaseModel):
    """Validated version-tagged configuration log evidence."""

    model_config = ConfigDict(extra="forbid", strict=True)

    event: Literal["configuration_changed", "invalid_dispatch_target"]
    timestamp: AwareDatetime
    config_version: PositiveInt
    dispatch_target: Literal["inventory-worker", "unavailable-worker"]
    previous_config_version: PositiveInt | None = None

    @model_validator(mode="after")
    def validate_transition(self):
        if self.event == "configuration_changed":
            if self.previous_config_version is None or (
                self.previous_config_version + 1 != self.config_version
            ):
                raise ValueError("Invalid configuration log transition")
        elif self.dispatch_target != "unavailable-worker" or self.previous_config_version is not None:
            raise ValueError("Invalid configuration error log")
        return self


class LogStatistics(BaseModel):
    """描述日志分析器返回的结构化统计结果。"""

    model_config = ConfigDict(
        extra="forbid",
        strict=True,
    )

    total_lines: NonNegativeInt

    level_counts: dict[str, NonNegativeInt]

    event_counts: dict[str, NonNegativeInt]

    config_events: list[ConfigLogEvent] = Field(default_factory=list, max_length=200)
    
def run_log_analyzer(
    runner: DockerSandboxRunner,
    analyzer_path: Path,
    input_path: Path,
) -> LogStatistics:
    """通过 Sandbox 分析日志并验证结构化输出。"""

    try:
        result = runner.run(
            analyzer_path=analyzer_path,
            input_path=input_path,
        )

    except (OSError, ValueError) as exc:
        raise LogAnalysisError(
            "Sandbox execution unavailable"
        ) from exc

    if result.status != "succeeded":
        raise LogAnalysisError(
            f"Sandbox analysis failed: {result.status}"
        )

    try:
        statistics = LogStatistics.model_validate_json(
            result.stdout
        )

    except ValidationError as exc:
        raise LogAnalysisError(
            "Invalid sandbox analysis output"
        ) from exc

    if (
        sum(statistics.level_counts.values())
        != statistics.total_lines
        or sum(statistics.event_counts.values())
        != statistics.total_lines
    ):
        raise LogAnalysisError(
            "Inconsistent log statistics"
        )

    for event_type in ("configuration_changed", "invalid_dispatch_target"):
        if sum(event.event == event_type for event in statistics.config_events) != (
            statistics.event_counts.get(event_type, 0)
        ):
            raise LogAnalysisError("Inconsistent configuration log statistics")

    return statistics
    
class FixtureLogReader:
    """通过沙箱读取并分析预置的合成日志样本。"""

    def __init__(
        self,
        project_root: Path,
        runner: DockerSandboxRunner,
    ) -> None:

        self.project_root = project_root.resolve(
            strict=True
        )

        self.runner = runner

        self.analyzer_path = (
            self.project_root
            / "src"
            / "aegis"
            / "apps"
            / "ops"
            / "log_analysis"
            / "analyzer.py"
        )

        self.input_path = (
            self.project_root
            / "fixtures"
            / "logs"
            / "f02_pool_exhausted.jsonl"
        )
        
    def analyze_service_logs(
        self,
        service: str,
    ) -> dict[str, JsonValue]:
        """分析指定服务的预置脱敏日志。"""

        if service != "order-api":
            raise ValueError("Unsupported log service")

        statistics = run_log_analyzer(
            runner=self.runner,
            analyzer_path=self.analyzer_path,
            input_path=self.input_path,
        )

        return {
            "service": service,
            "sample_id": "f02_pool_exhausted",
            "source_type": "fixture",
            **statistics.model_dump(mode="json", exclude_defaults=True),
        }