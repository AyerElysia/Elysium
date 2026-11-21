"""A heartbeat only advances its raw ledger cursor after exact delivery."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins.life_engine.service.core import LifeEngineService
from plugins.life_engine.service.event_builder import LifeEngineState
from plugins.life_engine.service.event_bus import LifeEvent, RawEventStore
from plugins.life_engine.service.heartbeat_inbox import HeartbeatInbox
from plugins.life_engine.service.perception_gateway import PerceptionDeliveryUnverified
from src.kernel.llm.context_delivery import EffectiveContextReceipt


@pytest.fixture
def service(tmp_path):
    service = LifeEngineService.__new__(LifeEngineService)
    service._get_life_event_store = lambda: store
    service._cfg = lambda: SimpleNamespace(model=SimpleNamespace(task_name="test"))
    service._state = LifeEngineState()
    service._lock = asyncio.Lock()
    service._event_history = []
    service._pending_events = []
    service._state_dirty = False
    service._opportunity_runtime = None
    service._save_runtime_context = AsyncMock()
    store = RawEventStore(tmp_path)
    return service


async def _append(service, key, *, kind="chat.message.received", channel="chat"):
    return await service._get_life_event_store().append(
        LifeEvent(
            event_id=key,
            occurrence_id=key,
            sequence=0,
            timestamp="2026-11-21T00:00:00+00:00",
            event_type=kind,
            source="life_chatter",
            source_instance_id="chat_global",
            channel=channel,
            content=f"正文 {key}",
        )
    )


def _proof(page):
    return EffectiveContextReceipt(
        delivery_id=page.delivery_id,
        exact_present=True,
        expected_utf8_bytes=page.delivery_bytes,
        effective_utf8_bytes=page.delivery_bytes,
        expected_sha256=page.delivery_sha256,
        effective_sha256=page.delivery_sha256,
    )


async def _cursor(service):
    return await service._get_life_event_store().consumer_cursor(
        HeartbeatInbox.consumer_id
    )


@pytest.mark.parametrize("invalid", ["missing", "partial", "wrong_hash", "wrong_id"])
async def test_missing_or_inexact_attempt_keeps_events_for_retry(service, invalid):
    await _append(service, "first")
    inbox = service._heartbeat_inbox()
    page = await inbox.prepare()
    proof = _proof(page)
    proofs = {
        "missing": None,
        "partial": replace(proof, exact_present=False),
        "wrong_hash": replace(proof, effective_sha256="0" * 64),
        "wrong_id": replace(proof, delivery_id="wrong"),
    }
    with pytest.raises(PerceptionDeliveryUnverified):
        await service._commit_heartbeat_context(page, "", "first-run", proofs[invalid])

    assert not page.committed
    assert (await _cursor(service)).position == 0
    assert (await inbox.prepare()).content == page.content
    service._save_runtime_context.assert_not_awaited()


async def test_unconfirmed_runtime_save_preserves_new_arrivals_for_retry(service):
    first = await _append(
        service, "first", kind="conscious_activity_tool_call", channel="tool"
    )
    page = await service._heartbeat_inbox().prepare()

    async def fail(**_kwargs):
        await _append(service, "arrived-during-save")
        raise OSError("save failed")

    service._save_runtime_context.side_effect = fail
    with pytest.raises(OSError, match="save failed"):
        await service._commit_heartbeat_context(page, "", "first-run", _proof(page))
    assert (await _cursor(service)).position == 0
    assert not page.committed
    assert (await service._heartbeat_inbox().prepare()).selected_event_ids == [
        first.occurrence_id,
        "arrived-during-save",
    ]


async def test_exact_call_without_result_is_acknowledged_and_late_result_is_new(
    service,
):
    call = await _append(
        service, "call", kind="conscious_activity_tool_call", channel="tool"
    )
    page = await service._heartbeat_inbox().prepare()
    result = await _append(
        service, "late-result", kind="conscious_activity_tool_result", channel="tool"
    )
    await service._commit_heartbeat_context(page, "", "first-run", _proof(page))

    assert page.committed
    assert (await _cursor(service)).position == call.sequence
    restarted = HeartbeatInbox(
        RawEventStore(service._get_life_event_store().database_path.parent)
    )
    following = await restarted.prepare()
    assert following.selected_event_ids == [result.occurrence_id]
    assert "正文 call" not in following.content
    await service._commit_heartbeat_context(
        following, "", "second-run", _proof(following)
    )
    assert (await restarted.prepare()).content == ""
