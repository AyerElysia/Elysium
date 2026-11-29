"""Care opportunities use a single recipient and leave outreach explicit."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.life_engine.service.care_pool import (
    CARE_CAPACITY_REVIEW_EVENT,
    CARE_EMERGENCE_EVENT,
    CARE_EMERGENCE_SOURCE,
    CarePool,
)
from plugins.life_engine.service.event_bus import LifeEvent
from plugins.life_engine.service.opportunity_windows import DailyWindows
from plugins.life_engine.service.personal_opportunities import (
    CARE_EMERGENCE_KIND,
    DELIVERY_NAMESPACE,
    PersonalOpportunities,
)
from plugins.life_engine.storage.event_factory import open_life_event_store
from plugins.life_engine.storage.runtime_contracts import RuntimeStateConflict
from src.core import managers
from src.core.components.base.chatter import Success, Wait
from src.core.utils.llm_tool_call import ToolCallExecutionResult
from src.kernel.llm import Text, ToolCall, ToolResult
from test.plugins.life_engine.test_chatter_qq_delivery_review import driver as driver
from test.plugins.life_engine.test_runtime_state_storage_contract import _local_store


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
                appointment_timezone="Asia/Shanghai", schedule_timezone=None,
                care_windows=["11:30-13:30"], care_max_per_window=1,
                revisit_blocked_windows=["00:00-08:00"],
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
    if isinstance(care, SimpleNamespace):
        care.window_scheduling_enabled = False
    personal.care = care
    return personal


@pytest.mark.parametrize("has_inbound", [True, False])
async def test_windowed_care_routes_and_commits_exact_and_window_receipts(tmp_path, has_inbound) -> None:
    now = datetime(2026, 11, 23, 0, 45, tzinfo=UTC)
    inbound_at = now - timedelta(seconds=2)
    inbound = replace(
        _event("chat.message.received", "inbound-window", "origin"),
        event_id="chat_window_fixture",
        recorded_at=inbound_at.isoformat(), timestamp=inbound_at.isoformat(),
        source_instance_id="chat_global", channel="chat",
    ) if has_inbound else None

    async with _local_store(tmp_path) as (runtime, store):
        events = await open_life_event_store(runtime, initialize_schema=True)
        schedule = DailyWindows("Asia/Shanghai", ["08:00-09:00", "11:30-13:30"])
        care = CarePool(
            store, event_store=events, now=lambda: now,
            schedule=schedule, window_max_appearances=1,
            sample_window_offset=lambda earliest, _latest: earliest,
        )
        await care.manage(
            actor="chat_global", operation_id="fixture-point",
            source_occurrence_id="fixture-origin", source_instance_id="chat_global",
            tool_call_id="fixture-tool", action="add",
            content="a private fixture point", reason="fixture",
        )
        personal = _scheduler(inbound, care)
        personal.ledger = events
        personal.state = store
        personal.latest_inbound = AsyncMock(return_value=inbound)
        personal._active_care_stream = AsyncMock(side_effect=lambda stream_id: stream_id)
        await personal.poll()
        event, = await care.reserve_window_emergences()
        assert await events.get_by_occurrence_id(event.occurrence_id) is not None
        wake = personal.service._wake_stream_for_personal_opportunity
        if has_inbound:
            wake.assert_awaited_once()
            assert wake.await_args.args[0].occurrence_id == event.occurrence_id
            personal.latest_inbound.return_value = replace(
                inbound, event_id="chat_new", occurrence_id="chat:new", sequence=2,
                timestamp=now.isoformat(), recorded_at=now.isoformat(),
            )
        else:
            wake.assert_not_awaited()
            assert personal.service._opportunity_wake_event.is_set()
        assert await personal.chatter_current(event.occurrence_id, stream_id="origin") is has_inbound
        assert await personal.heartbeat_current(event) is not has_inbound

        # A request started in the slot can commit its exact delivery after close.
        now = datetime(2026, 11, 23, 1, 0, tzinfo=UTC)
        assert not await personal.chatter_current(event.occurrence_id, stream_id="origin")
        assert not await personal.heartbeat_current(event)
        if has_inbound:
            await personal.record_chatter_seen(event.occurrence_id, stream_id="origin")
            await personal.record_chatter_seen(event.occurrence_id, stream_id="origin")
        else:
            await personal._record_seen(event, target="heartbeat")
        assert await personal._has_seen(event)
        seen_items = await care._seen_items(event.metadata["care_draw_round"])
        expected = {event.metadata["care_item_id"]} if has_inbound else set()
        assert seen_items == expected

        heart_writes = personal.heartbeat_receipt_writes((event,))
        assert len(heart_writes) == 3
        for write in heart_writes:
            assert await store.get_state(write["namespace"], write["state_key"]) is not None

        # A second occurrence contesting the same slot must also roll back its exact receipt.
        competing = replace(event, occurrence_id="competing-occurrence", event_id="competing-occurrence")
        with pytest.raises(RuntimeStateConflict):
            await personal._record_seen(competing, target="heartbeat")
        assert not await personal._has_seen(competing)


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


def _care_turn(driver, *, chat_type: str = "private") -> str:
    driver.stream.chat_type = chat_type
    driver.unread.extra["personal_opportunity_kind"] = CARE_EMERGENCE_KIND
    return driver.unread.extra["personal_opportunity_occurrence_id"]


def _tool_results(driver) -> dict[str, object]:
    return {
        part.call_id: part.value
        for payload in driver.response.payloads
        for part in payload.content
        if isinstance(part, ToolResult)
    }


@pytest.mark.parametrize("platform", ["qq", "feishu"])
async def test_seen_current_care_can_send_native_text_on_its_private_stream(
    driver, platform,
) -> None:
    occurrence_id = _care_turn(driver)
    driver.stream.platform = platform
    driver.outputs["text"] = ToolCallExecutionResult(True, True)

    await driver.drive(ToolCall(
        "text",
        "action-life_send_text",
        {"content": "fixture check-in", "thought": "fixture reason"},
    ))

    assert driver.executions == ["text"]
    driver.service.personal_opportunity_current.assert_awaited_with(
        occurrence_id, stream_id=driver.stream.stream_id, already_delivered=True,
    )
    assert driver.unread.extra["life_turn_scope"]["care_only"] is True
    assert _tool_results(driver)["text"] == "fixture result"


@pytest.mark.parametrize(
    "chat_type,seen,current,extra_args",
    [
        pytest.param("group", True, True, {}, id="group"),
        pytest.param("private", False, True, {}, id="unseen"),
        pytest.param("private", True, False, {}, id="stale"),
        pytest.param("private", True, True, {"reply_to": "quote"}, id="explicit-quote"),
        pytest.param("private", True, True, {"target_key": "alternate"}, id="explicit-target"),
    ],
)
async def test_care_native_text_requires_current_exact_private_stream(
    driver, chat_type, seen, current, extra_args,
) -> None:
    occurrence_id = _care_turn(driver, chat_type=chat_type)
    if not seen:
        driver.runtime.seen_personal_opportunities.remove(occurrence_id)
    driver.service.personal_opportunity_current.return_value = current
    driver.outputs["text"] = ToolCallExecutionResult(True, True)

    await driver.drive(ToolCall(
        "text",
        "action-life_send_text",
        {"content": "fixture check-in", "thought": "fixture reason", **extra_args},
    ))

    assert driver.executions == []
    assert _tool_results(driver)["text"] != "fixture result"


async def test_care_only_turn_can_remove_but_cannot_use_generic_platform_send(driver) -> None:
    _care_turn(driver)
    driver.outputs["platform"] = ToolCallExecutionResult(True, True)
    driver.outputs["remove"] = ToolCallExecutionResult(True, True)
    await driver.drive(
        ToolCall("platform", "tool-platform_action", {}),
        ToolCall("remove", "tool-nucleus_care_pool", {"action": "remove", "item_id": "care"}),
    )
    assert driver.executions == ["remove"]
    results = _tool_results(driver)
    assert results["platform"] != "fixture result"
    assert results["remove"] == "fixture result"


async def test_same_turn_care_pass_does_not_preempt_authorized_text(driver) -> None:
    _care_turn(driver)
    driver.outputs["text"] = ToolCallExecutionResult(True, True)

    outcome = await driver.drive(
        ToolCall("wait", "action-life_pass_and_wait", {"reason": "done"}),
        ToolCall(
            "text",
            "action-life_send_text",
            {"content": "fixture check-in", "thought": "fixture reason"},
        ),
    )

    assert isinstance(outcome, Wait)
    assert driver.executions == ["text"]
    results = _tool_results(driver)
    assert list(results) == ["text", "wait"]
    assert results["text"] == "fixture result"


@pytest.mark.parametrize("status", ["delivery_failed", "delivery_unknown"])
async def test_same_turn_care_pass_preserves_qq_delivery_review(driver, status) -> None:
    _care_turn(driver)
    driver.outputs["text"] = ToolCallExecutionResult(True, False, technical_outcome=status)

    outcome = await driver.drive(
        ToolCall("wait", "action-life_pass_and_wait", {"reason": "done"}),
        ToolCall(
            "text",
            "action-life_send_text",
            {"content": "fixture check-in", "thought": "fixture reason"},
        ),
    )

    assert isinstance(outcome, Success)
    assert driver.executions == ["text"]
    assert driver.runtime.qq_delivery_review is not None
    assert any(
        isinstance(part, Text) and part.text.startswith(f'<qq_delivery_review outcome="{status}">')
        for payload in driver.response.payloads
        for part in payload.content
    )
