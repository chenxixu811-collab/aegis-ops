from pathlib import Path

from pydantic import JsonValue

from aegis.harness.sandbox.docker_runner import (
    DockerSandboxRunner,
)

from .log_reader import (
    LogAnalysisError,
    run_log_analyzer,
)

from .log_snapshot import capture_recent_order_logs


class RecentLogReader:
    """通过 Sandbox 分析近期真实业务日志。"""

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

    def analyze_service_logs(
        self,
        service: str,
    ) -> dict[str, JsonValue]:
        """读取并分析订单服务的近期日志快照。"""

        if service != "order-api":
            raise ValueError("Unsupported log service")

        with capture_recent_order_logs(
            self.project_root
        ) as snapshot:

            statistics = run_log_analyzer(
                runner=self.runner,
                analyzer_path=self.analyzer_path,
                input_path=snapshot.path,
            )

            # 校验分析结果是否与快照中的记录数量一致。
            if statistics.total_lines != snapshot.record_count:
                raise LogAnalysisError(
                    "Log statistics do not match snapshot"
                )

            return {
                "service": service,
                "source_type": "live_snapshot",
                "started_at": snapshot.started_at.isoformat(),
                "ended_at": snapshot.ended_at.isoformat(),
                **statistics.model_dump(mode="json", exclude_defaults=True),
            }