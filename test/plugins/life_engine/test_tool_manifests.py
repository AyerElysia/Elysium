"""意识工具清单契约测试（chat manifest 与静态文案对齐，防"未知的工具"回归）。

真实缺陷（2026-08-12）：chatter._build_primary_tool_guide 静态文案列出
`nucleus_bash` 和 `nucleus_grep_file` 等，
但 chat 意识 manifest 漏配这些工具 → 过滤后 usable_map 无此名 → 模型照文案调用
报"未知的工具"（tool-nucleus_grep_file / tool-nucleus_bash）。
本契约：文案中出现的核心工具必须存在于 chat manifest。
"""

import json
from pathlib import Path

import pytest

from plugins.life_engine.service.tool_manifests import (
    CONSCIOUSNESS_TOOL_MANIFESTS,
    get_tool_manifest,
    heartbeat_tool_classes,
)
from plugins.life_engine.tools import ALL_TOOLS
from plugins.life_engine.tools.dsh_file_contract import (
    DSH_FILE_TOOL_NAMES,
    LEGACY_FILE_TOOL_NAMES,
)

# 与 chatter.py `_build_primary_tool_guide` 核心工具文案对齐（注册名 = schema 名）
_CHAT_GUIDE_TOOLS = {
    "bash",
    "read",
    "grep",
    "edit",
    "write",
    "tool-nucleus_apply_patch",
    "glob",
    "web_search",  # 联网搜索公开网页
    "web_fetch",  # 打开 URL 提取正文
    "action-life_send_text",  # 发送文字给用户
    "action-life_pass_and_wait",  # 结束本轮
    "tool-nucleus_proactive_query",
    "action-life_send_to",
}


def test_chat_manifest_contains_guide_tools() -> None:
    """文案中列出的核心工具必须都在 chat 意识清单里（否则照文案调用会"未知的工具"）。"""
    chat = set(get_tool_manifest("chat"))
    missing = _CHAT_GUIDE_TOOLS - chat
    assert not missing, f"chat manifest 缺少文案中列出的工具: {sorted(missing)}"


def test_chat_manifest_keeps_registered_web_tools() -> None:
    """WEB_TOOLS 里实际注册的联网工具必须能通过 chat 清单过滤。"""
    from plugins.life_engine.tools.web_tools import WEB_TOOLS

    chat = set(get_tool_manifest("chat"))
    missing = {cls.to_schema()["function"]["name"] for cls in WEB_TOOLS} - chat
    assert not missing, f"chat manifest 丢掉了已注册的 Web 工具: {sorted(missing)}"


def test_chat_manifest_contains_file_tools() -> None:
    """文件读写/搜索类基础能力必须在 chat 清单（读日记/搜索 workspace 依赖它们）。"""
    chat = set(get_tool_manifest("chat"))
    required = {
        "grep",
        "read",
        "tool-nucleus_list_files",
        "edit",
        "tool-nucleus_apply_patch",
        "glob",
        "write",
    }
    missing = required - chat
    assert not missing, f"chat manifest 缺少文件类工具: {sorted(missing)}"
    names = {tool.tool_name for tool in ALL_TOOLS}
    assert "nucleus_apply_patch" in names
    assert "glob" in names


@pytest.mark.parametrize("kind", ["chat", "livestream", "voice_live", "memory_witness"])
def test_manifest_kind_declared(kind: str) -> None:
    """已声明的意识类型必须能取到清单（未声明的 kind 抛 KeyError 是设计）。"""
    manifest = get_tool_manifest(kind)
    assert isinstance(manifest, list)
    assert ("skill" in manifest) == (kind == "chat")
    assert ("generate_image" in manifest) == (kind == "chat")
    assert all(
        name in DSH_FILE_TOOL_NAMES
        or name in {"bash", "generate_image", "skill", "web_search", "web_fetch"}
        or name.startswith(("tool-", "action-"))
        for name in manifest
    )


@pytest.mark.parametrize("kind", ["chat", "livestream", "voice_live"])
def test_consciousness_manifests_restrict_direct_delivery_to_main_chat(kind: str) -> None:
    manifest = set(get_tool_manifest(kind))
    assert "tool-nucleus_proactive_query" in manifest
    assert ("action-life_send_to" in manifest) == (kind == "chat")
    assert ("bash" in manifest) == (kind == "chat")
    assert {
        "tool-nucleus_manage_thought_stream",
        "tool-nucleus_manage_attention_thread",
        "tool-nucleus_manage_initiative_seed",
        "tool-nucleus_reachability",
        "tool-nucleus_begin_outreach",
        "tool-nucleus_proactive_command",
        "tool-inner_dialogue",
    }.isdisjoint(manifest)
    assert "tool-nucleus_schedule_autonomy_intent" not in manifest


def test_retired_tool_entries_are_absent_at_every_registration_boundary() -> None:
    from plugins.life_engine.core.config import LifeEngineConfig
    from plugins.life_engine.core.plugin import LifeEnginePlugin

    retired = {
        "nucleus_download", "life_run_agent", "nucleus_schedule",
        "nucleus_learn", "nucleus_write_narrative",
        "nucleus_mkdir", "nucleus_run_agent", "inspect_media", "nucleus_view_screen",
        "nucleus_proactive_command", "inner_dialogue",
        "nucleus_web", "nucleus_batch_fetch", "nucleus_deep_research",
        "nucleus_bash", "nucleus_todo", "nucleus_save_media",
        "nucleus_read_memory_boundary", "nucleus_memory_continuity_review", "read_context_group",
        "nucleus_opportunity_query", "nucleus_opportunity_command", "nucleus_capability_call",
        "nucleus_relations", "recognize_voice", "nucleus_browser_fetch", "nucleus_web_search",
        *LEGACY_FILE_TOOL_NAMES,
    }
    for kind in ("chat", "livestream", "voice_live", "memory_witness"):
        assert {f"tool-{name}" for name in retired}.isdisjoint(get_tool_manifest(kind))
    heartbeat = {tool.tool_name for tool in heartbeat_tool_classes()}
    assert retired.isdisjoint(heartbeat)
    assert "bash" in heartbeat
    assert "glob" in heartbeat
    assert "life_send_to" not in heartbeat

    manifest = json.loads(Path("plugins/life_engine/manifest.json").read_text(encoding="utf-8"))
    components = {item["component_name"] for item in manifest["include"]}
    assert retired.isdisjoint(components)
    assert {"bash", "skill"} <= components

    plugin = LifeEnginePlugin.__new__(LifeEnginePlugin)
    plugin.config = LifeEngineConfig()
    plugin.config.chatter.enabled = True
    names = {
        getattr(component, "tool_name", None) or getattr(component, "action_name", None)
        for component in plugin.get_components()
    }
    assert "life_send_to" in names
    assert retired.isdisjoint(names)
    assert {"bash", "skill", "nucleus_appointment", "glob", "web_fetch", "web_search"} <= names


@pytest.mark.parametrize(
    ("chatter_enabled", "image_enabled", "registered"),
    [(True, True, True), (True, False, False), (False, True, False)],
)
def test_image_tool_registration_respects_chatter_and_opt_in(
    chatter_enabled: bool, image_enabled: bool, registered: bool,
) -> None:
    from plugins.life_engine.core.config import LifeEngineConfig
    from plugins.life_engine.core.plugin import LifeEnginePlugin
    from plugins.life_engine.tools.image_generation import GenerateImageTool

    plugin = LifeEnginePlugin.__new__(LifeEnginePlugin)
    plugin.config = LifeEngineConfig()
    plugin.config.chatter.enabled = chatter_enabled
    plugin.config.image_generation.enabled = image_enabled

    assert (GenerateImageTool in plugin.get_components()) is registered
    assert GenerateImageTool not in heartbeat_tool_classes()
    assert GenerateImageTool.to_schema()["function"]["name"] == "generate_image"
    manifest = json.loads(Path("plugins/life_engine/manifest.json").read_text(encoding="utf-8"))
    assert any(
        row["component_type"] == "tool" and row["component_name"] == "generate_image"
        for row in manifest["include"]
    )


def test_stream_bound_wake_and_followup_are_not_registered() -> None:
    assert "nucleus_tell_dfc" not in {tool.tool_name for tool in ALL_TOOLS}
    manifest_path = Path("plugins/life_engine/manifest.json")
    component_names = {
        str(item.get("component_name") or "")
        for item in json.loads(manifest_path.read_text(encoding="utf-8"))["include"]
    }
    assert "nucleus_tell_dfc" not in component_names
    assert "schedule_followup_message" not in component_names
    assert "nucleus_manage_autonomy_intent" not in component_names
    assert "web_fetch" in component_names
    assert "web_search" in component_names


def test_grep_sort_enum_has_no_empty_value() -> None:
    """Gemini rejects function declarations whose enum starts with ""."""
    from plugins.life_engine.tools.grep_tools import LifeEngineGrepFileTool

    schema = LifeEngineGrepFileTool.to_schema()
    fields = schema["function"]["parameters"]["properties"]
    enum = fields["filters"]["properties"]["sort"]["enum"]
    assert "" not in enum
    assert enum[0] == "auto"


class TestConsciousnessManifestContracts:
    def test_memory_witness_has_no_injected_tools(self) -> None:
        assert CONSCIOUSNESS_TOOL_MANIFESTS["memory_witness"] == []

    def test_chat_manifest_contains_deep_memory_and_platform_capabilities(
        self, registered_test_scene_extension,
    ) -> None:
        manifest = set(get_tool_manifest("chat"))
        assert {
            "tool-recall_context",
            "tool-nucleus_search_memory",
            "action-life_send_file",
            "action-life_send_image",
            "action-life_send_voice",
            "tool-platform_action",
            *registered_test_scene_extension.chat_tools,
        } <= manifest
        assert {
            "tool-nucleus_relate_file",
            "tool-nucleus_view_relations",
            "tool-nucleus_relations",
            "tool-recognize_voice",
            "tool-nucleus_forget_relation",
            "tool-nucleus_memory_stats",
            "tool-nucleus_save_media",
            "action-record_inner_monologue",
            "action-report_state",
            "tool-inner_query",
        }.isdisjoint(manifest)

    def test_chat_manifest_sends_directly_without_legacy_think_action(self) -> None:
        manifest = set(get_tool_manifest("chat"))

        assert "action-life_send_text" in manifest
        assert "action-think" not in manifest
        assert "tool-conversation_evidence" in manifest
        assert "tool-fetch_chat_history" not in manifest

    @pytest.mark.parametrize("kind", ["chat", "livestream", "voice_live"])
    def test_conversation_evidence_replaces_unbounded_history_tool(self, kind: str) -> None:
        manifest = set(get_tool_manifest(kind))
        assert "tool-conversation_evidence" in manifest
        assert "tool-fetch_chat_history" not in manifest

    @pytest.mark.parametrize("kind", ["chat", "independent_test_scene", "livestream"])
    def test_visible_expression_manifests_retire_standalone_think_action(
        self,
        kind: str,
        registered_test_scene_extension,
    ) -> None:
        assert "action-life_send_text" in get_tool_manifest(kind)
        assert "action-think" not in get_tool_manifest(kind)

    @pytest.mark.parametrize("kind", ["voice_live", "livestream"])
    def test_live_scenes_are_explicit_and_can_report_state(self, kind: str) -> None:
        assert kind in CONSCIOUSNESS_TOOL_MANIFESTS
        manifest = set(get_tool_manifest(kind))
        assert "action-report_state" in manifest
        assert "tool-inner_query" in manifest

    def test_unknown_kind_must_declare_manifest(self) -> None:
        assert "future_scene" not in CONSCIOUSNESS_TOOL_MANIFESTS
        with pytest.raises(KeyError, match="not declared"):
            get_tool_manifest("future_scene")
