"""life_engine 兼容工具暴露测试。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from plugins.life_engine.core import compat_tools
from plugins.life_engine.core.compat_tools import LifeInnerQueryTool
from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.core.plugin import LifeEnginePlugin


def test_life_engine_exposes_only_active_compat_tools_when_chatter_enabled() -> None:
    """意识实例只暴露活跃工具，不重新注册已收束的别名和零使用 action。"""
    config = LifeEngineConfig()
    config.chatter.enabled = True
    plugin = LifeEnginePlugin(config=config)

    component_names = {getattr(comp, "__name__", "") for comp in plugin.get_components()}

    assert "LifeThinkAction" not in component_names
    assert "LifeInnerDialogueTool" not in component_names
    assert "LifeSendToAction" in component_names
    assert "LifeRecordInnerMonologueAction" not in component_names
    assert "LifeMessageNucleusTool" not in component_names
    assert "LifeConsultNucleusTool" not in component_names
    assert "LifeSearchLifeMemoryTool" not in component_names
    assert "LifeRetrieveMemoryTool" not in component_names
    assert "LifeScheduleFollowupMessageAction" not in component_names
    assert not hasattr(compat_tools, "LifeThinkAction")
    assert not hasattr(compat_tools, "LifeScheduleFollowupMessageAction")


async def test_inner_query_awaits_async_world_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []

    class _FakeService:
        @staticmethod
        def resolve_consciousness_instance(stream_id: str) -> str:
            assert stream_id == "stream-query"
            return "instance-query"

        async def query_world(self, instance_id: str, query: str) -> str:
            calls.append((instance_id, query))
            return "traceable world answer"

    fake_plugin = SimpleNamespace(service=_FakeService())
    monkeypatch.setattr(
        "plugins.life_engine.core.compat_tools.get_plugin_manager",
        lambda: SimpleNamespace(
            get_plugin=lambda name: fake_plugin if name == "life_engine" else None
        ),
    )
    tool = LifeInnerQueryTool.__new__(LifeInnerQueryTool)
    tool.chat_stream = SimpleNamespace(stream_id="stream-query")

    ok, result = await tool.execute("what changed")

    assert ok is True
    assert result == "traceable world answer"
    assert calls == [("instance-query", "what changed")]
