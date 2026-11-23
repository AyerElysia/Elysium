"""Care opportunities use a single recipient and leave outreach explicit."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.life_engine.service.care_pool import (
    CARE_CAPACITY_REVIEW_EVENT,
    CARE_EMERGENCE_EVENT,
    CARE_EMERGENCE_SOURCE,
)
from plugins.life_engine.service.event_bus import LifeEvent
from plugins.life_engine.service.personal_opportunities import (
    CARE_EMERGENCE_KIND,
    DELIVERY_NAMESPACE,
    PersonalOpportunities,
)
from src.core import managers
from src.core.utils.llm_tool_call import ToolCallExecutionResult
from src.kernel.llm import ToolCall, ToolResult
from test.plugins.life_engine.test_chatter_qq_delivery_review import driver as driver


async def test_opportunity_startup_uses_life_engine_workspace_template(tmp_path) -> None:
    from plugins.life_engine.service.core import LifeEngineService

    workspace = tmp_path / "configured-workspace"
    workspace.mkdir()
    (workspace / "REVISIT.md").write_text("workspace fixture", encoding="utf-8")

    runtime = object()

    class StartupService:
        workspace_directory = LifeEngineService.workspace_directory

        def _workspace_dir(self):
            return workspace

        def runtime_state_store(self):
            return SimpleNamespace(runtime=runtime)

        def _get_life_event_store(self):
            return SimpleNamespace(runtime=runtime)

        def _cfg(self):
            return SimpleNamespace(opportunity=SimpleNamespace(
                silence_revisit_enabled=True, silence_revisit_minutes=30,
                revisit_default_delay_minutes=60, revisit_delay_min_minutes=5,
                revisit_delay_max_minutes=120, care_pool_capacity=5,
                care_quiet_min_minutes=30, care_quiet_max_minutes=60,
            ))

    personal = PersonalOpportunities(StartupService())
    assert await personal.revisit._prompt_template() == "workspace fixture"


def _event(kind: str, occurrence_id: str, stream_id: str = "") -> LifeEvent:
    return LifeEvent(
        event_id=occurrence_id,
        occurrence_id=occurrence_id,
        sequence=1,
        timestamp="2026-11-23T00:00:00+00:00",
        source=CARE_EMERGENCE_SOURCE,
        source_instance_id=CARE_EMERGENCE_SOURCE,
        channel="proactive",
        event_type=kind,
        content="fixture",
        stream_id=stream_id,
    )


def _scheduler(inbound: LifeEvent | None, care: SimpleNamespace) -> PersonalOpportunities:
    events = {}
    states = {}

    async def append(event: LifeEvent) -> LifeEvent:
        events[event.occurrence_id] = event
        return event

    async def put_state(*, namespace, state_key, payload, **_kwargs):
        states[namespace, state_key] = SimpleNamespace(payload=payload)

    personal = PersonalOpportunities.__new__(PersonalOpportunities)
    personal._queued_until = {}
    personal.ledger = SimpleNamespace(
        append=AsyncMock(side_effect=append),
        get_by_occurrence_id=AsyncMock(side_effect=events.get),
        latest_chat_global_inbound=AsyncMock(return_value=inbound),
    )
    personal.state = SimpleNamespace(
        get_state=AsyncMock(side_effect=lambda namespace, key: states.get((namespace, key))),
        put_state=AsyncMock(side_effect=put_state),
    )
    personal.service = SimpleNamespace(
        consciousness_registry=SimpleNamespace(get=Mock(return_value=SimpleNamespace(is_active=True))),
        _expression_instance_id_for_stream=Mock(return_value="chat_global"),
        _wake_stream_for_personal_opportunity=AsyncMock(return_value=True),
        _opportunity_wake_event=asyncio.Event(),
    )
    personal.appointments = SimpleNamespace(poll=AsyncMock())
    personal.revisit = None
    personal.care = care
    return personal


@pytest.mark.parametrize("active_stream", [True, False])
async def test_due_care_uses_only_the_selected_recipient_across_retries(
    active_stream, monkeypatch,
) -> None:
    inbound = _event("chat.message.received", "inbound", "origin")
    due = _event(CARE_EMERGENCE_EVENT, "care-due")
    manager = SimpleNamespace(
        get_stream_info=AsyncMock(return_value={"id": "origin"} if active_stream else None),
    )
    monkeypatch.setattr(managers, "get_stream_manager", lambda: manager)
    care = SimpleNamespace(
        capacity_review=AsyncMock(return_value=None),
        reserve_emergence=AsyncMock(return_value=due),
        due_renewals=AsyncMock(return_value=()),
        current_emergence=AsyncMock(return_value=True),
    )
    personal = _scheduler(inbound, care)
    awaken = personal.service._wake_stream_for_personal_opportunity
    wake_heartbeat = personal.service._opportunity_wake_event
    await personal.poll()
    assert await personal.chatter_current(due.occurrence_id, stream_id="origin") is active_stream
    assert await personal.heartbeat_current(due) is not active_stream
    assert wake_heartbeat.is_set() is not active_stream
    if active_stream:
        awaken.assert_awaited_once_with(due, kind=CARE_EMERGENCE_KIND, stream_id="origin")
        await personal.record_chatter_seen(due.occurrence_id, stream_id="origin")
        receipt = await personal.state.get_state(DELIVERY_NAMESPACE, personal._receipt_key(due))
        assert receipt.payload == {"occurrence_id": due.occurrence_id, "target": "chatter"}
        assert not await personal.chatter_current(due.occurrence_id, stream_id="origin")
        assert await personal.chatter_current(
            due.occurrence_id, stream_id="origin", already_delivered=True,
        )
    else:
        awaken.assert_not_awaited()

    manager.get_stream_info.return_value = None if active_stream else {"id": "origin"}
    await personal.poll()
    assert await personal.heartbeat_current(due) is not active_stream
    assert awaken.await_count == int(active_stream)
    manager.get_stream_info.assert_awaited_once()


async def test_capacity_review_wakes_only_heartbeat_without_any_inbound() -> None:
    review = _event(CARE_CAPACITY_REVIEW_EVENT, "care-review")
    care = SimpleNamespace(
        capacity_review=AsyncMock(return_value=review),
        current_capacity_review=AsyncMock(return_value=True),
    )
    personal = _scheduler(None, care)
    await personal.poll()
    personal.ledger.append.assert_awaited_once_with(review)
    personal.service._wake_stream_for_personal_opportunity.assert_not_awaited()
    assert personal.service._opportunity_wake_event.is_set()
    receipt, = personal.heartbeat_receipt_writes((review,))
    assert receipt["payload"] == {"occurrence_id": review.occurrence_id, "target": "heartbeat"}
    await personal.state.put_state(**receipt)
    assert not await personal.heartbeat_current(review)


async def test_care_only_turn_can_remove_but_cannot_default_to_recent_chat_outreach(driver) -> None:
    driver.runtime.unreads[0].extra["personal_opportunity_kind"] = CARE_EMERGENCE_KIND
    driver.outputs["remove"] = ToolCallExecutionResult(True, True)
    await driver.drive(
        ToolCall("text", "action-life_send_text", {"content": "internal concern"}),
        ToolCall("platform", "tool-platform_action", {}),
        ToolCall("remove", "tool-nucleus_care_pool", {"action": "remove", "item_id": "care"}),
    )
    assert driver.executions == ["remove"]
    results = {
        part.call_id: part.value
        for payload in driver.response.payloads
        for part in payload.content
        if isinstance(part, ToolResult)
    }
    assert "没有被选为联系对象" in results["text"]
    assert "没有被选为联系对象" in results["platform"]
