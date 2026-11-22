"""Appointments round-trip through selected state and the Life Event ledger."""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from plugins.life_engine.opportunity import appointment_tool
from plugins.life_engine.opportunity.appointments import (
    AppointmentRejected,
    AppointmentStore,
    is_appointment_event,
)
from plugins.life_engine.service.event_bus import LifeEvent
from plugins.life_engine.storage.event_factory import open_life_event_store
from test.plugins.life_engine.test_runtime_state_storage_contract import _local_store


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


async def _create(store: AppointmentStore, *, via: str, decision: str, **schedule):
    return await store.command(
        "create",
        actor="chat_global",
        via=via,
        decision_id=decision,
        source_occurrence_id="chat:synthetic-original-message",
        stream_id="chat-synthetic-main" if schedule["target"] == "chatter" else "",
        fields={
            "content": "Synthetic alarm",
            "reason": "Explicit test agreement",
            "timezone": "Asia/Shanghai",
            **schedule,
        },
        now=_time("2026-11-22T08:00:00+08:00"),
    )


async def test_both_sessions_share_one_once_appointment_and_retry_exact_life_fact(
    tmp_path,
):
    async with _local_store(tmp_path) as (runtime, state):
        ledger = await open_life_event_store(runtime, initialize_schema=True)
        appointment = AppointmentStore(state)
        schedule = {"target": "chatter", "due_at": "2026-11-22T09:00:00+08:00"}
        ids = await asyncio.gather(
            _create(
                appointment, via="chatter", decision="tool:main-create", **schedule
            ),
            _create(
                AppointmentStore(state),
                via="heartbeat",
                decision="tool:heartbeat-create",
                **schedule,
            ),
        )
        assert ids[0] == ids[1]
        received: list[LifeEvent] = []

        async def not_seen(event: LifeEvent) -> bool:
            assert is_appointment_event(event, target="chatter")
            received.append(event)
            return False

        when = _time("2026-11-22T09:00:01+08:00")
        assert (
            await appointment.poll(publish=ledger.append, deliver=not_seen, now=when)
            == 0
        )
        assert await appointment.is_current(received[0])

        restored = AppointmentStore(state)

        async def seen(event: LifeEvent) -> bool:
            assert event == received[0]
            return True

        assert await restored.poll(publish=ledger.append, deliver=seen, now=when) == 1
        assert await restored.poll(publish=ledger.append, deliver=seen, now=when) == 0
        assert not await restored.is_current(received[0])
        assert await restored.is_current_revision(received[0])
        result = await restored.list(appointment_id=ids[0]["appointment_id"])
        assert result["appointment"]["status"] == "completed"
        assert (
            result["appointment"]["last_delivery"]["occurrence_id"]
            == received[0].occurrence_id
        )
        assert [event.occurrence_id for event in await ledger.read_tail()] == [
            received[0].occurrence_id
        ]


async def test_daily_appointment_coalesces_downtime_and_keeps_next_local_day(tmp_path):
    async with _local_store(tmp_path) as (runtime, state):
        ledger = await open_life_event_store(runtime, initialize_schema=True)
        appointment = AppointmentStore(state)
        created = await _create(
            appointment,
            via="heartbeat",
            decision="tool:daily-create",
            target="heartbeat",
            recurrence="daily",
            daily_time="09:00",
        )
        received: list[LifeEvent] = []

        async def confirm(event: LifeEvent) -> bool:
            assert is_appointment_event(event, target="heartbeat")
            assert event.stream_id == ""
            received.append(event)
            return True

        when = _time("2026-11-25T10:42:00+08:00")
        assert (
            await appointment.poll(publish=ledger.append, deliver=confirm, now=when)
            == 1
        )
        assert received[0].timestamp == "2026-11-25T01:00:00+00:00"
        result = await appointment.list(appointment_id=created["appointment_id"])
        assert result["appointment"]["next_due_at"] == "2026-11-26T01:00:00+00:00"

        revised = await appointment.command(
            "update",
            actor="chat_global",
            via="chatter",
            decision_id="tool:update-daily",
            source_occurrence_id="chat:synthetic-edit",
            appointment_id=created["appointment_id"],
            expected_revision=1,
            fields={"daily_time": "19:00"},
            now=when,
        )
        assert revised["next_due_at"] == "2026-11-26T11:00:00+00:00"
        assert (
            await appointment.poll(
                publish=ledger.append,
                deliver=confirm,
                now=_time("2026-11-25T20:00:00+08:00"),
            )
            == 0
        )
        assert (
            await appointment.poll(
                publish=ledger.append,
                deliver=confirm,
                now=_time("2026-11-26T20:00:00+08:00"),
            )
            == 1
        )
        assert received[1].timestamp == "2026-11-26T11:00:00+00:00"
        assert received[0].occurrence_id != received[1].occurrence_id


async def test_cancel_invalidates_persisted_pending_event_and_edit_requires_revision(
    tmp_path,
):
    async with _local_store(tmp_path) as (runtime, state):
        ledger = await open_life_event_store(runtime, initialize_schema=True)
        appointment = AppointmentStore(state)
        created = await _create(
            appointment,
            via="heartbeat",
            decision="tool:internal-create",
            target="heartbeat",
            due_at="2026-11-22T09:00:00+08:00",
        )

        async def deferred(event: LifeEvent) -> bool:
            return False

        when = _time("2026-11-22T09:00:02+08:00")
        assert (
            await appointment.poll(publish=ledger.append, deliver=deferred, now=when)
            == 0
        )
        (event,) = await ledger.read_tail()
        assert await appointment.is_current(event)
        cancel = {
            "actor": "chat_global",
            "via": "chatter",
            "decision_id": "tool:cancel",
            "source_occurrence_id": "chat:synthetic-cancel",
            "appointment_id": created["appointment_id"],
            "now": when,
        }
        with pytest.raises(AppointmentRejected, match="版本"):
            await appointment.command("cancel", expected_revision=2, **cancel)
        result = await appointment.command("cancel", expected_revision=1, **cancel)
        assert result["status"] == "cancelled"
        assert (
            await appointment.command("cancel", expected_revision=1, **cancel) == result
        )
        assert not await appointment.is_current(event)
        assert not await appointment.is_current_revision(event)
        assert (
            await appointment.poll(publish=ledger.append, deliver=deferred, now=when)
            == 0
        )
        assert await ledger.read_tail() == [event]


async def test_appointment_rejects_body_too_large_after_json_framing(tmp_path):
    async with _local_store(tmp_path) as (_, state):
        appointment = AppointmentStore(state)
        with pytest.raises(AppointmentRejected, match="编码后过长"):
            await _create(
                appointment,
                via="heartbeat",
                decision="tool:oversized-create",
                target="heartbeat",
                due_at="2026-11-22T09:00:00+08:00",
                content=chr(1) * 4000,
            )
        assert (await appointment.list())["appointments"] == []


async def test_heartbeat_tool_binds_chatter_target_to_exact_inbound(
    tmp_path, monkeypatch
):
    async with _local_store(tmp_path) as (runtime, state):
        ledger = await open_life_event_store(runtime, initialize_schema=True)
        await ledger.append(
            LifeEvent(
                event_id="chat_synthetic",
                occurrence_id="chat:synthetic-original",
                sequence=0,
                timestamp="2026-11-21T20:00:00+00:00",
                source="test_adapter",
                source_instance_id="chat_global",
                channel="chat",
                event_type="chat.message.received",
                content="Synthetic agreement",
                stream_id="chat-synthetic-main",
            )
        )
        store = AppointmentStore(state)
        service = SimpleNamespace(
            _appointment_store=store,
            _get_life_event_store=lambda: ledger,
            _cfg=lambda: SimpleNamespace(
                opportunity=SimpleNamespace(appointment_timezone="Asia/Shanghai"),
            ),
        )
        monkeypatch.setattr(
            appointment_tool, "_service_actor", lambda tool: (service, "chat_global")
        )
        tool = appointment_tool.LifeEngineAppointmentTool(None)
        tool._runtime_task_name = "core"
        tool._life_source_occurrence_id = "heartbeat:synthetic"
        tool._bind_runtime_context(
            stream_id="chat_global", tool_call_id="tool:synthetic"
        )
        fields = {
            "target": "chatter",
            "content": "Synthetic alarm",
            "reason": "Explicit test agreement",
            "due_at": "2099-11-22T09:00:00+08:00",
        }
        success, _ = await tool.execute("create", **fields)
        assert not success
        success, _ = await tool.execute(
            "create",
            target_stream_id="chat-other",
            source_occurrence_id="chat:synthetic-original",
            **fields,
        )
        assert not success
        success, result = await tool.execute(
            "create",
            source_occurrence_id="chat:synthetic-original",
            **fields,
        )
        assert success
        record = (await store.list(appointment_id=result["appointment_id"]))[
            "appointment"
        ]
        assert record["target_stream_id"] == "chat-synthetic-main"
        assert record["source_occurrence_id"] == "chat:synthetic-original"
