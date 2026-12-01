"""Durable heartbeat-owned DSH delegations and bounded completion notices."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

from src.kernel.logger import get_logger

from ..storage.event_contracts import LifeEventOccurrenceConflict
from ..storage.runtime_contracts import RuntimeStateConflict
from .event_bus import LifeEvent
from .plan_pool import is_plan_event

_NAMESPACE = "life_engine.dsh_worker"
_INDEX = "index"
_SOURCE = "infrastructure:dsh-worker"
_TERMINAL = frozenset({"completed", "failed", "cancelled", "interrupted", "timed_out"})
_TERMINAL_EVENT = "worker.run.finished"
_logger = get_logger("life_engine")


def _hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


def is_worker_result(event: LifeEvent) -> bool:
    """Accept only a terminal notice emitted by this infrastructure producer."""
    return (
        event.event_type == _TERMINAL_EVENT
        and event.channel == "agent"
        and event.source == _SOURCE
        and event.source_instance_id == _SOURCE
        and event.metadata.get("target") == "heartbeat"
        and event.occurrence_id
        == "worker:finished:" + str(event.metadata.get("run_id", ""))
    )


class HeartbeatWorkers:
    """Persist submission before dispatch; replay exact IDs across owner restarts."""

    def __init__(self, service: Any) -> None:
        self.service = service
        self.state = service.runtime_state_store()
        self.ledger = service._get_life_event_store()
        self.cfg = service._cfg().worker
        self._lock = asyncio.Lock()
        self._next_poll = 0.0
        self._wake_due = 0.0
        self.drained = False
        self._backoff: dict[str, tuple[int, float]] = {}

    @classmethod
    async def restore_disabled(cls, service: Any) -> HeartbeatWorkers | None:
        """Recover old deliveries on disable; never start or resubmit work."""
        manager = cls(service)
        revision, index = await manager._index()
        if not revision:
            return None
        manager.drained = not any(
            index[k] for k in ("active", "notices", "cancel_outbox")
        )
        return manager

    async def _row(self, key: str) -> tuple[int, dict]:
        row = await self.state.get_state(_NAMESPACE, key)
        if row is None:
            return 0, {}
        if row.schema_version != 1:
            raise RuntimeError("DSHWorkerSchemaUnsupported")
        return row.revision, deepcopy(row.payload)

    async def _index(self) -> tuple[int, dict]:
        rev, index = await self._row(_INDEX)
        return rev, index or {
            "active": [],
            "recent": [],
            "notices": [],
            "cancel_outbox": [],
        }

    async def _commit(
        self, rows: list[tuple[str, int, dict]], event: LifeEvent | None = None
    ) -> None:
        async def write(session: Any) -> None:
            for key, rev, payload in rows:
                await self.state._state_write(
                    namespace=_NAMESPACE,
                    state_key=key,
                    schema_version=1,
                    expected_revision=rev,
                    payload=payload,
                )(session)
            if event:
                await self.ledger._append_one(
                    session,
                    event,
                    database_now=await self.ledger._database_now(session),
                )

        await self.ledger._write(write)

    @staticmethod
    def _view(row: dict) -> dict:
        fields = (
            "agent",
            "run_id",
            "state",
            "waiting_for",
            "name",
            "description",
            "plan_id",
            "summary",
            "artifacts",
            "error",
        )
        return {k: row[k] for k in fields if k in row}

    async def list_agents(self) -> dict:
        """List active and recently updated child conversations."""
        _, index = await self._index()
        latest = {}
        for key in (*reversed(index["active"]), *index["recent"]):
            row = (await self._row(key))[1]
            if row and row["agent"] not in latest:
                latest[row["agent"]] = self._view(row)
        return {"agents": list(latest.values())}

    async def start(
        self,
        *,
        description: str,
        prompt: str,
        name: str | None = None,
        access: str,
        **kwargs: Any,
    ) -> dict:
        """Durably accept one new isolated child activation."""
        return await self._enqueue(
            prompt=prompt,
            description=description,
            name=name or "",
            access=access,
            agent="",
            **kwargs,
        )

    async def followup(self, *, agent: str, message: str, **kwargs: Any) -> dict:
        """Run another turn of exactly one existing child conversation."""
        if not agent:
            raise ValueError("DSHWorkerAgentRequired")
        return await self._enqueue(
            prompt=message, description="", name="", access="", agent=agent, **kwargs
        )

    async def _enqueue(
        self,
        *,
        operation_id: str,
        source_occurrence: str,
        goal_occurrence: str,
        prompt: str,
        description: str,
        name: str,
        inputs: list | None,
        access: str,
        agent: str,
    ) -> dict:
        from ..dsh_worker_host.workspace import snapshot_inputs

        if not operation_id or not source_occurrence or not prompt.strip():
            raise ValueError("DSHWorkerDispatchIdentityRequired")
        run = "run_" + _hash(operation_id)
        fingerprint = _hash(
            [
                source_occurrence,
                goal_occurrence,
                prompt,
                description,
                name,
                inputs,
                access,
                agent,
            ]
        )
        async with self._lock:
            old = (await self._row(run))[1]
            if old:
                if old["fingerprint"] != fingerprint:
                    raise ValueError("DSHWorkerOperationPayloadChanged")
                return self._view(old)
            if not self.cfg.enabled:
                raise ValueError("DSHWorkerDisabled")
            plan_id = ""
            if goal_occurrence:
                goal = await self.ledger.get_by_occurrence_id(goal_occurrence)
                if goal is None or not is_plan_event(goal):
                    raise ValueError("DSHWorkerGoalInvalid")
                plan_id = goal.metadata["plan_id"]
                current = await self.service._plan_pool.get(plan_id)
                if (
                    current.get("goal_occurrence_id") != goal_occurrence
                    or current["status"] != "active"
                ):
                    raise ValueError("DSHWorkerGoalChanged")
            index_rev, index = await self._index()
            parent_run = ""
            handle = "worker_" + _hash(operation_id)
            handle_rev = 0
            waiting_for = ""
            if agent:
                if agent.startswith("run_"):
                    specified = (await self._row(agent))[1]
                    if not specified:
                        raise ValueError("DSHWorkerUnknownAgent")
                    agent = specified["agent"]
                if not agent.startswith("worker_"):
                    raise ValueError("DSHWorkerUnknownAgent")
                handle_rev, head = await self._row(agent)
                if not head:
                    raise ValueError("DSHWorkerUnknownAgent")
                handle, parent_run = agent, head["run_id"]
                previous = (await self._row(parent_run))[1]
                if previous.get("waiting_for"):
                    raise ValueError("DSHWorkerFollowupQueueFull")
                if previous["state"] not in _TERMINAL:
                    waiting_for = parent_run
                name, description, access = (
                    previous[k] for k in ("name", "description", "access")
                )
            active_agents = {
                (await self._row(key))[1]["agent"] for key in index["active"]
            }
            if (
                handle not in active_agents
                and len(active_agents) >= self.cfg.max_active
            ):
                raise ValueError("DSHWorkerCapacityReached")
            now = datetime.now(UTC)
            frozen = await snapshot_inputs(self.service, inputs or [])
            row = {
                "run_id": run,
                "agent": handle,
                "parent_run": parent_run,
                "source": source_occurrence,
                "goal_occurrence": goal_occurrence,
                "plan_id": plan_id,
                "fingerprint": fingerprint,
                "name": name,
                "description": description,
                "access": access,
                "created_at": now.isoformat(),
                "deadline": now.timestamp() + self.cfg.timeout_seconds,
                "state": "queued",
                "accepted": False,
                "waiting_for": waiting_for,
            }
            index["active"].append(run)
            index["recent"] = [run, *index["recent"]][: self.cfg.recent_limit]
            event = self._event(
                row,
                "submitted",
                json.dumps(
                    {
                        "agent": handle,
                        "run_id": run,
                        "inputs": inputs or [],
                        "description": description,
                        "prompt": prompt,
                        "access": access,
                    },
                    ensure_ascii=False,
                ),
            )
            try:
                await self._commit(
                    [
                        (_INDEX, index_rev, index),
                        (run, 0, row),
                        (handle, handle_rev, {"run_id": run}),
                        ("input:" + run, 0, {"inputs": frozen, "prompt": prompt}),
                    ],
                    event,
                )
            except (RuntimeStateConflict, LifeEventOccurrenceConflict):
                current = (await self._row(run))[1]
                if not current or current["fingerprint"] != fingerprint:
                    raise
                return self._view(current)
            self._next_poll = 0
            return self._view(row)

    @staticmethod
    def _event(row: dict, phase: str, body: str) -> LifeEvent:
        run = row["run_id"]
        occurrence = f"worker:{phase}:{run}"
        return LifeEvent(
            event_id=occurrence,
            occurrence_id=occurrence,
            sequence=0,
            timestamp=datetime.now(UTC).isoformat(),
            source=_SOURCE,
            source_instance_id=_SOURCE,
            channel="agent",
            event_type=f"worker.run.{phase}",
            content=body,
            causation_id=row["source"]
            if phase == "submitted"
            else f"worker:submitted:{run}",
            correlation_id=row["plan_id"] or run,
            metadata={
                "target": "heartbeat",
                "agent": row["agent"],
                "run_id": run,
                "plan_id": row["plan_id"],
            },
        )

    async def owned_state(self, run: str, plan_id: str) -> str:
        if not isinstance(run, str) or not run.startswith("run_"):
            raise ValueError("DSHWorkerRunRequired")
        row = (await self._row(run))[1]
        if not row or row.get("plan_id") != plan_id:
            raise ValueError("DSHWorkerPlanMismatch")
        return row["state"]

    async def terminal(self, run: str, plan_id: str) -> bool:
        return (await self.owned_state(run, plan_id)) in _TERMINAL

    async def pending(self) -> list[LifeEvent]:
        """Recover notices even when the raw reader began after their sequence."""
        if self.drained:
            return []
        _, index = await self._index()
        pending = []
        for run in index["notices"]:
            event = await self.ledger.get_by_occurrence_id("worker:finished:" + run)
            if event is None:
                raise RuntimeError("DSHWorkerCompletionEventMissing")
            pending.append(event)
        return pending

    async def poll(self) -> None:
        """Reconcile durable work before the scheduler selects a due Goal."""
        now = time.monotonic()
        if self.drained or now < self._next_poll:
            return
        self._next_poll = now + self.cfg.poll_interval_seconds
        async with self._lock:
            _, index = await self._index()
            failures = []
            for run in index["active"]:
                if self._backoff.get(run, (0, 0))[1] > now:
                    continue
                try:
                    await self._advance(run)
                    self._backoff.pop(run, None)
                except (OSError, TimeoutError, RuntimeError, ValueError) as exc:
                    failures.append(type(exc).__name__)
                    self._defer(run, now)
            await self._prune_notices()
            for run in index["cancel_outbox"]:
                if self._backoff.get(run, (0, 0))[1] > now:
                    continue
                try:
                    await self._retry_cancel(run)
                    self._backoff.pop(run, None)
                except (OSError, TimeoutError, RuntimeError, ValueError) as exc:
                    failures.append(type(exc).__name__)
                    self._defer(run, now)
            if not self.cfg.enabled and not failures:
                _, latest = await self._index()
                self.drained = not any(
                    latest[k] for k in ("active", "notices", "cancel_outbox")
                )
            if failures:
                _logger.warning(
                    f"DSH Worker reconciliation deferred: count={len(failures)} first={failures[0]}"
                )

    def _defer(self, run: str, now: float) -> None:
        attempt = min(self._backoff.get(run, (0, 0))[0] + 1, 6)
        delay = min(300, max(1, self.cfg.poll_interval_seconds) * 2**attempt)
        self._backoff[run] = attempt, now + delay

    async def _prune_notices(self) -> None:
        rev, index = await self._index()
        personal = self.service._personal_opportunities
        live = [e for e in await self.pending() if not await personal._has_seen(e)]
        keys = [e.metadata["run_id"] for e in live]
        if keys != index["notices"]:
            index["notices"] = keys
            await self._commit([(_INDEX, rev, index)])
        now = time.monotonic()
        if keys and now >= self._wake_due:
            self.service._opportunity_wake_event.set()
            self._wake_due = now + 120

    async def _advance(self, run: str) -> None:
        from ..dsh_worker_host.client import request_worker
        from ..dsh_worker_host.workspace import settings_for_worker

        rev, row = await self._row(run)
        if row["state"] in _TERMINAL:
            return
        if row.get("host_result"):
            await self._publish_result(rev, row)
            return
        reason = ""
        if row["plan_id"]:
            plan = await self.service._plan_pool.get(row["plan_id"])
            if plan["status"] in {"cancelled", "completed", "failed"}:
                reason = "cancelled"
        if not self.cfg.enabled and row.get("waiting_for"):
            await self._finish(
                rev, row, "failed", {"error": "WorkerDisabledBeforeDispatch"}
            )
            return
        if not reason and row.get("waiting_for"):
            prior = (await self._row(row["waiting_for"]))[1]
            if not prior:
                raise RuntimeError("DSHWorkerParentMissing")
            if prior["state"] not in _TERMINAL:
                return
            row.update(
                waiting_for="",
                deadline=datetime.now(UTC).timestamp() + self.cfg.timeout_seconds,
            )
            await self._commit([(run, rev, row)])
            return
        if reason:
            await self._finish(
                rev, row, reason, {}, request_cancel=not row.get("waiting_for")
            )
            return
        expired = datetime.now(UTC).timestamp() >= row["deadline"]
        if expired:
            # A completed host can outlive the Elysium process. Always reconcile its
            # last receipt before deciding the elapsed time implies cancellation.
            try:
                response = await request_worker({"op": "status", "run_id": run})
                if response.get("run_id") != run:
                    raise RuntimeError("DSHWorkerResponseIDMismatch")
            except (OSError, RuntimeError, ValueError):
                response = {"state": "missing"}
            if response.get("state") not in _TERMINAL:
                await self._finish(rev, row, "timed_out", {}, request_cancel=True)
                return
        elif row["accepted"] or not self.cfg.enabled:
            response = await request_worker({"op": "status", "run_id": run})
        else:
            body = (await self._row("input:" + run))[1]
            payload = {
                **body,
                "op": "send" if row["parent_run"] else "submit",
                "run_id": run,
                "settings": await settings_for_worker(
                    self.service,
                    **{key: row[key] for key in ("name", "description", "access")},
                ),
            }
            if row["parent_run"]:
                payload["parent_run_id"] = row["parent_run"]
            response = await request_worker(payload)
        if response.get("run_id") != run:
            raise RuntimeError("DSHWorkerResponseIDMismatch")
        state = response["state"]
        if state in {"queued", "running"}:
            if row["state"] != state or not row["accepted"]:
                row.update(state=state, accepted=True)
                await self._commit([(run, rev, row)])
        elif state in _TERMINAL or state == "missing":
            if state == "missing":
                if not row["accepted"] and not self.cfg.enabled:
                    await self._finish(
                        rev, row, "failed", {"error": "WorkerDisabledBeforeDispatch"}
                    )
                    return
                if not row["accepted"]:
                    raise RuntimeError("DSHWorkerSubmitUnconfirmed")
                state = "interrupted"
            row["host_result"] = {
                key: response.get(key, "")
                for key in ("artifact_dir", "summary", "error")
            }
            row["host_result"]["state"] = state
            await self._commit([(run, rev, row)])
            # The observed terminal state survives import failures and restarts.
            await self._publish_result(rev + 1, row)
        else:
            raise RuntimeError("DSHWorkerStateUnknown")

    async def _publish_result(self, rev: int, row: dict) -> None:
        from ..dsh_worker_host.workspace import publish_artifacts

        result = row["host_result"]
        artifacts = {}
        if result.get("artifact_dir"):
            try:
                artifacts = await publish_artifacts(
                    self.service, row["run_id"], result["artifact_dir"]
                )
            except (OSError, RuntimeError, ValueError) as error:
                if datetime.now(UTC).timestamp() < row["deadline"]:
                    raise
                # Preserve the exact host outcome separately from this delivery failure.
                # The material remains in the host directory for recovery.
                row["unpublished_result"] = result
                await self._finish(
                    rev,
                    row,
                    "failed",
                    {
                        "summary": result["summary"],
                        "error": f"WorkerArtifactPublicationFailed:{type(error).__name__}",
                    },
                )
                return
        await self._finish(rev, row, result["state"], result, artifacts=artifacts)

    async def _finish(
        self,
        revision: int,
        row: dict,
        state: str,
        result: dict,
        *,
        artifacts: dict | None = None,
        request_cancel: bool = False,
    ) -> None:
        rev, index = await self._index()
        run = row["run_id"]
        row.pop("host_result", None)
        row["waiting_for"] = ""
        row.update(
            state=state,
            summary=result.get("summary", ""),
            artifacts=artifacts or {},
            error=result.get("error", ""),
        )
        index["active"].remove(run)
        index["notices"].append(run)
        if request_cancel:
            index["cancel_outbox"].append(run)
        body = json.dumps(self._view(row), ensure_ascii=False, separators=(",", ":"))
        # Full results stay in the run record and the unabridged artifacts, even when
        # the heartbeat needs a reference-only envelope.
        if len(body.encode()) > 8000:
            body = json.dumps(
                {
                    "run_id": run,
                    "agent": row["agent"],
                    "state": state,
                    "plan_id": row["plan_id"],
                    "result_ref": "worker:finished:" + run,
                    "artifact_manifest": row["artifacts"].get("manifest", ""),
                }
            )
        event = self._event(row, "finished", body)
        event.metadata["result"] = self._view(row)
        await self._commit([(_INDEX, rev, index), (run, revision, row)], event)
        self.service._opportunity_wake_event.set()

    async def _retry_cancel(self, run: str) -> None:
        from ..dsh_worker_host.client import request_worker

        reply = await request_worker({"op": "cancel", "run_id": run})
        if reply.get("run_id") != run or reply.get("state") not in _TERMINAL | {
            "missing"
        }:
            return
        rev, index = await self._index()
        index["cancel_outbox"].remove(run)
        await self._commit([(_INDEX, rev, index)])
