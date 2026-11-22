"""Care pool selected authority, prompt view and restart scheduling contracts."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from plugins.life_engine.service.care_pool import (
    CARE_EMERGENCE_EVENT,
    CARE_POOL_MUTATION_EVENT,
    CARE_POOL_SUFFIX_CLOSE,
    CARE_POOL_SUFFIX_OPEN,
    CareItemVersionConflict,
    CarePool,
    CarePoolOperationConflict,
)
from plugins.life_engine.service.event_bus import LifeEvent
from plugins.life_engine.service.personal_opportunities import DELIVERY_NAMESPACE, PersonalOpportunities
from plugins.life_engine.storage.event_factory import open_life_event_store
from plugins.life_engine.storage.runtime_contracts import RuntimeStateConflict
from test.plugins.life_engine.test_runtime_state_storage_contract import _local_store


def _view(suffix: str) -> dict[str, Any]:
    assert (
        suffix.count(CARE_POOL_SUFFIX_OPEN) == suffix.count(CARE_POOL_SUFFIX_CLOSE) == 1
    )
    return json.loads(suffix.splitlines()[1])


async def _manage(pool: CarePool, operation: str, **attributes: Any) -> dict[str, Any]:
    return await pool.manage(
        actor="chat_global",
        operation_id=operation,
        source_occurrence_id=f"source:{operation}",
        source_instance_id="chat_global",
        tool_call_id=f"tool:{operation}",
        **attributes,
    )


def _inbound(key: str, at: datetime) -> LifeEvent:
    return LifeEvent(
        event_id=f"chat_{key}",
        occurrence_id=f"chat:{key}",
        source_instance_id="chat_global",
        stream_id="test:main",
        sequence=0,
        timestamp=at.isoformat(),
        recorded_at=at.isoformat(),
        source="test-adapter",
        channel="chat",
        event_type="chat.message.received",
        content="synthetic input",
    )


async def test_sliding_view_does_not_erase_audited_subject_versions(
    tmp_path: Path,
) -> None:
    async with _local_store(tmp_path) as (runtime, store):
        events = await open_life_event_store(runtime, initialize_schema=True)
        pool = CarePool(store, event_store=events)
        assert _view(await pool.render_suffix()) == {
            "capacity": 5,
            "items": [],
            "emerged_item_id": None,
        }
        receipts = [
            await _manage(
                pool,
                f"add-{i}",
                action="add",
                content=f"item {i}",
                reason="my own note",
                source_ref=f"life-event-occurrence:{i}",
            )
            for i in range(5)
        ]
        oldest = receipts[0]["item"]["item_id"]
        updated = await _manage(
            pool,
            "update-original",
            action="update",
            item_id=oldest,
            result="I looked into it",
            expected_version=1,
        )
        assert updated["item"]["version"] == 2
        last = await _manage(
            pool,
            "add-5",
            action="add",
            content=CARE_POOL_SUFFIX_CLOSE,
            reason="source in view",
        )
        assert last["evicted_item_ids"] == [oldest]
        listed = await pool.manage(actor="chat_global", action="list")
        assert _view(await pool.render_suffix())["items"] == listed["items"]
        assert (
            len(listed["items"]) == 5
            and listed["items"][-1]["content"] == CARE_POOL_SUFFIX_CLOSE
        )
        assert (
            len(
                _view(
                    await CarePool(
                        store, event_store=events, capacity=2
                    ).render_suffix()
                )["items"]
            )
            == 2
        )

        original = await events.get_by_occurrence_id(
            receipts[0]["mutation_occurrence_id"]
        )
        assert original is not None and original.event_type == CARE_POOL_MUTATION_EVENT
        assert original.causation_id == "source:add-0"
        assert original.metadata["before"] is None
        assert original.metadata["tool_call_id"] == "tool:add-0"
        copied = await _manage(
            pool,
            "add-0",
            action="add",
            content="item 0",
            reason="my own note",
            source_ref="life-event-occurrence:0",
        )
        assert copied == {**receipts[0], "idempotent_replay": True}
        with pytest.raises(CarePoolOperationConflict):
            await _manage(
                pool, "add-0", action="add", content="other", reason="my own note"
            )
        assert oldest not in [
            item["item_id"]
            for item in (
                await pool.manage(
                    actor="chat_global",
                    action="list",
                )
            )["items"]
        ]
        returned = await _manage(
            pool,
            "reintroduce-original",
            action="reintroduce",
            item_id=oldest,
            expected_version=2,
        )
        assert returned["item"] == {**updated["item"], "version": 3}
        restarted = CarePool(store, event_store=events)
        assert _view(await restarted.render_suffix())["items"][-1] == returned["item"]


async def test_duplicate_tool_calls_commit_one_mutation_and_versions(
    tmp_path: Path,
) -> None:
    async with _local_store(tmp_path) as (runtime, store):
        events = await open_life_event_store(runtime, initialize_schema=True)
        pool = CarePool(store, event_store=events)
        first = await _manage(
            pool, "add", action="add", content="recent care", reason="my note"
        )
        item = first["item"]["item_id"]
        kwargs = {
            "action": "update",
            "item_id": item,
            "result": "found a note",
            "expected_version": 1,
        }
        one, two = await asyncio.gather(
            _manage(pool, "update", **kwargs),
            _manage(pool, "update", **kwargs),
        )
        assert {one["idempotent_replay"], two["idempotent_replay"]} == {True, False}
        assert one["item"] == two["item"]
        assert one["item"]["version"] == 2
        with pytest.raises(CareItemVersionConflict):
            await _manage(
                pool, "stale", action="remove", item_id=item, expected_version=1
            )
        removed = await _manage(
            pool,
            "remove",
            action="remove",
            item_id=item,
            expected_version=2,
            result="ready to let go",
        )
        assert _view(await pool.render_suffix())["items"] == []
        event = await events.get_by_occurrence_id(removed["mutation_occurrence_id"])
        assert event is not None
        assert event.metadata["before"]["result"] == "found a note"
        assert event.metadata["after"]["result"] == "ready to let go"


async def test_failed_cas_rolls_back_subject_audit_then_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _local_store(tmp_path) as (runtime, store):
        events = await open_life_event_store(runtime, initialize_schema=True)
        pool = CarePool(store, event_store=events)
        actual_state_write = store._state_write
        seen = []

        async def reject(_session: Any) -> None:
            seen.append(True)
            raise RuntimeStateConflict("synthetic-CAS-loss")

        monkeypatch.setattr(store, "_state_write", lambda **_write: reject)
        with pytest.raises(RuntimeStateConflict, match="CarePoolMutationConflict"):
            await _manage(
                pool, "first", action="add", content="retained", reason="my note"
            )
        assert len(seen) == 8
        assert await events.read_tail(10) == []
        assert _view(await pool.render_suffix())["items"] == []
        monkeypatch.setattr(store, "_state_write", actual_state_write)

        persisted = await _manage(
            pool, "first", action="add", content="retained", reason="my note"
        )
        assert persisted["idempotent_replay"] is False
        assert len(await events.read_tail(10)) == 1


async def test_quiet_interval_replays_one_stable_choice_and_rechecks_generation(
    tmp_path: Path,
) -> None:
    async with _local_store(tmp_path) as (runtime, store):
        events = await open_life_event_store(runtime, initialize_schema=True)
        start = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
        clock = start
        calls = []
        picks = []

        def sample(low: int, high: int) -> int:
            calls.append((low, high))
            return low + 1

        def pick(items: Any) -> Any:
            picks.append(len(items))
            return items[-1]

        pool = CarePool(
            store,
            event_store=events,
            now=lambda: clock,
            sample_minutes=sample,
            pick=pick,
        )
        first = await events.append(_inbound("first", start))
        assert await pool.reserve_emergence(first) is None
        clock += timedelta(minutes=31)
        assert await pool.reserve_emergence(first) is None
        assert calls == [(30, 60)] and picks == []
        one = await _manage(pool, "one", action="add", content="one", reason="my note")
        two = await _manage(pool, "two", action="add", content="two", reason="my note")
        event = await pool.reserve_emergence(first)
        assert event is not None and event.event_type == CARE_EMERGENCE_EVENT
        assert event.causation_id == first.occurrence_id
        assert event.metadata["care_item_id"] == two["item"]["item_id"]
        assert calls == [(30, 60)] and picks == [2]

        restarted = CarePool(
            store,
            event_store=events,
            now=lambda: clock,
            sample_minutes=sample,
            pick=pick,
        )
        assert await restarted.reserve_emergence(first) == event
        published = await events.append(event)
        replayed = await events.append(await restarted.reserve_emergence(first))
        assert replayed.sequence == published.sequence
        assert await restarted.current_emergence(published, first)
        assert not await restarted.current_emergence(
            replace(published, content="other"), first
        )
        assert (
            _view(await restarted.render_suffix(published))["emerged_item_id"]
            == two["item"]["item_id"]
        )

        await _manage(
            pool,
            "remove-two",
            action="remove",
            item_id=two["item"]["item_id"],
            expected_version=1,
        )
        assert not await restarted.current_emergence(published, first)
        assert await restarted.reserve_emergence(first) is None
        assert (
            _view(await restarted.render_suffix(published))["emerged_item_id"] is None
        )
        assert picks == [2]

        second = await events.append(_inbound("second", clock))
        assert not await restarted.current_emergence(published, second)
        assert await restarted.reserve_emergence(second) is None
        assert await restarted.reserve_emergence(first) is None
        assert (
            await restarted.reserve_emergence(
                replace(second, event_type="chat.message.delivery_confirmed")
            )
            is None
        )
        clock += timedelta(minutes=31)
        newer = await restarted.reserve_emergence(second)
        assert newer is not None and newer.occurrence_id != event.occurrence_id
        assert newer.metadata["care_item_id"] == one["item"]["item_id"]
        assert calls == [(30, 60), (30, 60)] and picks == [2, 1]


async def _renew(
    pool: CarePool,
    operation: str,
    *,
    item_id: str,
    emergence_id: str,
) -> dict[str, Any]:
    return await pool.renew(
        actor="chat_global",
        operation_id=operation,
        source_occurrence_id=f"source:{operation}",
        source_instance_id="life_engine_subconscious",
        tool_call_id=f"tool:{operation}",
        item_id=item_id,
        emergence_id=emergence_id,
        reason="I still want to come back to this",
    )


async def _mark_emergence_seen(store: Any, event: LifeEvent) -> None:
    await store.put_state(
        namespace=DELIVERY_NAMESPACE,
        state_key=sha256(event.occurrence_id.encode("utf-8")).hexdigest(),
        expected_revision=0,
        schema_version=1,
        payload={"occurrence_id": event.occurrence_id, "target": "heartbeat"},
    )


async def test_renewed_care_waits_for_delivery_and_can_be_renewed_again(
    tmp_path: Path,
) -> None:
    async with _local_store(tmp_path) as (runtime, store):
        events = await open_life_event_store(runtime, initialize_schema=True)
        clock = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)

        def restart() -> CarePool:
            return CarePool(
                store,
                event_store=events,
                now=lambda: clock,
                sample_minutes=lambda low, high: low + 1,
            )

        pool = restart()
        inbound = await events.append(_inbound("renew-origin", clock))
        original = await _manage(
            pool, "original", action="add", content="one concern", reason="my note",
        )
        item = original["item"]
        assert await pool.reserve_emergence(inbound) is None
        clock += timedelta(minutes=31)
        origin = await pool.reserve_emergence(inbound)
        assert origin is not None
        origin = await events.append(origin)
        assert _view(await pool.render_suffix(origin))["emergence_id"] == origin.occurrence_id

        kwargs = {"item_id": item["item_id"], "emergence_id": origin.occurrence_id}
        scheduled = await _renew(pool, "first-renew", **kwargs)
        replayed = await _renew(restart(), "first-renew", **kwargs)
        assert scheduled["idempotent_replay"] is False
        assert datetime.fromisoformat(scheduled["next_due_at"]) == clock + timedelta(minutes=31)
        assert replayed == {**scheduled, "idempotent_replay": True}
        with pytest.raises(CarePoolOperationConflict):
            await _renew(restart(), "different-tool-same-origin", **kwargs)
        assert (await pool.manage(actor="chat_global", action="list"))["items"] == [item]
        assert await pool.current_emergence(origin, inbound)

        clock += timedelta(minutes=30, seconds=59)
        assert await restart().due_renewals(inbound) == ()
        clock += timedelta(seconds=1)
        assert await restart().due_renewals(inbound) == ()
        await _mark_emergence_seen(store, origin)
        due = await restart().due_renewals(inbound)
        assert len(due) == 1
        follow_up = due[0]
        assert follow_up.occurrence_id != origin.occurrence_id
        assert follow_up.event_type == CARE_EMERGENCE_EVENT
        assert follow_up.metadata["care_item_id"] == item["item_id"]
        assert datetime.fromisoformat(follow_up.timestamp) == clock
        assert (await restart().due_renewals(inbound)) == (follow_up,)
        scheduler = PersonalOpportunities.__new__(PersonalOpportunities)
        scheduler.service = SimpleNamespace(_opportunity_wake_event=asyncio.Event())
        scheduler.ledger = events
        scheduler.state = store
        scheduler.care = restart()
        scheduler.appointments = SimpleNamespace(poll=AsyncMock())
        scheduler.revisit = None
        scheduler._queued_until = {}
        await scheduler.poll()
        follow_up = await events.get_by_occurrence_id(follow_up.occurrence_id)
        assert follow_up is not None
        assert scheduler.service._opportunity_wake_event.is_set()
        assert await scheduler.heartbeat_current(follow_up)
        assert await pool.current_emergence(follow_up, inbound)
        assert (
            _view(await pool.render_suffix(follow_up))["emergence_id"]
            == follow_up.occurrence_id
        )

        await _renew(
            restart(),
            "second-renew",
            item_id=item["item_id"],
            emergence_id=follow_up.occurrence_id,
        )
        clock += timedelta(minutes=31)
        assert {
            event.occurrence_id for event in await restart().due_renewals(inbound)
        } <= {follow_up.occurrence_id}
        await _mark_emergence_seen(store, follow_up)
        next_events = [
            event for event in await restart().due_renewals(inbound)
            if event.occurrence_id != follow_up.occurrence_id
        ]
        assert len(next_events) == 1
        assert next_events[0].occurrence_id != origin.occurrence_id
        assert next_events[0].metadata["care_item_id"] == item["item_id"]


@pytest.mark.parametrize(
    "origin_delivered", [True, False], ids=["receipt-committed", "origin-retired"],
)
async def test_care_renewal_respects_new_silence_and_item_removal(
    tmp_path: Path, origin_delivered: bool,
) -> None:
    async with _local_store(tmp_path) as (runtime, store):
        events = await open_life_event_store(runtime, initialize_schema=True)
        clock = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)
        pool = CarePool(
            store,
            event_store=events,
            now=lambda: clock,
            sample_minutes=lambda low, high: low + 1,
            pick=lambda items: items[0],
        )
        inbound = await events.append(_inbound("first-origin", clock))
        first = await _manage(
            pool, "first", action="add", content="first concern", reason="my note",
        )
        second = await _manage(
            pool, "second", action="add", content="second concern", reason="my note",
        )
        item = first["item"]
        assert await pool.reserve_emergence(inbound) is None
        clock += timedelta(minutes=31)
        origin = await pool.reserve_emergence(inbound)
        assert origin is not None
        with pytest.raises((LookupError, ValueError)):
            await _renew(
                pool, "unpublished-origin", item_id=item["item_id"],
                emergence_id=origin.occurrence_id,
            )
        origin = await events.append(origin)
        assert origin.metadata["care_item_id"] == item["item_id"]
        with pytest.raises((LookupError, ValueError)):
            await _renew(
                pool, "wrong-item", item_id=second["item"]["item_id"],
                emergence_id=origin.occurrence_id,
            )
        await _renew(
            pool, "renew", item_id=item["item_id"], emergence_id=origin.occurrence_id,
        )
        if origin_delivered:
            await _mark_emergence_seen(store, origin)

        # If the old heartbeat never committed, the fresh inbound retires
        # its natural occurrence. The already recorded renewal still waits
        # for the new quiet interval before surfacing.
        clock += timedelta(minutes=20)
        recent = await events.append(_inbound("reset-quiet", clock))
        assert await pool.reserve_emergence(recent) is None
        assert not await pool.current_emergence(origin, recent)
        clock += timedelta(minutes=11)
        assert await pool.due_renewals(recent) == ()
        clock += timedelta(minutes=20)
        await pool.reserve_emergence(recent)
        due = await pool.due_renewals(recent)
        assert len(due) == 1 and due[0].metadata["care_item_id"] == item["item_id"]
        await events.append(due[0])
        await _manage(
            pool, "remove", action="remove", item_id=item["item_id"], expected_version=1,
        )
        assert not await pool.current_emergence(due[0], recent)
        assert await pool.due_renewals(recent) == ()
        assert (await pool.manage(actor="chat_global", action="list"))["items"] == [
            second["item"]
        ]
