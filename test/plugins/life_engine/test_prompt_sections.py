"""File-care census and legacy autonomy boundary tests."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

import pytest

from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.prompts.sections import inspect_handwritten_diary_clutter
from plugins.life_engine.service import LifeEngineService


@dataclass
class _DummyPlugin:
    config: LifeEngineConfig


def _make_config(tmp_path: Path) -> LifeEngineConfig:
    cfg = LifeEngineConfig()
    cfg.settings.enabled = True
    cfg.settings.workspace_path = str(tmp_path)
    return cfg


def _make_service(tmp_path: Path) -> LifeEngineService:
    return LifeEngineService(_DummyPlugin(config=_make_config(tmp_path)))


def test_legacy_schedule_is_rejected_without_target_lookup(
    tmp_path: Path,
) -> None:
    service = _make_service(tmp_path)
    with pytest.raises(RuntimeError, match="LegacyAutonomyReadOnly"):
        asyncio.run(
            service.schedule_autonomy_intent(
                kind="speak",
                motivation="想他了",
                delay_minutes=5,
                target_key="p-legacy",
            )
        )


def test_file_care_census_ignores_witness_and_quiet_folders(tmp_path: Path) -> None:
    diaries = tmp_path / "diaries"
    diaries.mkdir()
    (diaries / "2026-08-01.md").write_text("a", encoding="utf-8")
    (diaries / "2026-08-02.md").write_text("b", encoding="utf-8")
    witness = diaries / "witness"
    witness.mkdir()
    (witness / "x.md").write_text("w", encoding="utf-8")
    assert inspect_handwritten_diary_clutter(diaries) is None
    crowded = inspect_handwritten_diary_clutter(diaries, min_top_level=2)
    assert crowded is not None
    assert crowded["total"] == 2
    assert crowded["busiest_count"] == 1
