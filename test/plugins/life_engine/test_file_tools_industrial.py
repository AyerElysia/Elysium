from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.service.tool_manifests import (
    get_tool_manifest,
    heartbeat_tool_classes,
)
from plugins.life_engine.tools._utils import resolve_registry_tool
from plugins.life_engine.tools.file_tools import (
    FILE_CHATTER_ALLOW,
    LifeEngineApplyPatchTool,
    LifeEngineEditFileTool,
    LifeEngineGlobFileTool,
    LifeEngineReadFileTool,
    LifeEngineWriteFileTool,
)
from plugins.life_engine.tools.grep_tools import LifeEngineGrepFileTool
from plugins.life_engine.trace.store import AsyncLocalLifeTraceStore, LifeTraceStore


def _plugin(tmp_path: Path) -> SimpleNamespace:
    config = LifeEngineConfig()
    config.settings.workspace_path = str(tmp_path)
    service = SimpleNamespace(
        _selectable_storage_enabled=False,
        life_trace_store=lambda: AsyncLocalLifeTraceStore(tmp_path),
    )
    return SimpleNamespace(config=config, service=service)


async def test_apply_patch_tool_updates_file_and_records_trace(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    target = tmp_path / "notes" / "page.md"
    target.parent.mkdir()
    target.write_text("aaa\nbbb\nccc\nddd\n", encoding="utf-8")

    ok, payload = await LifeEngineApplyPatchTool(plugin=plugin).execute(
        """*** Begin Patch
*** Update File: notes/page.md
@@
 aaa
-bbb
+BBB
 ccc
@@
 ccc
-ddd
+DDD
*** End Patch
""",
        reason="industrial edit",
    )
    assert ok is True
    assert isinstance(payload, dict)
    assert payload["action"] == "apply_patch"
    assert payload["files"][0]["operation"] == "update"
    assert payload["files"][0]["trace_id"].startswith("trace_")
    assert target.read_text(encoding="utf-8") == "aaa\nBBB\nccc\nDDD\n"
    records = LifeTraceStore(tmp_path).history("notes/page.md")
    assert records[0].operation == "update"
    assert records[0].reason == "industrial edit"


async def test_apply_patch_can_update_standing_prompt_file(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    (tmp_path / "SOUL.md").write_text("original\n", encoding="utf-8")
    ok, payload = await LifeEngineApplyPatchTool(plugin=plugin).execute(
        """*** Begin Patch
*** Update File: SOUL.md
@@
-original
+rewritten
*** End Patch
"""
    )
    assert ok is True
    assert isinstance(payload, dict)
    assert (tmp_path / "SOUL.md").read_text(encoding="utf-8") == "rewritten\n"


async def test_write_file_rejects_empty_soul(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    (tmp_path / "SOUL.md").write_text("original\n", encoding="utf-8")
    ok, error = await LifeEngineWriteFileTool(plugin=plugin).execute(
        "SOUL.md",
        "   \n",
        reason="empty soul cannot be assembled",
    )
    assert ok is False
    assert "StandingPromptSoulEmpty" in str(error)
    assert (tmp_path / "SOUL.md").read_text(encoding="utf-8") == "original\n"


async def test_apply_patch_rejects_deleting_standing_prompt_file(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    (tmp_path / "MEMORY.md").write_text("keep\n", encoding="utf-8")
    ok, error = await LifeEngineApplyPatchTool(plugin=plugin).execute(
        """*** Begin Patch
*** Delete File: MEMORY.md
*** End Patch
"""
    )
    assert ok is False
    assert "StandingPromptPathProtected" in str(error)
    assert (tmp_path / "MEMORY.md").read_text(encoding="utf-8") == "keep\n"


async def test_write_standing_prompt_commits_selected_store_before_disk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test.plugins.life_engine.test_minimal_subject_file_continuity import (
        _ACTOR_ID,
        _bound_write_tool,
        _memory_plugin,
    )
    from test.plugins.life_engine.test_subject_document_storage_contract import _local_store

    async with _local_store(tmp_path) as (_, store, _):
        data_root = tmp_path / "data"
        plugin, _, _ = _memory_plugin(store, data_root=data_root, monkeypatch=monkeypatch)
        ok, payload = await _bound_write_tool(plugin, source_id="activity:original").execute(
            "SOUL.md", "original\n",
        )
        assert ok, payload
        target = data_root / "life_engine_workspace/SOUL.md"
        read_ok, pinned = await LifeEngineReadFileTool(plugin=plugin).execute("SOUL.md")
        assert read_ok, pinned
        commits = []
        original_append = store.append_version

        async def checked_append(command):
            assert target.read_bytes() == b"original\n"
            commits.append(command)
            return await original_append(command)

        monkeypatch.setattr(store, "append_version", checked_append)
        ok, payload = await _bound_write_tool(
            plugin, source_id="activity:standing-prompt-write",
        ).execute(
            "SOUL.md", "next-turn\n", reason="prompt must follow the write",
            expected_version=pinned["expected_version"],
        )
        assert ok, payload
        assert len(commits) == 1
        assert commits[0].logical_path == "life_engine_workspace/SOUL.md"
        assert commits[0].content_bytes == b"next-turn\n"
        assert commits[0].semantic_actor_id == _ACTOR_ID
        assert commits[0].semantic_source_id == "activity:standing-prompt-write"
        assert target.read_bytes() == b"next-turn\n"


async def test_edit_file_strips_read_line_prefixes(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    path = tmp_path / "notes.md"
    path.write_text("hello world\n", encoding="utf-8")
    ok, payload = await LifeEngineEditFileTool(plugin=plugin).execute(
        "notes.md",
        "1\thello world",
        "2\thello elysia",
        reason="strip prefixes",
    )
    assert ok is True
    assert isinstance(payload, dict)
    assert path.read_text(encoding="utf-8") == "hello elysia\n"


async def test_apply_patch_does_not_write_when_any_hunk_misses(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    first = tmp_path / "a.md"
    second = tmp_path / "b.md"
    first.write_text("keep-a\n", encoding="utf-8")
    second.write_text("keep-b\n", encoding="utf-8")
    ok, error = await LifeEngineApplyPatchTool(plugin=plugin).execute(
        """*** Begin Patch
*** Update File: a.md
@@
-keep-a
+changed-a
*** Update File: b.md
@@
-missing
+nope
*** End Patch
"""
    )
    assert ok is False
    assert "未找到" in str(error)
    assert first.read_text(encoding="utf-8") == "keep-a\n"
    assert second.read_text(encoding="utf-8") == "keep-b\n"


async def test_apply_patch_adds_and_deletes_in_one_call(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    gone = tmp_path / "old.md"
    gone.write_text("bye\n", encoding="utf-8")
    ok, payload = await LifeEngineApplyPatchTool(plugin=plugin).execute(
        """*** Begin Patch
*** Add File: notes/new.md
+hello
*** Delete File: old.md
*** End Patch
"""
    )
    assert ok is True
    assert isinstance(payload, dict)
    operations = {item["path"]: item["operation"] for item in payload["files"]}
    assert operations["notes/new.md"] == "add"
    assert operations["old.md"] == "delete"
    assert (tmp_path / "notes" / "new.md").read_text(encoding="utf-8") == "hello\n"
    assert gone.exists() is False


def test_file_tools_are_visible_to_chatter() -> None:
    for cls in (
        LifeEngineReadFileTool,
        LifeEngineWriteFileTool,
        LifeEngineEditFileTool,
        LifeEngineApplyPatchTool,
        LifeEngineGlobFileTool,
        LifeEngineGrepFileTool,
    ):
        assert "life_chatter" in cls.chatter_allow
        assert cls.chatter_allow == FILE_CHATTER_ALLOW or "life_chatter" in cls.chatter_allow


def test_heartbeat_and_chat_manifests_include_apply_patch() -> None:
    names = {
        getattr(cls, "tool_name", None) or getattr(cls, "action_name", "")
        for cls in heartbeat_tool_classes()
    }
    assert "nucleus_apply_patch" in names
    assert "glob" in names
    chat = set(get_tool_manifest("chat"))
    assert "tool-nucleus_apply_patch" in chat
    assert "glob" in chat
    schema = LifeEngineApplyPatchTool.to_schema()["function"]
    assert schema["name"] == "tool-nucleus_apply_patch"
    assert "input" in schema["parameters"]["required"]


def test_resolve_registry_tool_accepts_bare_and_prefixed_names() -> None:
    class _Registry:
        def __init__(self) -> None:
            self._tools = {"tool-nucleus_apply_patch": LifeEngineApplyPatchTool}

        def get(self, name: str):
            return self._tools.get(name)

    registry = _Registry()
    assert resolve_registry_tool(registry, "nucleus_apply_patch") is LifeEngineApplyPatchTool
    assert (
        resolve_registry_tool(registry, "tool-nucleus_apply_patch")
        is LifeEngineApplyPatchTool
    )
    assert resolve_registry_tool(registry, "missing") is None


async def test_glob_file_finds_markdown_by_mtime(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    older = tmp_path / "a.md"
    newer = tmp_path / "notes" / "b.md"
    newer.parent.mkdir()
    older.write_text("old\n", encoding="utf-8")
    newer.write_text("new\n", encoding="utf-8")
    older_stat = older.stat()
    os.utime(newer, (older_stat.st_atime, older_stat.st_mtime + 5))
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config.md").write_text("hidden\n", encoding="utf-8")
    (tmp_path / ".secret.md").write_text("hidden\n", encoding="utf-8")
    ok, payload = await LifeEngineGlobFileTool(plugin=plugin).execute("**/*.md")
    assert ok is True
    assert isinstance(payload, dict)
    paths = [item["path"] for item in payload["items"]]
    assert paths[0] == "notes/b.md"
    assert "a.md" in paths
    assert ".secret.md" not in paths
    assert not any(path.startswith(".git/") for path in paths)


async def test_dsh_edit_validates_exact_unique_text(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    target = tmp_path / "notes.md"
    target.write_text("hello hello", encoding="utf-8")
    editor = LifeEngineEditFileTool(plugin=plugin)
    for old, new in [("hello", "hi"), ("1\thello", "hi"), ("", "hi"), ("hello", "hello")]:
        ok, result = await editor.execute(
            file_path="notes.md", old_string=old, new_string=new,
        )
        assert not ok, result
        assert target.read_text(encoding="utf-8") == "hello hello"
    ok, result = await editor.execute(
        file_path="notes.md", old_string="hello", new_string="", replace_all=True,
    )
    assert ok, result
    assert target.read_text(encoding="utf-8") == " "


async def test_dsh_glob_braces_and_recursive_parts_are_root_relative(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path)
    for name in ("project/a.md", "project/deep/more/a.txt", "project/deep/a.csv", "other/a.md"):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("case", encoding="utf-8")
    tool = LifeEngineGlobFileTool(plugin=plugin)
    ok, result = await tool.execute(pattern="**/*.{md,txt}, **/*.csv", path="project")
    assert ok, result
    assert {item["path"] for item in result["items"]} == {
        "project/a.md", "project/deep/more/a.txt", "project/deep/a.csv"
    }
    ok, result = await tool.execute(pattern="*.md", path="project")
    assert ok, result
    assert [item["path"] for item in result["items"]] == ["project/a.md"]


async def test_dsh_glob_cursor_spans_multiple_pages(tmp_path: Path) -> None:
    tool = LifeEngineGlobFileTool(plugin=_plugin(tmp_path))
    for i in range(60):
        (tmp_path / f"snapshot-{i:02d}.txt").write_text("case", encoding="utf-8")
    ok, result = await tool.execute(pattern="*.txt", max_bytes=4096)
    assert ok, result
    seen = [item["path"] for item in result["items"]]
    cursor = result["continuation"]
    assert cursor.startswith("gfc1.")
    for _ in range(12):
        ok, result = await tool.execute(
            pattern="*.txt", continuation=cursor, max_bytes=4096,
        )
        assert ok, result
        assert len(str(result).encode("utf-8")) <= 4096
        seen.extend(item["path"] for item in result["items"])
        cursor = result["continuation"]
        if not cursor:
            break
    assert not cursor
    assert len(seen) == len(set(seen)) == 60
