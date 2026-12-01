"""Heartbeat tool allowlist and invocation boundaries."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from plugins.life_engine.learning.tools import LEARNING_TOOLS
from plugins.life_engine.service.core import LifeEngineService
from plugins.life_engine.service.tool_manifests import (
    HEARTBEAT_TOOL_NAMES,
    LIFE_ENGINE_INTERNAL_MANIFEST,
)
from src.kernel.llm import ToolRegistry


@pytest.mark.parametrize("enabled", [False, True])
def test_heartbeat_pool_matches_allowlist_exactly(enabled: bool) -> None:
    service = LifeEngineService.__new__(LifeEngineService)
    if enabled:
        service._personal_opportunities = SimpleNamespace(
            plans=object(), mailbox=object(), workers=SimpleNamespace(cfg=SimpleNamespace(enabled=True)),
        )
    tools = service._get_nucleus_tools()
    names = tuple(
        str(getattr(tool, "tool_name", "") or getattr(tool, "action_name", "") or "")
        for tool in tools
    )
    optional = {"nucleus_plan_pool", "nucleus_goal", "nucleus_session_message",
                "subagent", "send_message", "list_agents"}
    expected = tuple(name for name in HEARTBEAT_TOOL_NAMES if enabled or name not in optional)
    assert names == expected
    assert "nucleus_learn" not in names
    assert "nucleus_write_narrative" not in names
    assert "author_self_continuity_checkpoint" not in names
    assert "read_context_group" not in names
    assert "web_search" in names
    assert "web_fetch" in names
    banned = {
        "nucleus_reflect_now",
        "nucleus_review_subject_document",
        "nucleus_list_subject_candidates",
        "nucleus_bash",
        "nucleus_run_agent",
        "nucleus_view_screen",
        "nucleus_batch_fetch",
        "nucleus_deep_research",
        "platform_action",
        "nucleus_trace",
        "nucleus_relations",
        "nucleus_memory_stats",
        "conversation_evidence",
        "fetch_chat_history",
        "fetch_life_memory",
    }
    assert banned.isdisjoint(names)
    schema_names = [tool.to_schema()["function"]["name"] for tool in tools]
    assert "tool-nucleus_learn" not in schema_names
    assert "action-author_self_continuity_checkpoint" not in schema_names
    if enabled:
        assert {"subagent", "send_message", "list_agents"} <= set(schema_names)
    assert "bash" in schema_names
    assert "bash" in LIFE_ENGINE_INTERNAL_MANIFEST
    assert "tool-bash" not in LIFE_ENGINE_INTERNAL_MANIFEST
    assert schema_names.count("skill") == 1
    assert "skill" in LIFE_ENGINE_INTERNAL_MANIFEST
    assert "tool-nucleus_skill" in schema_names
    assert "tool-read_context_group" not in schema_names
    assert "web_search" in schema_names
    assert "web_fetch" in schema_names
    assert "tool-nucleus_reflect_now" not in schema_names


def test_draining_disabled_worker_hides_dispatch_tools() -> None:
    service = LifeEngineService.__new__(LifeEngineService)
    service._personal_opportunities = SimpleNamespace(
        plans=object(), mailbox=object(), workers=SimpleNamespace(cfg=SimpleNamespace(enabled=False)),
    )
    names = {tool.to_schema()["function"]["name"] for tool in service._get_nucleus_tools()}
    assert names.isdisjoint({"subagent", "list_agents", "send_message"})
    assert "tool-nucleus_goal" in names


def test_learning_tool_classes_still_exist_outside_heartbeat() -> None:
    names = {cls.tool_name for cls in LEARNING_TOOLS}
    assert "nucleus_reflect_now" in names
    assert "nucleus_review_subject_document" in names
    assert "nucleus_learn" not in names


@pytest.mark.parametrize(
    "name",
    ["tool-nucleus_bash", "tool-nucleus_learn", "tool-nucleus_write_narrative", "tool-nucleus_todo",
     "tool-nucleus_web_search", "nucleus_browser_fetch", "tool-web_fetch", "tool-skill"],
)
async def test_unknown_heartbeat_tool_fails_closed(name: str) -> None:
    service = LifeEngineService.__new__(LifeEngineService)
    service.plugin = SimpleNamespace()
    registry = ToolRegistry()
    for cls in service._get_nucleus_tools():
        registry.register(cls)
    result, ok = await service._run_heartbeat_tool_call_execution(
        name,
        {},
        registry,
    )
    assert ok is False
    assert "未知工具" in str(result)


def test_heartbeat_tool_prefix_resolves_resident_schema() -> None:
    service = LifeEngineService.__new__(LifeEngineService)
    service.plugin = SimpleNamespace()
    registry = ToolRegistry()
    for cls in service._get_nucleus_tools():
        registry.register(cls)

    prefixed = service._resolve_heartbeat_tool_class(
        registry,
        "tool-nucleus_proactive_query",
    )
    bare = service._resolve_heartbeat_tool_class(
        registry,
        "nucleus_proactive_query",
    )
    assert prefixed is not None
    assert bare is prefixed

    # The new file loader and the existing procedural-memory manager coexist.
    load_skill = service._resolve_heartbeat_tool_class(registry, "skill")
    manage_skill = service._resolve_heartbeat_tool_class(registry, "nucleus_skill")
    assert load_skill is registry.get("skill")
    assert manage_skill is registry.get("tool-nucleus_skill")
    assert load_skill is not manage_skill
    bash = service._resolve_heartbeat_tool_class(registry, "bash")
    assert bash is not None
    assert bash.to_schema()["function"]["name"] == "bash"
    assert "life_engine_internal" in bash.chatter_allow
