"""Foreground Bash tool with a confined, disposable execution workspace."""

from __future__ import annotations

import asyncio
import math
import shutil
import time
from pathlib import PurePosixPath
from typing import Annotated, Any, ClassVar
from uuid import uuid4

from src.app.plugin_system.api import log_api
from src.app.plugin_system.base import BaseTool

from ..core.config import LifeEngineConfig

logger = log_api.get_logger("life_engine.exec_tools")
_WORKSPACE = PurePosixPath("/workspace")
_DOCKER_ENDPOINT = "--host=unix:///var/run/docker.sock"
_RUNNER_ENV = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"}
_CONTAINER_NAME_PREFIX = "elysium-bash-"
_CLEANUP_TIMEOUT_SECONDS = 5
_MAX_COMMAND_BYTES = 65_536
# Arguments are data until the final, intentional bash invocation.
_CONTAINER_COMMAND = (
    'mkdir -p -- "$1" && cd -- "$1" && '
    'exec /usr/bin/timeout --kill-after=1s "$2" /bin/bash --noprofile --norc -c "$3"'
)


def _workdir(value: str) -> str:
    candidate = PurePosixPath(value.strip())
    if not candidate.is_absolute():
        candidate = _WORKSPACE / candidate
    if not candidate.is_relative_to(_WORKSPACE) or ".." in candidate.parts:
        raise ValueError("workdir 必须位于隔离工作区 /workspace 内。")
    return str(candidate)


class _Output:
    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.preview = bytearray()
        self.truncated = False

    async def drain(self, stream: asyncio.StreamReader) -> None:
        # Keep a bounded preview while continuing to consume the pipe.
        while chunk := await stream.read(8192):
            remaining = self.limit - len(self.preview)
            self.preview.extend(chunk[:remaining])
            self.truncated |= len(chunk) > remaining

    def text(self) -> str:
        return self.preview.decode("utf-8", errors="replace")


async def _collect_output(
    process: asyncio.subprocess.Process, stdout: _Output, stderr: _Output,
) -> int:
    assert process.stdout is not None and process.stderr is not None
    _, _, returncode = await asyncio.gather(
        stdout.drain(process.stdout), stderr.drain(process.stderr), process.wait(),
    )
    return returncode


async def _remove_container(docker: str, container: str) -> None:
    command = await asyncio.create_subprocess_exec(
        docker,
        _DOCKER_ENDPOINT,
        "rm",
        "--force",
        container,
        cwd="/",
        env=_RUNNER_ENV,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await asyncio.wait_for(command.wait(), timeout=_CLEANUP_TIMEOUT_SECONDS)
    except TimeoutError:
        if command.returncode is None:
            command.kill()
        await command.wait()
        logger.warning("Bash 隔离容器清理超时: container=%s", container)


async def _stop_run(
    process: asyncio.subprocess.Process, docker: str, container: str,
    stdout: _Output, stderr: _Output,
) -> None:
    if process.returncode is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
    try:
        await _remove_container(docker, container)
    except OSError:
        logger.warning("Bash 隔离容器清理失败: container=%s", container)
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    # A cancelled reader can leave pipe data buffered. Drain EOF before reaping.
    if process.stdout is not None and process.stderr is not None:
        try:
            await asyncio.wait_for(_collect_output(process, stdout, stderr), _CLEANUP_TIMEOUT_SECONDS)
        except TimeoutError:
            logger.warning("Bash 隔离执行输出回收超时: container=%s", container)


def _docker_command(
    docker: str, container: str, image: str, cwd: str, timeout: float, command: str
) -> list[str]:
    return [
        docker,
        _DOCKER_ENDPOINT,
        "run",
        "--rm",
        "--name", container,
        "--pull=never",
        "--runtime=runc",
        "--network=none",
        "--log-driver=none",
        "--ipc=private",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=64",
        "--memory=256m",
        "--memory-swap=256m",
        "--cpus=1",
        "--user=65534:65534",
        "--tmpfs", "/workspace:rw,nosuid,nodev,size=32m,mode=1777",
        "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=32m,mode=1777",
        "--workdir", str(_WORKSPACE),
        "--env", "HOME=/tmp",
        "--env", "BASH_ENV=",
        "--entrypoint", "/bin/bash",
        image,
        "--noprofile", "--norc", "-c", _CONTAINER_COMMAND,
        "elysium-bash", cwd, f"{timeout + _CLEANUP_TIMEOUT_SECONDS:.3f}s", command,
    ]


class LifeEngineBashTool(BaseTool):
    """Run a fresh, non-interactive Bash command in the execution sandbox."""

    tool_name: str = "bash"
    tool_description: str = (
        "在独立的临时工作区执行 Bash，返回 stdout、stderr 和退出状态。"
        "可用 Python 和常见命令处理计算、管道与临时文件。工作区每次调用重新创建，"
        "运行环境无外网。爱莉的持久文件请用专用文件工具。"
    )
    chatter_allow: list[str] = ["life_chatter", "life_engine_internal"]
    auto_reason_parameter: ClassVar[bool] = False

    @classmethod
    def to_schema(cls) -> dict[str, Any]:
        schema = super().to_schema()
        function = schema["function"]
        function["name"] = cls.tool_name
        parameters = function["parameters"]
        parameters["additionalProperties"] = False
        parameters["properties"]["timeoutMs"] = {
            "type": "number",
            "exclusiveMinimum": 0,
            "description": "前台执行超时，毫秒。省略时使用部署默认值。",
        }
        return schema

    async def execute(
        self,
        description: Annotated[str, "用一句短语说明这条命令要做什么"],
        command: Annotated[str, "需要执行的 Bash 命令"],
        workdir: Annotated[str, "隔离工作区内的目录，默认 /workspace"] = "",
        timeoutMs: Annotated[float | None, "前台超时，毫秒"] = None,  # noqa: N803
    ) -> tuple[bool, dict[str, Any]]:
        if not isinstance(description, str) or not description.strip():
            return False, {"error": "description 须为非空字符串。"}
        if not isinstance(command, str) or not command.strip():
            return False, {"error": "command 须为非空字符串。"}
        if not isinstance(workdir, str):
            return False, {"error": "workdir 须为字符串。"}
        if "\0" in command or len(command.encode("utf-8", errors="replace")) > _MAX_COMMAND_BYTES:
            return False, {"error": "command 含 NUL 字符或超过命令大小限制。"}
        try:
            cwd = _workdir(workdir)
        except ValueError as error:
            return False, {"error": str(error)}
        if "\0" in cwd:
            return False, {"error": "workdir 含 NUL 字符。"}

        config = self.plugin.config
        if not isinstance(config, LifeEngineConfig):
            return False, {"error": "BashSandboxUnavailable: 无法读取 Life Engine 执行配置。"}
        limits = config.bash
        timeout_ms = limits.timeout_ms if timeoutMs is None else timeoutMs
        if (
            type(timeout_ms) not in (int, float)
            or timeout_ms <= 0
            or (isinstance(timeout_ms, float) and not math.isfinite(timeout_ms))
        ):
            return False, {"error": "timeoutMs 须为正数。"}
        timeout = min(timeout_ms, limits.max_timeout_ms) / 1000
        docker = shutil.which("docker", path=_RUNNER_ENV["PATH"])
        if not docker:
            return False, {"error": "BashSandboxUnavailable: 未找到 Docker 隔离执行器。"}

        container = _CONTAINER_NAME_PREFIX + uuid4().hex
        started = time.monotonic()
        try:
            process = await asyncio.create_subprocess_exec(
                *_docker_command(docker, container, limits.image, cwd, timeout, command),
                cwd="/",
                env=_RUNNER_ENV,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as error:
            return False, {"error": f"BashSandboxUnavailable: {type(error).__name__}"}

        stdout = _Output(limits.max_output_bytes)
        stderr = _Output(limits.max_output_bytes)
        timed_out = False
        try:
            exit_code = await asyncio.wait_for(
                _collect_output(process, stdout, stderr), timeout=timeout
            )
        except TimeoutError:
            timed_out = True
            await _stop_run(process, docker, container, stdout, stderr)
            exit_code = process.returncode
        except (Exception, asyncio.CancelledError):
            await _stop_run(process, docker, container, stdout, stderr)
            raise

        result: dict[str, Any] = {
            "cwd": cwd,
            "exit_code": exit_code,
            "stdout": stdout.text(),
            "stderr": stderr.text(),
            "stdout_truncated": stdout.truncated,
            "stderr_truncated": stderr.truncated,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "timed_out": timed_out,
        }
        if timed_out:
            result["timeout_ms"] = timeout * 1000
            result["error"] = "Bash 命令超时。"
        elif exit_code == 125 and result["stderr"].startswith(("docker:", "Error response from daemon:")):
            result["error"] = "BashSandboxUnavailable: 容器执行器未能启动命令。"
        return not timed_out and exit_code == 0, result


EXEC_TOOLS = [LifeEngineBashTool]

__all__ = ["EXEC_TOOLS", "LifeEngineBashTool"]
