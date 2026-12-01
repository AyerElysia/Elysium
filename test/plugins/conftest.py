"""plugins 层测试 fixtures。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.fixture
def mock_life_engine_plugin(tmp_path: Path):
    """模拟 life_engine 插件实例。"""
    from plugins.life_engine.core.config import LifeEngineConfig

    config = LifeEngineConfig()
    config.settings.workspace_path = str(tmp_path)
    return SimpleNamespace(config=config, logger=MagicMock())


@pytest.fixture
def synthetic_chatter_authority(monkeypatch: pytest.MonkeyPatch):
    """Provide explicit test-only authority while retaining the prefix guard."""
    from plugins.life_engine.core.chatter import LifeChatter

    monkeypatch.setattr(
        LifeChatter, "_load_subject_authority_texts",
        AsyncMock(return_value={"SOUL.md": "Synthetic engineering fixture."}),
    )
    monkeypatch.setattr(LifeChatter, "_load_workspace_markdown", lambda *args: "")


@pytest.fixture
def registered_test_scene_extension(monkeypatch: pytest.MonkeyPatch):
    """Provide an independent scene without loading any production scene plugin."""
    from plugins.life_engine.service import scene_extensions

    extension = scene_extensions.SceneExtension(
        kind="independent_test_scene",
        tools=("action-life_send_text", "action-report_state"),
        chat_tools=("tool-test_scene_entry",),
    )
    monkeypatch.setattr(scene_extensions, "_extensions", {})
    owner = object()
    scene_extensions.register_scene_extension(owner, extension)
    try:
        yield extension
    finally:
        scene_extensions.unregister_scene_extension(owner)
