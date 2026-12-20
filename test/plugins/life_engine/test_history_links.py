"""Synthetic, read-only Session turn linkage tests."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from plugins.life_engine.core.chatter import LifeChatter
from plugins.life_engine.initiative.reachability import (
    ReachabilityRow,
    project_reachable_surfaces,
)
from plugins.life_engine.service.event_bus import LifeEvent
from plugins.life_engine.service.history_links import turn_links


def _item(n: int, kind: str, **options) -> LifeEvent:
    fields = {
        "event_id": f"event-{n}",
        "occurrence_id": f"event-{n}",
        "sequence": n,
        "timestamp": "2026-12-20T00:00:00+00:00",
        "channel": "life",
        "stream_id": "a",
        "source": "life_chatter",
        "source_instance_id": "chat_global",
        "event_type": kind,
        "content": "{}",
        "correlation_id": "main-turn",
    }
    return LifeEvent(**{**fields, **options})


def _received(n: int, message_id: str, stream: str = "a") -> LifeEvent:
    return _item(
        n,
        "chat.message.received",
        channel="chat",
        stream_id=stream,
        source="adapter",
        correlation_id="",
        metadata={
            "chat": {
                "stream_id": stream,
                "direction": "received",
                "message_id": message_id,
            }
        },
    )


def _key(*ids: str) -> str:
    return LifeChatter._unread_turn_key(
        [SimpleNamespace(message_id=i) for i in ids], "a"
    )


def test_legacy_preserves_exact_stream_order_and_first_proven_batch() -> None:
    first, follow = _key("x", "y"), _key("x", "y", "z")
    events = [
        _received(1, "x"),
        _received(2, "x", "b"),
        _received(3, "y"),
        _item(4, "conscious_activity_model_turn", correlation_id=first),
        _received(5, "z"),
        _item(6, "conscious_activity_model_turn", correlation_id=follow),
    ]
    assert turn_links(events) == {1: first, 3: first, 4: first, 5: follow, 6: follow}
    events[3] = replace(events[3], correlation_id=_key("y", "x"))
    assert turn_links(events[:4]) == {4: _key("y", "x")}


def test_missing_or_ambiguous_evidence_cannot_invent_a_batch() -> None:
    key = _key("same")
    model = _item(4, "conscious_activity_model_turn", correlation_id=key)
    assert turn_links([model, _received(5, "same")]) == {4: key}
    assert turn_links([_received(1, "same"), _received(3, "same"), model]) == {4: key}
    assert (
        turn_links(
            [
                _received(1, "same"),
                _item(2, "conscious_activity_model_turn", source="other"),
            ]
        )
        == {}
    )
    assert turn_links(
        [
            _received(1, "first"),
            _received(2, ""),
            _received(3, "last"),
            replace(model, correlation_id=_key("first", "last")),
        ]
    ) == {4: _key("first", "last")}


@pytest.mark.parametrize("inputs", [[], None, ["event-2", "outside-window"], "event-1"])
def test_explicit_inputs_override_legacy_even_when_empty_or_malformed(inputs) -> None:
    key = _key("x")
    model = _item(
        3,
        "conscious_activity_model_turn",
        correlation_id=key,
        content=json.dumps(
            {"input_occurrence_ids": inputs, "final_attempt_id": "attempt"}
        ),
    )
    links = turn_links([_received(1, "x"), _item(2, "session.mail.sent"), model])
    assert links == (
        {2: key, 3: key} if inputs == ["event-2", "outside-window"] else {3: key}
    )


def test_heartbeat_activity_uses_run_identity_and_rejects_foreign_source() -> None:
    metadata = {"heartbeat_run_id": "run"}
    hb = _item(
        1,
        "conscious_activity_model_turn",
        source="life_engine_subconscious",
        source_instance_id="life_engine_subconscious",
        metadata=metadata,
        correlation_id="run:model-turn:0",
    )
    opts = {
        "source": "life_engine",
        "source_instance_id": "",
        "metadata": metadata,
        "stream_id": "",
        "correlation_id": "",
    }
    assert turn_links(
        [
            hb,
            _item(2, "tool_call", channel="tool", **opts),
            _item(3, "tool_result", channel="tool", **opts),
            _item(4, "heartbeat_reply", **opts),
            _item(5, "tool_call", channel="tool", metadata=metadata),
        ]
    ) == {
        1: "run",
        2: "run",
        3: "run",
        4: "run",
    }


def _send_pair():
    choice = _item(
        1,
        "conscious_activity_tool_call",
        channel="tool",
        event_id="a1:chosen",
        occurrence_id="a1:chosen",
        metadata={"call_id": "call-1", "tool_name": "action-life_send_text"},
    )
    delivery = _item(
        2,
        "chat.message.delivery_confirmed",
        channel="chat",
        source="adapter",
        causation_id="a1",
        metadata={
            "actor_type": "consciousness",
            "conscious_activity_lineage": {
                "conscious_activity_id": "a1",
                "tool_call_id": "call-1",
                "origin_stream_id": "a",
                "origin_turn_key": "main-turn",
            },
            "chat": {
                "stream_id": "a",
                "direction": "delivered",
                "chat_type": "private",
                "platform": "qq",
            },
        },
    )
    return choice, delivery


def test_lineage_requires_matching_choice_turn_surface_call_and_parent() -> None:
    choice, receipt = _send_pair()
    received = replace(
        receipt,
        sequence=3,
        occurrence_id="event-3",
        event_id="event-3",
        event_type="chat.message.delivery_unknown",
    )
    result = _item(4, "conscious_activity_tool_result", channel="tool")
    assert turn_links([choice, receipt, received, result]) == dict.fromkeys(
        [1, 2, 3, 4], "main-turn"
    )
    assert not turn_links([receipt])
    assert 2 not in turn_links([choice, replace(receipt, causation_id="different")])
    assert 2 not in turn_links([replace(choice, correlation_id="x"), receipt])
    assert 2 not in turn_links([replace(choice, stream_id="x"), receipt])
    assert 2 not in turn_links(
        [replace(choice, metadata={**choice.metadata, "call_id": "call-2"}), receipt]
    )


def test_cross_surface_requires_exact_destination() -> None:
    choice, receipt = _send_pair()
    [route] = project_reachable_surfaces(
        [
            ReachabilityRow(
                stream_id="b", platform="qq", chat_type="private", person_id="bob"
            )
        ]
    )
    direct = replace(
        choice,
        metadata={
            **choice.metadata,
            "tool_name": "action-life_send_to",
            "tool_args": route.public_projection(),
        },
    )
    delivered = replace(
        receipt,
        stream_id="b",
        metadata={
            **receipt.metadata,
            "chat": {**receipt.metadata["chat"], "stream_id": "b"},
        },
    )
    assert turn_links([direct, delivered]) == {1: "main-turn", 2: "main-turn"}
    assert 2 not in turn_links([direct, receipt])
    assert 2 not in turn_links([choice, delivered])


def test_legacy_wake_requires_trusted_trigger_and_exact_message_id() -> None:
    source = "infrastructure:chat-global-silence-revisit"
    wake = _item(
        1,
        "chat.silence_revisit.available",
        source=source,
        source_instance_id=source,
        channel="proactive",
    )
    key = _key(
        "personal_opportunity_"
        + hashlib.sha256(wake.occurrence_id.encode()).hexdigest()
    )
    model = _item(2, "conscious_activity_model_turn", correlation_id=key)
    assert turn_links([wake, model]) == {1: key, 2: key}
    assert turn_links([replace(wake, source="other"), model]) == {2: key}
    assert turn_links([replace(wake, stream_id="b"), model]) == {2: key}
    assert turn_links(
        [replace(wake, occurrence_id="other", event_id="other"), model]
    ) == {2: key}


def test_explicit_input_does_not_bypass_delivery_or_stream_checks() -> None:
    _, receipt = _send_pair()
    model = _item(
        4,
        "conscious_activity_model_turn",
        content=json.dumps({"input_occurrence_ids": ["event-1", "event-2", "event-3"]}),
    )
    assert turn_links([_received(1, "x", "b"), receipt, _received(3, "z"), model]) == {
        3: "main-turn",
        4: "main-turn",
    }
