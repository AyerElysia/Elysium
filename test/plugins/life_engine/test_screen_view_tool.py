from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.initiative import reachability
from plugins.life_engine.service.core import LifeEngineService
from plugins.life_engine.service.screen_share import ScreenFrame
from plugins.life_engine.tools import screen_view
from src.core.models.message import Message

_STREAM = "friend-dm"
_TEST_LEASE = "synthetic-test-lease"


@pytest.fixture
def runtime(monkeypatch):
    service = LifeEngineService.__new__(LifeEngineService)
    config = LifeEngineConfig(
        screen_view={
            "enabled": True,
            "owner_audience_ref": "person:screen-owner",
            "owner_stream_id": _STREAM,
        },
    )
    frame = ScreenFrame(b"image bytes", "image/png", 2, 3, _TEST_LEASE, "timestamp")
    broker = SimpleNamespace(
        active=True, test_mode=False, lease_id=_TEST_LEASE,
        capture=AsyncMock(return_value=frame), is_current=lambda item: item == frame,
    )
    service.screen_share = broker
    service._pending_screen_frame = None
    monkeypatch.setattr(service, "_cfg", lambda: config)
    monkeypatch.setattr(screen_view, "get_life_engine_service", lambda: service)
    monkeypatch.setattr(
        reachability, "load_reachable_surfaces",
        AsyncMock(return_value=(
            SimpleNamespace(
                stream_id=_STREAM, chat_type="private", audience_ref="person:screen-owner",
            ),
        )),
    )
    return service, broker, frame


def _owner(*, chat_type: str = "private", canonical_person_key: str = "screen-owner"):
    return Message(
        message_id="sample", platform="feishu", chat_type=chat_type, stream_id=_STREAM,
        sender_id="friend", identity_resolution_status="resolved",
        canonical_person_key=canonical_person_key,
    )


def _tool(trigger: Message, *, actor: str = "chat_global"):
    tool = screen_view.ViewScreenTool(plugin=SimpleNamespace())
    tool._bind_runtime_context(message=trigger, tool_call_id="call-1")
    tool._life_source_instance_id = actor
    return tool


async def test_screen_view_returns_metadata_and_consumes_frame_once(runtime):
    service, broker, frame = runtime
    success, result = await _tool(_owner()).execute()
    assert success and result == {
        "status": "frame_captured", "captured_at": "timestamp", "width": 2, "height": 3,
    }
    broker.capture.assert_awaited_once()
    assert service.take_screen_frame("other-call") is None
    assert service.take_screen_frame("call-1") is frame
    assert service.take_screen_frame("call-1") is None


@pytest.mark.parametrize(("chat_type", "owner", "actor"), [
    ("group", "screen-owner", "chat_global"),
    ("private", "different-person", "chat_global"),
    ("private", "screen-owner", "life_engine"),
])
async def test_screen_view_rejects_invalid_scope(runtime, chat_type, owner, actor):
    _, broker, _ = runtime
    assert await _tool(_owner(chat_type=chat_type, canonical_person_key=owner), actor=actor).execute() == (
        False, {"status": "unavailable"},
    )
    broker.capture.assert_not_awaited()


async def test_screen_revisit_must_be_current_and_bound_to_owner(runtime, monkeypatch):
    service, _, _ = runtime
    current = AsyncMock(return_value=True)
    monkeypatch.setattr(service, "personal_opportunity_current", current)
    message = _owner()
    message.sender_id = "life_engine_personal_opportunity"
    message.extra.update(
        is_personal_opportunity_trigger=True, personal_opportunity_kind="revisit",
        personal_opportunity_occurrence_id="revisit-1",
    )
    assert await service.screen_view_allowed(_STREAM, message)
    current.assert_awaited_once_with("revisit-1", stream_id=_STREAM, already_delivered=True)
    assert not await service.screen_view_allowed("another-dm", message)
    current.return_value = False
    assert not await service.screen_view_allowed(_STREAM, message)


async def test_synthetic_stream_never_uses_a_real_share_and_checks_live_lease(runtime):
    service, broker, _ = runtime
    message = Message(
        stream_id=screen_view.SCREEN_TEST_STREAM_ID, platform=screen_view.SCREEN_TEST_PLATFORM,
        chat_type="internal", sender_id=screen_view.SCREEN_TEST_SENDER,
        screen_share_test_lease=_TEST_LEASE,
    )
    assert not await service.screen_view_allowed(message.stream_id, message)
    broker.test_mode = True
    assert await service.screen_view_allowed(message.stream_id, message)
    assert not await service.screen_view_allowed(_STREAM, _owner())
    broker.lease_id = "a-new-connection"
    assert not await service.screen_view_allowed(message.stream_id, message)


async def test_screen_view_rechecks_revoked_share_before_handoff(runtime):
    service, broker, frame = runtime

    async def capture():
        broker.active = False
        return frame

    broker.capture = capture
    assert await _tool(_owner()).execute() == (False, {"status": "cancelled"})
    assert service.take_screen_frame("call-1") is None
