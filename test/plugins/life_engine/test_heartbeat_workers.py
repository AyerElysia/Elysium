"""The selected ledger owns Worker requests, resume conditions and receipt boundaries."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins.life_engine.dsh_worker_host import client, workspace
from plugins.life_engine.service.heartbeat_workers import (
    HeartbeatWorkers,
    is_worker_result,
)
from plugins.life_engine.service.personal_opportunities import PersonalOpportunities
from plugins.life_engine.service.plan_pool import PlanPool
from plugins.life_engine.storage.event_factory import open_life_event_store
from test.plugins.life_engine.test_plan_pool import _command, _create, _due, _service
from test.plugins.life_engine.test_runtime_state_storage_contract import _local_store


async def _setup(runtime, state, monkeypatch):
    ledger = await open_life_event_store(runtime, initialize_schema=True)
    service = _service(state, ledger)
    original = service._cfg()
    cfg = SimpleNamespace(
        enabled=True,
        max_active=1,
        timeout_seconds=600,
        poll_interval_seconds=0,
        recent_limit=8,
    )
    service._cfg = lambda: SimpleNamespace(opportunity=original.opportunity, worker=cfg)
    pool = service._plan_pool = PlanPool(service)
    manager = service.dsh_workers = HeartbeatWorkers(service)
    personal = object.__new__(PersonalOpportunities)
    personal.workers = manager
    personal.plans = pool
    personal.service = service
    personal.ledger = ledger
    personal.state = state
    personal.mailbox = None
    service._personal_opportunities = personal
    monkeypatch.setattr(
        workspace, "snapshot_inputs", AsyncMock(return_value={"input.md": "v1"})
    )
    monkeypatch.setattr(
        workspace,
        "settings_for_worker",
        AsyncMock(return_value={"api_key": "ephemeral"}),
    )
    monkeypatch.setattr(
        workspace,
        "publish_artifacts",
        AsyncMock(return_value={"report": "immutable/result.md"}),
    )
    return ledger, service, pool, manager, personal


def _args(goal="", key="first"):
    return {
        "operation_id": key,
        "source_occurrence": "heartbeat-tool:" + key,
        "goal_occurrence": goal,
        "prompt": "Read this material",
        "description": "Review",
        "inputs": ["input.md"],
        "name": "Reader",
        "access": "files",
    }


async def test_worker_restart_wait_completion_receipt_and_idempotence(
    tmp_path, monkeypatch
):
    async with _local_store(tmp_path) as (runtime, state):
        ledger, svc, pool, mgr, personal = await _setup(runtime, state, monkeypatch)
        plan = await _create(pool, "work")
        await pool.poll()
        [goal] = await _due(ledger)
        args = _args(goal.occurrence_id)
        one, replay = await asyncio.gather(mgr.start(**args), mgr.start(**args))
        assert one == replay and one["state"] == "queued"
        assert workspace.snapshot_inputs.await_count == 1
        with pytest.raises(ValueError, match="PayloadChanged"):
            await mgr.start(**(args | {"prompt": "different"}))
        wait = {
            "plan_id": plan["plan_id"],
            "expected_version": 2,
            "goal_occurrence_id": goal.occurrence_id,
        }
        with pytest.raises(ValueError, match="PlanMismatch"):
            await _command(
                pool,
                "wait",
                "wrong",
                surface="heartbeat",
                worker_run_id="run_wrong",
                **wait,
            )
        await _command(
            pool,
            "wait",
            "wait",
            surface="heartbeat",
            worker_run_id=one["run_id"],
            **wait,
        )
        old = svc.dsh_workers = personal.workers = HeartbeatWorkers(svc)
        svc._plan_pool = personal.plans = pool = PlanPool(
            svc, now=lambda: datetime.now(UTC) + timedelta(days=2)
        )
        await pool.poll()
        assert len(await _due(ledger)) == 1
        submits = []

        async def host(req):
            if req["op"] == "submit":
                submits.append(req)
                # Ambiguous network return after the external effect. Host dedups the identical ID.
                if len(submits) == 1:
                    raise TimeoutError
                return {"run_id": req["run_id"], "state": "running"}
            assert req["op"] == "status"
            return {
                "run_id": req["run_id"],
                "state": "completed",
                "summary": "done",
                "artifact_dir": "/verified",
            }

        monkeypatch.setattr(client, "request_worker", host)
        # An unrelated heartbeat does not consume, replace, or resubmit the job with a new ID.
        with pytest.raises(TimeoutError):
            await old._advance(one["run_id"])
        await old.poll()
        assert submits[0] == submits[1]
        assert "api_key" not in repr((await old._row(one["run_id"]))[1])
        await old.poll()
        notices = await old.pending()
        assert len(notices) == 1 and is_worker_result(notices[0])
        assert svc._opportunity_wake_event.is_set()
        await pool.poll()
        assert len(await _due(ledger)) == 2
        assert one["run_id"] in (await _due(ledger))[-1].content
        assert (
            await personal.pending_heartbeat_before_cursor(notices[0].sequence)
        ) == (notices[0],)
        # The same write staged alongside the normal heartbeat Session/cursor consumes the notice.
        for write in personal.heartbeat_receipt_writes((notices[0],)):
            await state.put_state(**write)
        await old.poll()
        assert not await old.pending()
        assert not await personal.heartbeat_current(notices[0])
        assert len([e for e in await ledger.read_tail() if is_worker_result(e)]) == 1


async def test_worker_queue_prior_identity_and_timeout_outbox(tmp_path, monkeypatch):
    async with _local_store(tmp_path) as (runtime, state):
        _, svc, _, mgr, _ = await _setup(runtime, state, monkeypatch)
        first = await mgr.start(**_args())
        with pytest.raises(ValueError, match="Capacity"):
            await mgr.start(**_args(key="other"))
        follow = {
            "operation_id": "second",
            "source_occurrence": "turn2",
            "goal_occurrence": "",
            "agent": first["agent"],
            "message": "Compare two notes",
            "inputs": [],
        }
        second = await mgr.followup(**follow)
        assert second["waiting_for"] == first["run_id"]
        assert (await mgr.followup(**follow)) == second
        with pytest.raises(ValueError, match="QueueFull"):
            await mgr.followup(**(follow | {"operation_id": "third"}))
        commands = []

        async def host(req):
            commands.append(req["op"])
            if (
                req["run_id"] not in {first["run_id"], second["run_id"]}
                and req["op"] == "status"
            ):
                return {"run_id": req["run_id"], "state": "missing"}
            return {
                "run_id": req["run_id"],
                "state": "running" if req["op"] == "submit" else "failed",
                "error": "" if req["op"] == "submit" else "provider unavailable",
            }

        monkeypatch.setattr(client, "request_worker", host)
        await mgr.poll()
        await mgr.poll()
        await mgr.poll()
        assert commands == ["submit", "status", "send"]
        assert len(await mgr.pending()) == 2
        recovered = HeartbeatWorkers(svc)
        assert (await recovered.list_agents())["agents"][0]["state"] == "failed"
        timed = await recovered.start(**_args(key="third"))
        rev, row = await recovered._row(timed["run_id"])
        row["deadline"] = 0
        await recovered._commit([(row["run_id"], rev, row)])
        await recovered.poll()
        assert (await recovered._row(row["run_id"]))[1]["state"] == "timed_out"
        assert (await recovered._index())[1]["cancel_outbox"] == [row["run_id"]]
        await recovered.poll()
        assert commands[-1] == "cancel"
        assert not (await recovered._index())[1]["cancel_outbox"]


async def test_terminal_before_wait_and_full_delivery_after_cursor(
    tmp_path, monkeypatch
):
    from plugins.life_engine.service.heartbeat_inbox import HeartbeatInbox

    async with _local_store(tmp_path) as (runtime, state):
        ledger, svc, pool, mgr, personal = await _setup(runtime, state, monkeypatch)
        plan = await _create(pool, "early")
        await pool.poll()
        [goal] = await _due(ledger)
        job = await mgr.start(**_args(goal.occurrence_id))
        run = job["run_id"]
        host = AsyncMock(
            return_value={
                "run_id": run,
                "state": "completed",
                "summary": "result",
                "artifact_dir": "/verified",
            }
        )
        monkeypatch.setattr(client, "request_worker", host)
        await mgr.poll()
        finished = (await mgr.pending())[0]
        # A raw reader that started beyond the terminal event still recovers the exact body.
        inbox = HeartbeatInbox(
            ledger,
            personal_candidate=personal.heartbeat_current,
            pending_internal=personal.pending_heartbeat_before_cursor,
        )
        await ledger.commit_consumer_cursor(
            inbox.consumer_id,
            expected_position=0,
            expected_revision=0,
            through_position=finished.sequence,
            metadata={},
        )
        page = await inbox.prepare()
        assert finished in page.events and finished.content in page.content
        assert finished.occurrence_id not in page.reference_only_ids
        await _command(
            pool,
            "wait",
            "late",
            surface="heartbeat",
            plan_id=plan["plan_id"],
            expected_version=2,
            goal_occurrence_id=goal.occurrence_id,
            worker_run_id=run,
        )
        await PlanPool(svc).poll()
        [_, resumed] = await _due(ledger)
        assert run in resumed.content
        await _command(
            pool,
            "finish",
            "done",
            surface="heartbeat",
            plan_id=plan["plan_id"],
            expected_version=resumed.metadata["plan_version"],
            goal_occurrence_id=resumed.occurrence_id,
            outcome="completed",
            report="Checked the report",
        )
        await pool.poll()
        await PlanPool(svc).poll()
        mails = await svc.session_mailbox.pending("chatter")
        assert len(mails) == 1 and "Checked the report" in mails[0].content


async def test_cancelled_plan_is_never_restarted_and_terminal_output_reconciles(
    tmp_path, monkeypatch
):
    async with _local_store(tmp_path) as (runtime, state):
        ledger, svc, pool, mgr, _ = await _setup(runtime, state, monkeypatch)
        plan = await _create(pool, "cancel")
        await pool.poll()
        [goal] = await _due(ledger)
        job = await mgr.start(**_args(goal.occurrence_id))
        await _command(
            pool, "cancel", "stop", plan_id=plan["plan_id"], expected_version=2
        )
        host = AsyncMock(return_value={"run_id": job["run_id"], "state": "missing"})
        monkeypatch.setattr(client, "request_worker", host)
        await mgr.poll()
        assert (await mgr.owned_state(job["run_id"], plan["plan_id"])) == "cancelled"
        host.assert_not_awaited()
        await mgr.poll()
        assert host.await_args.args[0]["op"] == "cancel"

        job = await mgr.start(**_args(key="reconcile"))
        run = job["run_id"]
        rev, row = await mgr._row(run)
        row["deadline"] = (
            0  # Elysium was offline beyond the deadline; the host had completed in time.
        )
        await mgr._commit([(run, rev, row)])
        host.return_value = {
            "run_id": run,
            "state": "completed",
            "summary": "done",
            "artifact_dir": "/verified",
        }
        monkeypatch.setattr(
            workspace,
            "publish_artifacts",
            AsyncMock(side_effect=ValueError("bad artifact")),
        )
        await mgr.poll()
        result = (await mgr._row(run))[1]
        assert result["state"] == "failed"
        assert result["error"] == "WorkerArtifactPublicationFailed:ValueError"
        assert result["unpublished_result"]["state"] == "completed"
        assert [
            e.metadata["run_id"] for e in await HeartbeatWorkers(svc).pending()
        ].count(run) == 1


@pytest.mark.parametrize("host_owned", [False, True])
async def test_disabling_workers_drains_waiting_goal_without_new_dispatch(
    tmp_path, monkeypatch, host_owned
):
    async with _local_store(tmp_path) as (runtime, state):
        ledger, svc, pool, mgr, personal = await _setup(runtime, state, monkeypatch)
        cfg = svc._cfg().worker
        cfg.enabled = False
        assert await HeartbeatWorkers.restore_disabled(svc) is None
        cfg.enabled = True
        plan = await _create(pool, "work-on-disable")
        await pool.poll()
        [goal] = await _due(ledger)
        job = await mgr.start(**_args(goal.occurrence_id))
        run = job["run_id"]
        await _command(
            pool,
            "wait",
            "before-disable",
            surface="heartbeat",
            plan_id=plan["plan_id"],
            expected_version=2,
            goal_occurrence_id=goal.occurrence_id,
            worker_run_id=run,
        )
        cfg.enabled = False
        restored = await HeartbeatWorkers.restore_disabled(svc)
        assert restored is not None and not restored.drained
        personal.workers = svc.dsh_workers = restored
        with pytest.raises(ValueError, match="DSHWorkerDisabled"):
            await restored.start(**_args(key="no-new-work"))
        if host_owned:
            # Elysium had not committed a submit receipt; its old host did accept.
            host = AsyncMock(
                side_effect=[
                    {"run_id": run, "state": "running"},
                    {"run_id": run, "state": "completed", "summary": "result"},
                ]
            )
        else:
            host = AsyncMock(return_value={"run_id": run, "state": "missing"})
        monkeypatch.setattr(client, "request_worker", host)
        await restored.poll()
        await restored.poll()
        assert all(item.args[0]["op"] == "status" for item in host.await_args_list)
        assert (await restored.owned_state(run, plan["plan_id"])) == (
            "completed" if host_owned else "failed"
        )
        [notice] = await restored.pending()
        if not host_owned:
            assert "WorkerDisabledBeforeDispatch" in notice.content
        for write in personal.heartbeat_receipt_writes((notice,)):
            await state.put_state(**write)
        await restored.poll()
        assert restored.drained and not await restored.pending()
        personal.workers = svc.dsh_workers = await HeartbeatWorkers.restore_disabled(
            svc
        )
        assert svc.dsh_workers.drained
        await PlanPool(svc).poll()
        assert len(await _due(ledger)) == 2
        assert run in (await _due(ledger))[-1].content
