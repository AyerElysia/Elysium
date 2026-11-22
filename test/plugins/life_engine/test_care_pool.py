"""Care pool selected authority, prompt view and restart scheduling contracts."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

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
