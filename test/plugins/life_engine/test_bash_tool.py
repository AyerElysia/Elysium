"""Model schema, argument bounds and isolation contract for Bash."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.tools import exec_tools
from plugins.life_engine.tools.exec_tools import LifeEngineBashTool, _Output, _docker_command


def _tool() -> LifeEngineBashTool:
    return LifeEngineBashTool(plugin=SimpleNamespace(config=LifeEngineConfig()))


def test_bash_model_schema_uses_dsh_fields() -> None:
    tool = LifeEngineBashTool.to_schema()["function"]
    assert tool["name"] == "bash"
    parameters = tool["parameters"]
    assert parameters["required"] == ["description", "command"]
    assert set(parameters["properties"]) == {"description", "command", "workdir", "timeoutMs"}
    assert parameters["properties"]["timeoutMs"]["type"] == "number"
    assert parameters["additionalProperties"] is False


@pytest.mark.parametrize("path", ["/home/private", "../escape", "/workspace/../escape"])
async def test_bash_workdir_cannot_escape_scratch(path, monkeypatch) -> None:
    def unexpected(*args, **kwargs):
        pytest.fail("invalid workdir reached the sandbox runner")

    monkeypatch.setattr(exec_tools.shutil, "which", unexpected)
    ok, result = await _tool().execute("检查路径", "printf hi", workdir=path)
    assert not ok
    assert "workdir" in result["error"]


async def test_bash_fails_closed_without_docker(monkeypatch) -> None:
    monkeypatch.setattr(exec_tools.shutil, "which", lambda *args, **kwargs: None)
    ok, result = await _tool().execute("打印测试内容", "printf harmless")
    assert not ok
    assert "BashSandboxUnavailable" in result["error"]


def test_sandbox_mounts_only_disposable_writable_directories() -> None:
    command = "printf hello > temporary.txt"
    argv = _docker_command(
        "/usr/bin/docker", "elysium-bash-test", "python:3.11-slim",
        "/workspace/example", 30, command,
    )
    assert "--pull=never" in argv
    assert "--network=none" in argv
    assert "--read-only" in argv
    assert "--cap-drop=ALL" in argv
    assert "--log-driver=none" in argv
    assert "--user=65534:65534" in argv
    assert not any(flag in argv for flag in ("--volume", "--mount", "--privileged"))
    assert argv[-3:] == ["/workspace/example", "35.000s", command]


async def test_output_capture_drains_past_limit() -> None:
    stream = asyncio.StreamReader()
    stream.feed_data(b"123456789")
    stream.feed_eof()
    out = _Output(3)
    await out.drain(stream)
    assert stream.at_eof()
    assert out.text() == "123"
    assert out.truncated


def test_bash_config_renders_as_independent_section(tmp_path) -> None:
    config_file = tmp_path / "life-engine.toml"
    config_file.write_text(
        '[bash]\nimage = "custom-bash:local"\n[web]\nsearch_timeout_seconds = 22\n',
        encoding="utf-8",
    )
    config = LifeEngineConfig.load(config_file, auto_update=True)
    assert config.bash.image == "custom-bash:local"
    assert config.web.search_timeout_seconds == 22
    rendered = config_file.read_text(encoding="utf-8")
    assert rendered.count("[bash]") == rendered.count("[web]") == 1
