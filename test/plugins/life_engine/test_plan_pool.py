"""An explicit Plan persists, advances at most one Goal and reports internally."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins.life_engine.service.plan_pool import PlanPool, PlanRejected, is_plan_event
from plugins.life_engine.service.session_mailbox import SessionMailbox
from plugins.life_engine.storage.event_factory import open_life_event_store
from plugins.life_engine.tools import plan_pool_tools
from test.plugins.life_engine.test_runtime_state_storage_contract import _local_store


def _service(state, ledger, *, blocked=()):
    config = SimpleNamespace(
        plan_pool_capacity=2,
        plan_resume_seconds=30,
        plan_blocked_windows=blocked,
        schedule_timezone="Asia/Shanghai",
        appointment_timezone="Asia/Shanghai",
    )
    return SimpleNamespace(
        runtime_state_store=lambda: state,
        _get_life_event_store=lambda: ledger,
        _cfg=lambda: SimpleNamespace(opportunity=config),
        _opportunity_wake_event=asyncio.Event(),
        session_mailbox=SessionMailbox(ledger, state),
    )


async def _command(pool, action, operation, *, surface="chatter", **data):
    return await pool.command(
        action=action,
        actor="chat_global",
        source_occurrence_id=f"fixture-source:{operation}",
        source_instance_id="chat_global" if surface == "chatter" else "life_engine_subconscious",
        surface=surface,
        operation_id=operation,
        reason=data.pop("reason", "explicit fixture decision"),
        **data,
    )


async def _create(pool, operation, **fields):
    return await _command(
        pool, "create", operation,
        title="Fixture plan",
        content="Exact source scope",
        next_action="Read the file",
        done_when="Record the verified details",
        **fields,
    )


async def _due(ledger):
    return [event for event in await ledger.read_tail() if is_plan_event(event)]


async def test_plan_idempotence_wait_yields_and_resume_preserves_checkpoint(tmp_path):
    async with _local_store(tmp_path) as (runtime, state):
        ledger = await open_life_event_store(runtime, initialize_schema=True)
        service = _service(state, ledger)
        now = datetime.now(UTC)
        pool = PlanPool(service, now=lambda: now)

        one, replay = await asyncio.gather(_create(pool, "create-one"), _create(pool, "create-one"))
        assert one == replay
        with pytest.raises(PlanRejected, match="PlanOperationPayloadChanged"):
            await _create(pool, "create-one", reason="changed input")
        two = await _create(pool, "create-two", not_before=(now + timedelta(seconds=1)).isoformat())
        with pytest.raises(PlanRejected, match="PlanPoolFull"):
            await _create(pool, "create-three")

        await asyncio.gather(pool.poll(), PlanPool(service, now=lambda: now).poll())
        [first] = await _due(ledger)
        assert await pool.current(first)
        assert first.metadata["plan_id"] == one["plan_id"]
        assert first.metadata["plan_version"] == 2
        assert json.loads(await pool.render_goal(first))["open_plan_count"] == 2
        with pytest.raises(PermissionError):
            await _command(
                pool, "checkpoint", "from-chatter", plan_id=one["plan_id"],
                expected_version=2, goal_occurrence_id=first.occurrence_id,
                checkpoint="not allowed",
            )
        saved = await _command(
            pool, "checkpoint", "saved", surface="heartbeat", plan_id=one["plan_id"],
            expected_version=2, goal_occurrence_id=first.occurrence_id,
            checkpoint="Read chapter one", next_action="Read chapter two",
        )
        assert saved["version"] == 3
        waited = await _command(
            pool, "wait", "paused", surface="heartbeat", plan_id=one["plan_id"],
            expected_version=3, goal_occurrence_id=first.occurrence_id,
        )
        assert waited["status"] == "waiting"
        assert not await pool.current(first)

        now += timedelta(seconds=1)
        restored = PlanPool(service, now=lambda: now)
        await restored.poll()
        first_again, second = await _due(ledger)
        assert first_again == first
        assert second.metadata["plan_id"] == two["plan_id"]
        await _command(
            restored, "cancel", "cancel-two", plan_id=two["plan_id"],
            expected_version=second.metadata["plan_version"],
        )
        assert (await restored.get(two["plan_id"]))["status"] == "cancelled"
        now += timedelta(seconds=29)
        await restored.poll()
        third = (await _due(ledger))[-1]
        assert third.metadata["plan_id"] == one["plan_id"]
        assert third.occurrence_id != first.occurrence_id
        resumed = json.loads(third.content)
        assert resumed["checkpoint"] == "Read chapter one"
        assert resumed["next_action"] == "Read chapter two"
        assert resumed["done_when"] == "Record the verified details"
        assert await restored.current(third)
        assert (await restored.list())["active_id"] == one["plan_id"]


async def test_unseen_wake_retains_identity_then_resumes_after_exact_receipt(tmp_path):
    async with _local_store(tmp_path) as (runtime, state):
        ledger = await open_life_event_store(runtime, initialize_schema=True)
        service = _service(state, ledger)
        now = datetime.now(UTC)
        plan = PlanPool(service, now=lambda: now)
        await _create(plan, "create")
        await plan.poll()
        [first] = await _due(ledger)

        now += timedelta(hours=1)
        restarted = PlanPool(service, now=lambda: now)
        await restarted.poll()
        assert await _due(ledger) == [first]
        receipt = await state.put_state(**restarted.receipt_write(first))
        assert not await restarted.current(first)

        now = datetime.fromisoformat(receipt.updated_at) + timedelta(seconds=29)
        await restarted.poll()
        assert await _due(ledger) == [first]
        now += timedelta(seconds=1)
        await restarted.poll()
        _, second = await _due(ledger)
        assert second.metadata["goal_sequence"] == 2
        assert second.metadata["plan_version"] == first.metadata["plan_version"]
        assert await restarted.current(second)


async def test_terminal_report_replays_after_failed_publish_without_external_send(tmp_path):
    async with _local_store(tmp_path) as (runtime, state):
        ledger = await open_life_event_store(runtime, initialize_schema=True)
        service = _service(state, ledger)
        now = datetime(2026, 11, 25, 15, 59, 59, tzinfo=UTC)
        pool = PlanPool(service, now=lambda: now)
        created = await _create(pool, "create-report")
        await pool.poll()
        [event] = await _due(ledger)
        answer = '\"' * 1500
        terminal = await _command(
            pool, "finish", "finish-report", surface="heartbeat", plan_id=created["plan_id"],
            expected_version=event.metadata["plan_version"],
            goal_occurrence_id=event.occurrence_id, outcome="completed", report=answer,
        )
        assert terminal["status"] == "completed"
        assert not await pool.current(event)
        assert (await pool.get(created["plan_id"]))["report"] == answer

        real_mailbox = service.session_mailbox

        async def uncertain_ack(**kwargs):
            await real_mailbox.send(**kwargs)
            raise OSError("fixture lost exact publication acknowledgement")

        service.session_mailbox = SimpleNamespace(send=AsyncMock(side_effect=uncertain_ack))
        await pool.poll()
        service.session_mailbox.send.assert_awaited_once()
        assert len(await real_mailbox.pending("chatter")) == 1

        # Even in a configured blocked work window a terminal report can publish.
        service.session_mailbox = real_mailbox
        service._cfg().opportunity.plan_blocked_windows = ("00:00-08:00",)
        now += timedelta(seconds=31)
        restarted = PlanPool(service, now=lambda: now)
        await restarted.poll()
        await restarted.poll()
        [message] = await real_mailbox.pending("chatter")
        assert message.correlation_id == created["plan_id"]
        assert message.content.endswith(answer)
        assert message.causation_id.startswith("plan:change:")
        assert not await real_mailbox.pending("heartbeat")
        assert len(await _due(ledger)) == 1


async def test_goal_tool_uses_only_runtime_bound_active_heartbeat_identity(monkeypatch):
    command = AsyncMock(return_value={"status": "active"})
    service = SimpleNamespace(_plan_pool=SimpleNamespace(command=command))
    monkeypatch.setattr(plan_pool_tools, "_service_actor", lambda tool: (service, "chat_global"))
    monkeypatch.setattr(plan_pool_tools, "_decision_occurrence", lambda tool: "fixture-decision")
    monkeypatch.setattr(plan_pool_tools, "_source_occurrence", lambda tool: "fixture-source")
    monkeypatch.setattr(
        plan_pool_tools, "_source_instance", lambda tool, actor: "life_engine_subconscious",
    )
    tool = plan_pool_tools.LifeGoalTool(None)
    # A name supplied by the model cannot select another active Goal.
    tool._runtime_task_name = "core"
    tool._context_runtime_key = "life_chatter"
    tool._life_plan_goal_occurrence_id = "trusted"
    assert not (await tool.execute("checkpoint", "plan_fixt", 1, "why", "progress"))[0]
    tool._context_runtime_key = "life_heartbeat"
    tool.stream_id = "chat_global"
    tool._life_plan_goal_occurrence_id = ""
    assert not (await tool.execute("checkpoint", "plan_fixt", 1, "why", "progress"))[0]
    command.assert_not_called()
    tool._life_plan_goal_occurrence_id = "trusted"
    assert (await tool.execute("checkpoint", "plan_fixt", 1, "why", "progress"))[0]
    assert command.await_args.kwargs["goal_occurrence_id"] == "trusted"
