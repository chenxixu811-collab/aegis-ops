import subprocess

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal
from uuid import uuid4

from threading import Event, Lock, Thread
from time import monotonic

@dataclass(frozen=True)
class SandboxResult:
    """记录沙箱任务的执行结果。"""

    status: Literal[
        "succeeded",
        "failed",
        "timeout",
        "output_limit_exceeded",
        "unavailable",
    ]

    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    
class DockerSandboxRunner:
    """为固定分析脚本构建隔离容器执行命令。"""

    def __init__(
        self,
        *,
        analyzer_root: Path,
        input_root: Path,
        timeout_seconds: float = 10.0,
        max_output_bytes: int = 65536,
    ) -> None:

        if timeout_seconds <= 0:
            raise ValueError("Timeout must be positive")
        
        if max_output_bytes <= 0:
            raise ValueError("Output limit must be positive")

        self.image = "python:3.12-slim"

        self.timeout_seconds = timeout_seconds
        self.max_output_bytes = max_output_bytes

        self.analyzer_root = analyzer_root.resolve(strict=True)
        self.input_root = input_root.resolve(strict=True)
        
        if not self.analyzer_root.is_dir():
            raise ValueError("Analyzer root must be a directory")

        if not self.input_root.is_dir():
            raise ValueError("Input root must be a directory")

    def build_command(
        self,
        analyzer_path: Path,
        input_path: Path,
    ) -> list[str]:

        analyzer_path = self._validate_file(
            analyzer_path,
            self.analyzer_root,
            ".py",
        )

        input_path = self._validate_file(
            input_path,
            self.input_root,
            ".jsonl",
        )

        if not analyzer_path.is_file():
            raise ValueError("Analyzer must be a file")

        if not input_path.is_file():
            raise ValueError("Input must be a file")

        return [
            "docker",
            "run",
            "--rm",
            "--pull", "never",
            "--network", "none",
            "--read-only",
            "--log-driver", "none",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--user", "65534:65534",
            "--memory", "128m",
            "--cpus", "0.5",
            "--pids-limit", "32",
            "--mount",
            (
                f"type=bind,source={analyzer_path},"
                "target=/analyzer.py,readonly"
            ),
            "--mount",
            (
                f"type=bind,source={input_path},"
                "target=/input.jsonl,readonly"
            ),
            self.image,
            "python",
            "-B",
            "/analyzer.py",
            "/input.jsonl",
        ]
    
    @staticmethod
    def _execute(
        command: list[str],
        timeout: float,
    ) -> subprocess.CompletedProcess:

        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            shell=False,
        )
    @staticmethod
    def _validate_file(
        path: Path,
        allowed_root: Path,
        expected_suffix: str,
    ) -> Path:
        """确保文件位于允许访问的目录内。"""

        resolved = path.resolve(strict=True)

        if not resolved.is_file():
            raise ValueError("Expected an existing file")

        if not resolved.is_relative_to(allowed_root):
            raise PermissionError(
                f"File is outside the allowed directory: {resolved}"
            )

        if resolved.suffix.lower() != expected_suffix:
            raise ValueError(
                f"Expected a {expected_suffix} file"
            )

        # 避免路径中的特殊字符影响 Docker mount 参数解析
        if any(char in str(resolved) for char in (",", '"', "\n", "\r")):
            raise ValueError("Unsupported mount path")

        return resolved
        
    def _remove_container(
        self,
        container_name: str,
    ) -> str | None:
        """删除指定容器，失败时返回错误信息。"""

        try:
            result = self._execute(
                ["docker", "rm", "--force", container_name],
                timeout=10,
            )

            if result.returncode != 0:
                return result.stderr.strip() or "Container cleanup failed"

        except (OSError, subprocess.TimeoutExpired) as exc:
            return str(exc)

        return None
    
    
    def run(
        self,
        analyzer_path: Path,
        input_path: Path,
    ) -> SandboxResult:
        """在隔离容器中执行预置日志分析器。"""

        container_name = f"aegis-sandbox-{uuid4().hex}"

        command = self.build_command(
            analyzer_path=analyzer_path,
            input_path=input_path,
        )

        # 将原来的 docker run --rm
        # 转换为 docker create --name ...
        create_command = [
            "docker",
            "create",
            "--name",
            container_name,
            *command[3:],
        ]

        created = False

        result = SandboxResult(
            status="unavailable",
            stderr="Container was not started",
        )

        try:
            # 第一阶段：创建容器
            try:
                creation = self._execute(
                    create_command,
                    timeout=10,
                )

            except subprocess.TimeoutExpired:
                # 创建请求可能已经提交，尝试按名称清理
                created = True

                return_result = SandboxResult(
                    status="unavailable",
                    stderr="Container creation timed out",
                )

                result = return_result

            else:
                if creation.returncode != 0:
                    result = SandboxResult(
                        status="unavailable",
                        stderr=creation.stderr,
                    )

                else:
                    created = True

                    # 第二阶段：执行容器
                    try:
                        result = self._execute_bounded(
                            [
                                "docker",
                                "start",
                                "--attach",
                                container_name,
                            ]
                        )
                    except subprocess.TimeoutExpired:
                        result = SandboxResult(
                            status="unavailable",
                            stderr="Unable to terminate sandbox client",
                        )

        except OSError as exc:
            result = SandboxResult(
                status="unavailable",
                stderr=str(exc),
            )

        finally:
            # 第三阶段：清理容器
            if created:
                cleanup_error = self._remove_container(
                    container_name
                )

                if cleanup_error is not None:
                    result = replace(
                        result,
                        status="unavailable",
                        stderr=(
                            f"{result.stderr}\n"
                            f"Cleanup failed for {container_name}: "
                            f"{cleanup_error}"
                        ),
                    )

        return result
    
    def _execute_bounded(
        self,
        command: list[str],
    ) -> SandboxResult:
        """执行命令，并限制运行时间及累计输出大小。"""

        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
        )

        stdout_buffer = bytearray()
        stderr_buffer = bytearray()

        lock = Lock()
        overflow = Event()
        read_failed = Event()

        def read_stream(stream, buffer):
            try:
                with stream:
                    while True:
                        chunk = stream.read1(4096)

                        if not chunk:
                            break

                        with lock:
                            remaining = (
                                self.max_output_bytes
                                - len(stdout_buffer)
                                - len(stderr_buffer)
                            )

                            if len(chunk) > remaining:
                                buffer.extend(chunk[:remaining])
                                overflow.set()
                                break

                            buffer.extend(chunk)

            except OSError:
                read_failed.set()

        stdout_thread = Thread(
            target=read_stream,
            args=(process.stdout, stdout_buffer),
            daemon=True,
        )

        stderr_thread = Thread(
            target=read_stream,
            args=(process.stderr, stderr_buffer),
            daemon=True,
        )

        stdout_thread.start()
        stderr_thread.start()

        deadline = monotonic() + self.timeout_seconds
        timed_out = False

        try:
            while process.poll() is None:

                if overflow.is_set() or read_failed.is_set():
                    break

                remaining_time = deadline - monotonic()

                if remaining_time <= 0:
                    timed_out = True
                    break

                overflow.wait(
                    timeout=min(0.02, remaining_time)
                )

        finally:
            if process.poll() is None:
                process.kill()

            process.wait(timeout=5)

            stdout_thread.join(timeout=2)
            stderr_thread.join(timeout=2)

        if (
            stdout_thread.is_alive()
            or stderr_thread.is_alive()
            or read_failed.is_set()
        ):
            return SandboxResult(
                status="unavailable",
                stderr="Unable to collect sandbox output",
            )

        stdout = stdout_buffer.decode(
            "utf-8", errors="replace"
        )

        stderr = stderr_buffer.decode(
            "utf-8", errors="replace"
        )

        if overflow.is_set():
            status = "output_limit_exceeded"
        elif timed_out:
            status = "timeout"
        elif process.returncode == 0:
            status = "succeeded"
        else:
            status = "failed"

        return SandboxResult(
            status=status,
            exit_code=process.returncode,
            stdout=stdout,
            stderr=stderr,
        )