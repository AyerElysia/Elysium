"""Proactive heartbeat de-excitation contracts."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.curiosity import CuriositySignal
from plugins.life_engine.service import LifeEngineService
from plugins.life_engine.service.event_builder import EventType, LifeEngineEvent


def _service(tmp_path: Path) -> LifeEngineService:
    config = LifeEngineConfig()
    config.settings.workspace_path = str(tmp_path)
    return LifeEngineService(SimpleNamespace(config=config))


def test_open_clue_alone_does_not_reset_heartbeat_idle(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service._state.idle_heartbeat_count = 4

    service._update_heartbeat_idle_count([])

    assert service._state.idle_heartbeat_count == 5


def test_passive_proactive_query_and_rest_do_not_reset_idle(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service._state.idle_heartbeat_count = 2

    service._update_heartbeat_idle_count(
        [
            ("nucleus_proactive_query", {"resource": "attention"}),
            ("nucleus_rest_heartbeat", {"duration_minutes": 30}),
        ]
    )

    assert service._state.idle_heartbeat_count == 3


def test_subject_chosen_proactive_command_resets_idle(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service._state.idle_heartbeat_count = 7

    service._update_heartbeat_idle_count(
        [("nucleus_care_pool", {"action": "update"})]
    )

    assert service._state.idle_heartbeat_count == 0


def test_legacy_impulse_engine_has_no_runtime_surface(tmp_path: Path) -> None:
    service = _service(tmp_path)

    assert service._cfg().drives.enabled is False
    assert not hasattr(service, "_impulse_engine")


def test_opportunity_page_omits_retired_attention_clues(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    service._proactive_authority = object()

    async def _page_attention(_query: object) -> object:
        return SimpleNamespace(
            items=(
                SimpleNamespace(
                    thread_id="melody",
                    status="open",
                    revision=1,
                    statement_excerpt="那段旋律",
                    excerpt_complete=True,
                    statement_bytes=12,
                ),
            )
        )

    async def _list_initiatives(*, include_released: bool = False) -> tuple[object, ...]:
        return ()

    service.page_attention_threads = _page_attention
    service.list_initiatives = _list_initiatives
    curiosity = service._get_curiosity_engine()
    asyncio.run(
        curiosity.save_signal(
            CuriositySignal(
                active=True,
                anchor="雨声里的停顿",
                why="还没有完全理解",
                unknown="那一刻为什么沉默",
            )
        )
    )
    page = asyncio.run(
        service._opportunity_bus.collect_and_render(config=service.plugin.config)
    )
    assert page is not None
    text = page.text
    assert "### 机会页" in text
    assert "#### 你留下的线索" not in text
    assert "#### 可见机会" in text
    assert "那段旋律" not in text
    assert "雨声里的停顿" in text or "那一刻为什么沉默" in text
    assert "好奇牵引" not in text
    assert "nucleus_manage_thought_stream" not in text
    assert "action=create" not in text
    assert "get_skill" not in text


@pytest.mark.parametrize(
    ("event_instance_id", "resolved_instance_id", "expected_instance_id"),
    [
        ("minecraft-main", "must-not-be-used", "minecraft-main"),
        (None, "chat_global", "chat_global"),
    ],
)
def test_epistemic_candidate_preserves_source_instance_or_stable_fallback(
    tmp_path: Path,
    event_instance_id: str | None,
    resolved_instance_id: str,
    expected_instance_id: str,
) -> None:
    service = _service(tmp_path)
    captured: dict[str, object] = {}

    class _Generator:
        async def review(self, **kwargs: object) -> CuriositySignal:
            captured.update(kwargs)
            return CuriositySignal.empty()

    async def _history(*_args: object, **_kwargs: object) -> str:
        return ""

    async def _meme() -> str:
        return ""

    async def _prefix() -> str:
        return ""

    service._get_curiosity_engine = lambda: _Generator()
    service._build_curiosity_prefix_prompt = _prefix
    service._build_curiosity_history_text = _history
    service._build_meme_awareness_text = _meme
    service.resolve_consciousness_instance = lambda _stream_id="": resolved_instance_id
    event = LifeEngineEvent(
        event_id="event-1",
        event_type=EventType.MESSAGE,
        timestamp="2026-08-06T12:00:00+08:00",
        sequence=7,
        source="test",
        source_detail="test",
        content="source content",
        stream_id="stream-1",
        source_instance_id=event_instance_id,
    )

    asyncio.run(service._run_curiosity_review(SimpleNamespace(), event))

    assert captured["source_event_id"] == "event-1"
    assert captured["source_stream_id"] == "stream-1"
    assert captured["source_instance_id"] == expected_instance_id
