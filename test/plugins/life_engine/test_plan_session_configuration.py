"""The plan and session communication features share the existing scheduler."""

from pathlib import Path

import pytest

from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.service.tool_manifests import (
    get_tool_manifest,
    heartbeat_tool_classes,
)


def test_plan_and_mail_default_to_explicit_activation() -> None:
    section = LifeEngineConfig.OpportunitySection()
    assert not section.session_mail_enabled
    assert not section.plans_enabled
    assert section.plan_blocked_windows == []
    mail_only = LifeEngineConfig.OpportunitySection(enabled=True, session_mail_enabled=True)
    assert mail_only.session_mail_enabled
    assert not mail_only.plans_enabled


@pytest.mark.parametrize(
    "overrides",
    [
        {"enabled": False},
        {"session_mail_enabled": False},
        {"plan_pool_capacity": 0},
        {"plan_resume_seconds": 0},
        {"plan_blocked_windows": ["25:00-08:00"]},
    ],
)
def test_plan_configuration_validates_its_runtime_dependencies(overrides) -> None:
    settings = {"enabled": True, "session_mail_enabled": True, "plans_enabled": True}
    with pytest.raises(ValueError):
        LifeEngineConfig(opportunity=settings | overrides)


def test_auto_update_preserves_plan_and_mail_switches(tmp_path: Path) -> None:
    path = tmp_path / "life_engine.toml"
    path.write_text(
        "[opportunity]\nenabled = true\nsession_mail_enabled = true\nplans_enabled = true\n",
        encoding="utf-8",
    )
    assert LifeEngineConfig.load(path, auto_update=True).opportunity.plans_enabled
    fresh = LifeEngineConfig.load(path).opportunity
    assert fresh.session_mail_enabled and fresh.plans_enabled


def test_goal_schema_resides_in_heartbeat_only() -> None:
    chat = set(get_tool_manifest("chat"))
    heartbeat = {tool.tool_name for tool in heartbeat_tool_classes()}
    assert {"tool-nucleus_plan_pool", "tool-nucleus_session_message"} <= chat
    assert "tool-nucleus_goal" not in chat
    assert {"nucleus_plan_pool", "nucleus_session_message", "nucleus_goal"} <= heartbeat
