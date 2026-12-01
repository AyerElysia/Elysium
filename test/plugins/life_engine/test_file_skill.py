"""Skill loads use the same selected authority as the Session's file tools."""

from types import SimpleNamespace

import pytest

from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.core.context_stewardship import CHATTER_RUNTIME_KEY, HEARTBEAT_RUNTIME_KEY
from plugins.life_engine.service import registry
from plugins.life_engine.service.consciousness import ConsciousnessInstance
from plugins.life_engine.tools.file_skill import FileSkillTool
from plugins.life_engine.tools.file_tools import LifeEngineReadFileTool
from test.plugins.life_engine.test_managed_file_lifecycle_tools import _write
from test.plugins.life_engine.test_minimal_subject_file_continuity import _memory_plugin
from test.plugins.life_engine.test_subject_document_storage_contract import _local_store


def source(body, fields="name: demo\ndescription: 分镜核对"):
    return f"---\n{fields}\n---\n\n{body}\n"


@pytest.fixture
async def workspace(tmp_path, monkeypatch):
    async with _local_store(tmp_path) as (_, store, _):
        plugin, service, _ = _memory_plugin(store, data_root=tmp_path / "data", monkeypatch=monkeypatch)
        service.consciousness_registry.register(ConsciousnessInstance(
            instance_id="chat_global", stream_ids=["chat-real", "chat_global"], status="active",
        ))
        monkeypatch.setattr(registry, "get_life_engine_service", lambda: service)
        yield plugin


def loader(plugin, mode=HEARTBEAT_RUNTIME_KEY, *, stream=None):
    tool = FileSkillTool(plugin=plugin)
    stream = stream or ("chat-real" if mode == CHATTER_RUNTIME_KEY else "chat_global")
    tool._bind_runtime_context(
        stream_id=stream, message=SimpleNamespace(stream_id=stream), tool_call_id="call-load",
    )
    tool._context_runtime_key = mode
    tool._runtime_task_name = "life_chatter" if mode == CHATTER_RUNTIME_KEY else "core"
    return tool


def test_skill_schema_and_config():
    fn = FileSkillTool.to_schema()["function"]
    assert fn["name"] == "skill"
    assert fn["parameters"]["required"] == ["name"]
    assert set(fn["parameters"]["properties"]) == {"name"}
    assert not fn["parameters"]["additionalProperties"]
    for value in ("/tmp", "../elsewhere", "skills/../other", ".", "C:\\skills", "", "x//y"):
        with pytest.raises(ValueError, match="workspace-relative"):
            LifeEngineConfig.SettingsSection(file_skill_root=value)


async def test_two_sessions_load_edited_authority_even_if_disk_differs(workspace):
    workspace.config.settings.file_skill_root = "custom"
    path = "custom/demo/SKILL.md"
    first = await _write(workspace, path, source("初稿"), "skill-create")
    for mode in (CHATTER_RUNTIME_KEY, HEARTBEAT_RUNTIME_KEY):
        assert await loader(workspace, mode).execute("demo") == (True, {
            "name": "demo", "provider": "filesystem", "content": "初稿",
            "resourceBase": {"kind": "directory", "path": "custom/demo"},
        })
    from pathlib import Path
    (Path(workspace.config.settings.workspace_path) / path).write_text("untrusted projection")
    ok, read = await LifeEngineReadFileTool(plugin=workspace).execute(file_path=path)
    assert ok
    second = await _write(workspace, path, source("修订"), "skill-edit", read["expected_version"])
    assert first["version_id"] != second["version_id"]
    for mode in (CHATTER_RUNTIME_KEY, HEARTBEAT_RUNTIME_KEY):
        ok, value = await loader(workspace, mode).execute("demo")
        assert ok and value["content"] == "修订"


@pytest.mark.parametrize(("fields", "body", "error", "field"), [
    ("name: other\ndescription: 说明", "正文", "InvalidSkillFormat", "name"),
    ("name: demo", "正文", "InvalidSkillFormat", "description"),
    ("name: demo\ndescription: 说明", "", "InvalidSkillFormat", "content"),
    ("name: demo\ndescription: 问\ndisable-model-invocation: true", "不应交付", "SkillModelInvocationDisabled", None),
    ("name: demo\ndescription: 问\ndisable-model-invocation: maybe", "不应交付", "InvalidSkillFormat", "disable-model-invocation"),
    ("name: demo\ndescription: 问\nname: demo", "正文", "InvalidSkillFormat", "frontmatter"),
])
async def test_skill_document_diagnostics(workspace, fields, body, error, field):
    path = "skills/learning/demo/SKILL.md"
    await _write(workspace, path, source(body, fields), "skill-invalid")
    ok, failure = await loader(workspace).execute("demo")
    assert not ok and failure["error"] == error and failure["path"] == path
    assert failure.get("field") == field
    assert "file_ref" not in failure and "content" not in failure


async def test_missing_scope_and_oversized_pinned_read(workspace):
    tool = loader(workspace)
    for name in ("../secret", "A", "demo\n", "", "demo/sub"):
        assert await tool.execute(name) == (False, "InvalidSkillName")
    assert not (await loader(workspace, "wrong").execute("demo"))[0]
    assert not (await loader(workspace, CHATTER_RUNTIME_KEY, stream="unknown").execute("demo"))[0]
    assert (await tool.execute("demo"))[1]["error"] == "ManagedSkillNotFound"
    path = "skills/learning/demo/SKILL.md"
    first = await _write(workspace, path, source("第一版材料" * 1400), "skill-long")
    ok, error = await tool.execute("demo")
    assert not ok and error["error"] == "SkillContentExceedsBudget"
    ok, head = await LifeEngineReadFileTool(plugin=workspace).execute(file_path=path)
    assert ok
    await _write(workspace, path, source("新正文"), "skill-new", head["expected_version"])
    ok, original = await LifeEngineReadFileTool(plugin=workspace).execute(**error["read"], offset=6, limit=1)
    assert ok and original["subject_version_id"] == first["version_id"]
    assert "第一版材料" in original["content"]


async def test_unregistered_files_and_directory_alias_never_load(workspace):
    from pathlib import Path
    root = Path(workspace.config.settings.workspace_path)
    package = root / "skills/learning/demo"
    package.mkdir(parents=True)
    (package / "SKILL.md").write_text(source("loose unregistered bytes"))
    assert (await loader(workspace).execute("demo"))[1]["error"] == "ManagedSkillNotFound"
    await _write(workspace, "notes/private/SKILL.md", source("private"), "private-skill")
    (package.parent / "alias").symlink_to(root / "notes/private", target_is_directory=True)
    assert await loader(workspace).execute("alias") == (False, "SkillPathAliasDenied")
