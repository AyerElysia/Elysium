"""Only verified final-attempt inputs belong to the main Session's model turn."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from plugins.life_engine.core.chatter import LifeChatter, _Phase, _WorkflowRuntime
from plugins.life_engine.service.chat_events import build_chat_message_event
from plugins.life_engine.service.core import LifeEngineService
from plugins.life_engine.service.event_builder import EventBuilder
from plugins.life_engine.service.event_bus import life_event_from_legacy
from src.core.models.message import Message
from src.kernel.llm import ROLE, LLMPayload, Text
from src.kernel.llm.context_delivery import build_effective_context_receipts
from src.kernel.llm.response import LLMResponse


def _message(mid: str, stream: str = "s1") -> Message:
    return Message(
        message_id=mid,
        time=datetime(2026, 12, 20, 1, 0, tzinfo=UTC),
        content="fixture text",
        sender_id="fixture-actor",
        sender_name="fixture",
        platform="test",
        chat_type="private",
        stream_id=stream,
    )


def _runtime() -> _WorkflowRuntime:
    return _WorkflowRuntime(
        response=LLMResponse(
            _stream=None,
            _upper=SimpleNamespace(),
            _auto_append_response=False,
            payloads=[],
            model_set=[],
            final_attempt_id="attempt-two",
        ),
        phase=_Phase.MODEL_TURN,
        history_merged=False,
        unreads=[],
        cross_round_seen_signatures=set(),
        unread_msgs_to_flush=[],
    )


def _compose(chatter, rt, messages, text):
    parts = chatter._compose_unread_user_content(
        rt,
        messages,
        text,
        SimpleNamespace(stream_id=messages[0].stream_id),
    )
    return LLMPayload(ROLE.USER, parts)


def _respond(chatter, rt, effective):
    response = rt.response
    chatter._register_chat_input_deliveries(response, rt)
    response.effective_context_receipts = build_effective_context_receipts(
        response._context_delivery_expectations,
        effective,
    )
    chatter._accept_chat_input_deliveries(rt, set())


async def test_input_receipts_preserve_exact_deltas_without_copying_chat(monkeypatch):
    chatter = LifeChatter.__new__(LifeChatter)
    monkeypatch.setattr(chatter, "_get_multimodal_cfg", lambda: None)
    rt = _runtime()
    first, second, delta = _message("one"), _message("two"), _message("three")
    initial = _compose(chatter, rt, [first, second], "first batch")
    followup = _compose(chatter, rt, [delta], "delta batch")
    _respond(chatter, rt, [initial, followup])
    actual = [
        build_chat_message_event(msg, direction="received").occurrence_id
        for msg in (first, second, delta)
    ]
    assert rt.accepted_input_ids == tuple(actual)
    assert not rt.pending_input_parts

    service = LifeEngineService.__new__(LifeEngineService)
    service._event_builder = EventBuilder(lambda: 1)
    service._queue_pending_events = AsyncMock()
    await chatter._record_conscious_tool_calls(
        service,
        [],
        rt.response,
        stream_id="s1",
        turn_occurrence_id="turn",
        source_instance_id="chat_global",
        fallback_model_turn_id="request",
        input_occurrence_ids=rt.accepted_input_ids,
    )
    [event] = service._queue_pending_events.await_args.args[0]
    authoritative = life_event_from_legacy(event)
    data = json.loads(authoritative.content)
    assert data["input_occurrence_ids"] == actual
    assert data["final_attempt_id"] == "attempt-two"
    assert authoritative.correlation_id == "turn"
    assert "batch" not in authoritative.content
    assert "fixture text" not in authoritative.content
    # A tool continuation with no new input must not claim the previous batch.
    _respond(chatter, rt, [initial, followup])
    assert rt.accepted_input_ids == ()


def test_trimmed_duplicate_and_wrong_surface_blocks_are_not_credited(monkeypatch):
    chatter = LifeChatter.__new__(LifeChatter)
    monkeypatch.setattr(chatter, "_get_multimodal_cfg", lambda: None)
    rt = _runtime()
    one = _message("shared", "s1")
    two = _message("shared", "s2")
    _compose(chatter, rt, [one], "first exact block")
    delta = _compose(chatter, rt, [two], "another block")
    _respond(chatter, rt, [LLMPayload(ROLE.USER, Text("first exact")), delta])
    assert rt.accepted_input_ids == (
        build_chat_message_event(two, direction="received").occurrence_id,
    )
    rt = _runtime()
    block = _compose(chatter, rt, [one], "repeated block")
    _respond(chatter, rt, [block, block])
    assert not rt.accepted_input_ids


def test_synthetic_wake_does_not_invent_chat_message(monkeypatch):
    chatter = LifeChatter.__new__(LifeChatter)
    monkeypatch.setattr(chatter, "_get_multimodal_cfg", lambda: None)
    rt = _runtime()
    wake = _message("synthetic")
    wake.extra = {
        "is_personal_opportunity_trigger": True,
        "personal_opportunity_occurrence_id": "wake:1",
    }
    part = _compose(chatter, rt, [wake], "wake")
    _respond(chatter, rt, [part])
    assert not rt.accepted_input_ids
