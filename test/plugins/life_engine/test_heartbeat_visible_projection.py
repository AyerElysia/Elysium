"""Identity preservation for runtime history shared with recent activity views.

Heartbeat input now uses raw ledger pages. These tests keep the still-shared
history deduplication boundary without reviving visible-projection consumption.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace

import pytest

from plugins.life_engine.service.event_builder import EventType, LifeEngineEvent
from plugins.life_engine.service.subconscious_context import without_exact_identity_copies


def _event(*, consumed: bool = False, content: str = "synthetic activity") -> LifeEngineEvent:
    return LifeEngineEvent(
        event_id="synthetic-identity-event",
        event_type=EventType.CONSCIOUS_ACTIVITY,
        timestamp="2026-11-21T00:00:00+00:00",
        sequence=1,
        source="synthetic-history-test",
        source_detail="isolated identity contract",
        content=content,
        heartbeat_context_consumed=consumed,
    )


@pytest.mark.parametrize("consumed_first", [False, True])
def test_exact_copy_preserves_confirmed_acknowledgement_in_either_order(consumed_first):
    unconsumed = _event()
    consumed = replace(unconsumed, heartbeat_context_consumed=True)
    events = [consumed, unconsumed] if consumed_first else [unconsumed, consumed]
    before = deepcopy(events)

    retained, dropped = without_exact_identity_copies(events)

    assert retained == [consumed]
    assert dropped == 1
    assert events == before
    assert unconsumed.heartbeat_context_consumed is False


def test_conflicting_same_identity_facts_are_retained_in_original_order():
    first = _event(content="synthetic first evidence")
    conflicting = replace(first, content="synthetic conflicting evidence")
    confirmed_copy = replace(first, heartbeat_context_consumed=True)

    retained, dropped = without_exact_identity_copies([first, conflicting, confirmed_copy])

    assert retained == [confirmed_copy, conflicting]
    assert dropped == 1
    assert first.heartbeat_context_consumed is False
    assert conflicting.heartbeat_context_consumed is False


def test_unique_history_keeps_source_order_and_exact_bodies():
    first = _event(content="synthetic original 中文")
    second = replace(first, event_id="synthetic-other-event", sequence=2)
    events = [second, first]
    before = deepcopy(events)

    retained, dropped = without_exact_identity_copies(events)

    assert retained == before
    assert dropped == 0
    assert events == before
