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
from plugins.life_engine.service.opportunity_windows import DailyWindows
from plugins.life_engine.service.personal_opportunities import (
    DELIVERY_NAMESPACE,
    PersonalOpportunities,
)
from plugins.life_engine.storage.event_factory import open_life_event_store
from plugins.life_engine.storage.runtime_contracts import RuntimeStateConflict
from plugins.life_engine.tools import care_pool_tools
from test.plugins.life_engine.test_runtime_state_storage_contract import _local_store


def test_care_pool_exposes_one_retention_action() -> None:
    tool = care_pool_tools.LifeEngineCarePoolTool.to_schema()["function"]
    properties = tool["parameters"]["properties"]
    assert "keep" in properties["action"]["enum"]
    assert "renew" not in properties["action"]["enum"]
    assert "emergence_id" in properties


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


async def test_capacity_review_preserves_items_until_subject_chooses(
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
        originals = [
            await _manage(
                pool,
                f"add-{index}",
                action="add",
                content=f"item {index}",
                reason="my own note",
            )
            for index in range(5)
        ]
        candidate = await _manage(
            pool, "candidate", action="add", content=CARE_POOL_SUFFIX_CLOSE,
            reason="something else matters",
        )
        assert candidate["status"] == "pending_capacity_review"
        assert candidate["evicted_item_ids"] == []
        expected = [receipt["item"] for receipt in originals]
        restarted = CarePool(store, event_store=events)
        shown = _view(await restarted.render_suffix())
        assert shown["items"] == expected
        review = shown["capacity_review"]
        assert review["candidate"] == candidate["item"]
        assert review["pending_count"] == 1
        assert (await restarted.manage(actor="chat_global", action="list"))["capacity_review"] == review
        notice = await restarted.capacity_review()
        assert notice is not None
        assert notice.occurrence_id == review["review_id"]
        assert await pool.current_capacity_review(notice)
        assert await pool.capacity_review() == notice

        # The pending point does not participate in the natural quiet draw.
        clock = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)
        inbound = await events.append(_inbound("capacity-review", clock))
        selecting = CarePool(
            store, event_store=events, now=lambda: clock + timedelta(minutes=60),
            sample_minutes=lambda low, high: low, pick=lambda items: items[-1],
        )
        emergence = await selecting.reserve_emergence(inbound)
        assert emergence is not None
        assert emergence.metadata["care_item_id"] == expected[-1]["item_id"]

        # She may keep all original points and pass on the incoming candidate.
        discarded = await _manage(
            restarted, "choose-candidate", action="remove",
            item_id=candidate["item"]["item_id"], expected_version=1,
            reason="I would rather keep the existing points",
        )
        assert discarded["evicted_item_ids"] == []
        assert _view(await pool.render_suffix())["items"] == expected
        assert not await pool.current_capacity_review(notice)
        assert await pool.capacity_review() is None
        assert "capacity_review" not in _view(await pool.render_suffix())

        # Or choose a particular retained point to make room for another one.
        incoming = await _manage(
            pool, "incoming", action="add", content="new point",
            reason="matters to me",
        )
        removed = expected[2]
        decision = {
            "action": "remove", "item_id": removed["item_id"],
            "expected_version": removed["version"], "reason": "already finished",
        }
        result = await _manage(restarted, "choose-retained", **decision)
        assert result["promoted_item_ids"] == [incoming["item"]["item_id"]]
        after = [item for item in expected if item != removed] + [incoming["item"]]
        assert _view(await pool.render_suffix())["items"] == after
        replayed = await _manage(pool, "choose-retained", **decision)
        assert replayed == {**result, "idempotent_replay": True}
        assert await pool.capacity_review() is None


async def test_capacity_review_keeps_explicit_history_and_survives_config_changes(
    tmp_path: Path,
) -> None:
    async with _local_store(tmp_path) as (runtime, store):
        events = await open_life_event_store(runtime, initialize_schema=True)
        pool = CarePool(store, event_store=events, capacity=2)
        params = {
            "action": "add", "content": "first point", "reason": "I care",
            "source_ref": "life-event-occurrence:1",
        }
        original = await _manage(pool, "first", **params)
        old_id = original["item"]["item_id"]
        other = await _manage(
            pool, "other", action="add", content="second point", reason="also relevant",
        )
        updated = await _manage(
            pool, "update-original", action="update", item_id=old_id,
            expected_version=1, result="I looked into it",
        )

        # Older snapshots have no pending queue, and continue to expose each
        # retained version even if the configured capacity changes.
        saved = await store.get_state("life_engine.care_pool", "chat_global")
        assert saved is not None
        old_snapshot = {k: saved.payload[k] for k in ("items", "quiet", "renewals")}
        await store.put_state(
            namespace="life_engine.care_pool",
            state_key="chat_global",
            expected_revision=saved.revision,
            schema_version=saved.schema_version,
            payload=old_snapshot,
        )
        narrowed = CarePool(store, event_store=events, capacity=1)
        narrowed_view = _view(await narrowed.render_suffix())
        assert narrowed_view["items"] == [updated["item"], other["item"]]
        assert narrowed_view["capacity_review"]["candidate"] is None
        assert await narrowed.capacity_review() is not None
        await _manage(
            narrowed, "chosen", action="remove", item_id=old_id, expected_version=2,
            reason="its follow-up is complete",
        )
        assert await narrowed.capacity_review() is None

        returned = await _manage(
            narrowed, "reintroduce-original", action="reintroduce",
            item_id=old_id, expected_version=3,
        )
        assert returned["status"] == "pending_capacity_review"
        assert returned["item"]["version"] == 4
        expanded = CarePool(store, event_store=events, capacity=2)
        assert await expanded.capacity_review() is None
        assert _view(await expanded.render_suffix())["items"] == [
            other["item"], returned["item"],
        ]

        fact = await events.get_by_occurrence_id(original["mutation_occurrence_id"])
        assert fact is not None and fact.event_type == CARE_POOL_MUTATION_EVENT
        assert fact.causation_id == "source:first"
        assert fact.metadata["before"] is None
        assert fact.metadata["tool_call_id"] == "tool:first"
        assert await _manage(pool, "first", **params) == {
            **original, "idempotent_replay": True,
        }
        with pytest.raises(CarePoolOperationConflict):
            await _manage(pool, "first", **{**params, "content": "other"})


async def test_concurrent_full_pool_additions_wait_for_distinct_choices(tmp_path: Path) -> None:
    async with _local_store(tmp_path) as (runtime, store):
        events = await open_life_event_store(runtime, initialize_schema=True)
        pool = CarePool(store, event_store=events, capacity=2)
        kept = [
            (await _manage(
                pool, f"kept-{index}", action="add", content=f"kept {index}", reason="I care",
            ))["item"]
            for index in range(2)
        ]
        new = await asyncio.gather(*(
            _manage(
                pool, f"queued-{index}", action="add", content=f"queued {index}", reason="also care",
            )
            for index in range(2)
        ))
        assert {entry["status"] for entry in new} == {"pending_capacity_review"}
        restarted = CarePool(store, event_store=events, capacity=2)
        view = _view(await restarted.render_suffix())
        assert view["items"] == kept
        assert view["capacity_review"]["pending_count"] == 2
        with pytest.raises(CarePoolOperationConflict, match="CarePoolCapacityReviewQueueFull"):
            await _manage(
                restarted, "past-queue-limit", action="add", content="wait to submit",
                reason="try again after deciding",
            )
        assert _view(await restarted.render_suffix()) == view
        first = view["capacity_review"]["candidate"]
        first_notice = await restarted.capacity_review()
        assert first_notice is not None
        with pytest.raises(ValueError, match="CarePoolCapacityDecisionRequiresReason"):
            await _manage(
                restarted, "unjustified-choice", action="remove",
                item_id=first["item_id"], expected_version=first["version"],
            )
        await _manage(
            restarted, "choose-first-candidate", action="remove",
            item_id=first["item_id"], expected_version=first["version"],
            reason="I will keep today's other points",
        )
        after = _view(await pool.render_suffix())
        assert after["items"] == kept
        second = after["capacity_review"]["candidate"]
        assert after["capacity_review"]["pending_count"] == 1
        assert {first["item_id"], second["item_id"]} == {entry["item"]["item_id"] for entry in new}
        assert not await pool.current_capacity_review(first_notice)
        second_notice = await pool.capacity_review()
        assert second_notice is not None and second_notice.occurrence_id != first_notice.occurrence_id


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


async def test_kept_care_waits_for_delivery_and_can_be_kept_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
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

        service = SimpleNamespace(_care_pool=restart)
        monkeypatch.setattr(
            care_pool_tools, "_service_actor", lambda tool: (service, "chat_global"),
        )
        tool = care_pool_tools.LifeEngineCarePoolTool(None)
        tool._runtime_task_name = "core"
        tool._bind_runtime_context(stream_id="chat_global", tool_call_id="tool:first-keep")
        kwargs = {"item_id": item["item_id"], "emergence_id": origin.occurrence_id}
        success, scheduled = await tool.execute(
            "keep", **kwargs, reason="I still want to come back to this",
        )
        assert success and scheduled["action"] == "keep"
        assert scheduled["idempotent_replay"] is False
        assert datetime.fromisoformat(scheduled["next_due_at"]) == clock + timedelta(minutes=31)
        success, replayed = await tool.execute(
            "renew", **kwargs, reason="I still want to come back to this",
        )
        assert success and replayed == {**scheduled, "idempotent_replay": True}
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

        legacy_pool = restart()
        commit = legacy_pool._commit_change

        async def commit_legacy(state: Any, event: LifeEvent) -> None:
            receipt = {**event.metadata["receipt"], "action": "renew"}
            await commit(state, replace(event, metadata={**event.metadata, "receipt": receipt}))

        monkeypatch.setattr(legacy_pool, "_commit_change", commit_legacy)
        fields = {"item_id": item["item_id"], "emergence_id": follow_up.occurrence_id}
        second = await _renew(legacy_pool, "second-renew", **fields)
        legacy = await events.get_by_occurrence_id(second["mutation_occurrence_id"])
        assert legacy is not None and legacy.metadata["receipt"]["action"] == "renew"
        replayed = await _renew(restart(), "second-renew", **fields)
        assert replayed == {**second, "action": "keep", "idempotent_replay": True}
        assert (await events.get_by_occurrence_id(legacy.occurrence_id)) == legacy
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



async def test_calendar_resamples_after_inbound_but_preserves_draw_across_restart(
    tmp_path: Path,
) -> None:
    async with _local_store(tmp_path) as (runtime, store):
        events = await open_life_event_store(runtime, initialize_schema=True)
        start = datetime(2026, 11, 23, 12, tzinfo=UTC)
        clock = start
        windows = DailyWindows("UTC", ["12:00-12:08", "12:10-12:18"])
        samples = []

        def sample(low: int, high: int) -> int:
            samples.append((low, high))
            return 60 if len(samples) == 1 else 120

        def restart() -> CarePool:
            return CarePool(
                store, event_store=events, schedule=windows, window_idle_minutes=2,
                now=lambda: clock, sample_window_offset=sample,
            )

        pool = restart()
        await _manage(pool, "calendar-item", action="add", content="note", reason="my note")
        first = await events.append(_inbound("calendar-first", start - timedelta(minutes=10)))
        assert await pool.reserve_window_emergence(first) is None
        assert samples == [(0, 479)]
        clock += timedelta(seconds=30)
        assert await restart().reserve_window_emergence(first) is None
        assert samples == [(0, 479)]

        second = await events.append(_inbound("calendar-second", clock))
        assert await restart().reserve_window_emergence(second) is None
        assert len(samples) == 2
        clock = start + timedelta(minutes=2, seconds=30)
        assert await restart().reserve_window_emergence(second) is None
        clock = start + timedelta(minutes=4, seconds=30)
        selected = await restart().reserve_window_emergence(second)
        assert selected is not None and selected.causation_id == second.occurrence_id
        assert datetime.fromisoformat(selected.timestamp) == clock
        assert await restart().reserve_window_emergence(second) == selected
        assert len(samples) == 2
        assert await restart().current_emergence(selected, second, first_delivery=True)
        selected = await events.append(selected)
        await _mark_emergence_seen(store, selected)
        for claim in pool.delivery_receipt_writes(selected, target="heartbeat"):
            await store.put_state(**claim)
        assert await restart().reserve_window_emergence(second) is None

        clock = start + timedelta(minutes=10)
        assert await restart().reserve_window_emergence(second) is None
        clock += timedelta(minutes=2)
        next_slot = await restart().reserve_window_emergence(second)
        assert next_slot is not None and next_slot.occurrence_id != selected.occurrence_id
        assert next_slot.causation_id == second.occurrence_id
        assert len(samples) == 3
        assert not await restart().current_emergence(selected, second, first_delivery=True)
        assert await restart().current_emergence(selected, second)
        assert not await restart().current_emergence(replace(selected, content="changed"), second)


async def test_calendar_renewal_survives_missed_slot_and_new_inbound(tmp_path: Path) -> None:
    async with _local_store(tmp_path) as (runtime, store):
        events = await open_life_event_store(runtime, initialize_schema=True)
        start = datetime(2026, 11, 23, 12, tzinfo=UTC)
        clock = start
        windows = DailyWindows("UTC", [
            "12:00-12:08", "12:10-12:18", "12:20-12:28", "12:30-12:38",
        ])

        def restart() -> CarePool:
            return CarePool(
                store, event_store=events, schedule=windows, window_idle_minutes=2,
                now=lambda: clock, sample_window_offset=lambda low, high: low,
                pick=lambda items: items[0],
            )

        async def delivered(event: LifeEvent) -> None:
            await _mark_emergence_seen(store, event)
            for claim in restart().delivery_receipt_writes(event, target="heartbeat"):
                await store.put_state(**claim)

        pool = restart()
        kept = await _manage(pool, "kept-calendar", action="add", content="kept", reason="my note")
        await _manage(pool, "second-calendar", action="add", content="other", reason="my note")
        first = await events.append(_inbound("keep-calendar-first", start - timedelta(minutes=10)))
        origin = await pool.reserve_window_emergence(first)
        assert origin is not None
        origin = await events.append(origin)
        item_id = kept["item"]["item_id"]
        receipt = await _renew(pool, "calendar-keep", item_id=item_id, emergence_id=origin.occurrence_id)
        assert receipt["status"] == "pending_appearance_window"
        reserved = await restart().reserve_window_emergence(first)
        assert reserved is not None and reserved.occurrence_id == origin.occurrence_id
        await delivered(origin)

        clock = start + timedelta(minutes=10)
        missed = await restart().reserve_window_emergence(first)
        assert missed is not None and missed.metadata["care_item_id"] == item_id
        missed = await events.append(missed)
        clock = start + timedelta(minutes=18)
        second = await events.append(_inbound("keep-calendar-second", clock))
        assert await restart().reserve_window_emergence(second) is None
        assert not await restart().current_emergence(missed, second, first_delivery=True)

        clock = start + timedelta(minutes=20)
        retry = await restart().reserve_window_emergence(second)
        assert retry is not None and retry.occurrence_id != missed.occurrence_id
        assert retry.metadata["care_renewal_id"] == missed.metadata["care_renewal_id"]
        assert retry.causation_id == origin.occurrence_id
        retry = await events.append(retry)
        await delivered(retry)

        clock = start + timedelta(minutes=30)
        natural = await restart().reserve_window_emergence(second)
        assert natural is not None and "care_renewal_id" not in natural.metadata
