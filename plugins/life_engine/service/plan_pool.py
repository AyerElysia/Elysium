"""One durable pool of explicitly authored plans and a single heartbeat Goal."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any

from src.kernel.logger import get_logger

from ..storage.event_contracts import LifeEventOccurrenceConflict
from ..storage.runtime_contracts import RuntimeStateConflict, RuntimeStateRecord
from .event_bus import LifeEvent, LifeEventChannel
from .opportunity_windows import DailyWindows

PLAN_DUE_EVENT = "plan.goal.due"
PLAN_DUE_SOURCE = "infrastructure:heartbeat-plan-pool"
PLAN_MUTATION_EVENT = "plan.changed"
PLAN_DELIVERY_NAMESPACE = "life_engine.plan_pool.delivery"
_NAMESPACE = "life_engine.plan_pool"
_INDEX_KEY = "index"
_OWNER = "chat_global"
_SCHEMA_VERSION = 1
_RETRIES = 6
_PAGE_SIZE = 10
MAX_TITLE_BYTES = 256
MAX_TEXT_BYTES = 1536
MAX_NOTE_BYTES = 768
MAX_REPORT_BYTES = 3000
_MAX_DUE_BODY_BYTES = 20_000
_OPEN = frozenset({"pending", "active", "waiting"})
_DECISIONS = frozenset({"create", "update", "cancel", "checkpoint", "wait", "finish"})
_GOAL_ACTIONS = frozenset({"checkpoint", "wait", "finish"})

logger = get_logger("life_engine")


class PlanRejected(ValueError):
    """The supplied plan decision does not match the current durable state."""


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _hash(value: object) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _prompt_json(value: object) -> str:
    return _json(value).replace("<", r"\u003c").replace(">", r"\u003e")


def _bounded(value: str, limit: int, *, required: bool = False) -> str:
    if not isinstance(value, str) or len(value.encode()) > limit:
        raise PlanRejected("PlanTextOutsideBudget")
    if required and not value.strip():
        raise PlanRejected("PlanTextRequired")
    return value


def _utc(text: str) -> datetime:
    try:
        value = datetime.fromisoformat(text)
    except ValueError as exc:
        raise PlanRejected("PlanTimeRequiresISO8601") from exc
    if value.tzinfo is None:
        raise PlanRejected("PlanTimeRequiresTimezone")
    return value.astimezone(UTC)


def is_plan_event(event: LifeEvent) -> bool:
    """Recognize authoritative plan work, never a user-crafted lookalike."""
    return (
        event.event_type == PLAN_DUE_EVENT
        and event.channel == LifeEventChannel.PROACTIVE.value
        and event.source == PLAN_DUE_SOURCE
        and event.source_instance_id == PLAN_DUE_SOURCE
        and event.metadata.get("target") == "heartbeat"
        and event.occurrence_id.startswith("plan:due:")
    )


class PlanPool:
    """Persist goals and the report publication backlog in selected storage."""

    def __init__(
        self, service: Any, *, now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._service = service
        self._state = service.runtime_state_store()
        self._ledger = service._get_life_event_store()
        if (
            self._state is None
            or not callable(getattr(self._state, "_state_write", None))
            or self._state.runtime is not self._ledger.runtime
        ):
            raise RuntimeError("PlanSelectedStorageRequired")
        config = service._cfg().opportunity
        self._capacity = int(config.plan_pool_capacity)
        self._retry = timedelta(seconds=int(config.plan_resume_seconds))
        restricted = config.plan_blocked_windows
        zone = config.schedule_timezone or config.appointment_timezone
        self._blocked_windows = DailyWindows(zone, restricted) if restricted else None
        self._now = now
        self._mail_retry_after: dict[str, datetime] = {}
        self._goal_wake: tuple[str, datetime] | None = None

    async def _index(self) -> tuple[int, dict[str, Any]]:
        record = await self._state.get_state(_NAMESPACE, _INDEX_KEY)
        if record is None:
            return 0, {"open_ids": [], "active_id": "", "outbox": {}}
        if record.schema_version != _SCHEMA_VERSION:
            raise RuntimeError("PlanIndexSchemaUnsupported")
        return record.revision, deepcopy(record.payload)

    async def _row(self, plan_id: str) -> RuntimeStateRecord | None:
        if not plan_id.startswith("plan_") or len(plan_id) != 69:
            return None
        record = await self._state.get_state(_NAMESPACE, plan_id)
        if record is not None and record.schema_version != _SCHEMA_VERSION:
            raise RuntimeError("PlanStateSchemaUnsupported")
        return record

    async def _commit(
        self,
        index_revision: int,
        index: dict[str, Any],
        *,
        plan: dict[str, Any] | None = None,
        plan_revision: int = 0,
        event: LifeEvent | None = None,
    ) -> None:
        writes = [
            self._state._state_write(
                namespace=_NAMESPACE,
                state_key=_INDEX_KEY,
                expected_revision=index_revision,
                schema_version=_SCHEMA_VERSION,
                payload=index,
            )
        ]
        if plan is not None:
            if plan["status"] in _OPEN:
                occurrence = plan["goal_occurrence_id"] or ("plan:due:" + "0" * 64)
                self._due_content(plan, occurrence, len(index["open_ids"]))
            writes.append(self._state._state_write(
                namespace=_NAMESPACE,
                state_key=plan["plan_id"],
                expected_revision=plan_revision,
                schema_version=_SCHEMA_VERSION,
                payload=plan,
            ))

        async def commit(session: Any) -> None:
            for write in writes:
                await write(session)
            if event is not None:
                recorded = await self._ledger._database_now(session)
                await self._ledger._append_one(session, event, database_now=recorded)

        await self._ledger._write(commit)

    async def list(self, *, offset: int = 0) -> dict[str, Any]:
        """Read a bounded index of open plans; archived outcomes are available by ID."""
        _, index = await self._index()
        open_ids = index["open_ids"]
        offset = max(0, offset)
        items = []
        for plan_id in open_ids[offset:offset + _PAGE_SIZE]:
            record = await self._row(plan_id)
            if record is None or record.payload["status"] not in _OPEN:
                continue
            items.append({
                key: record.payload[key]
                for key in ("plan_id", "title", "status", "version", "not_before")
            })
        next_offset = offset + _PAGE_SIZE
        return {
            "plans": items,
            "active_id": index["active_id"],
            "open_count": len(open_ids),
            "next_offset": next_offset if next_offset < len(open_ids) else None,
        }

    async def get(self, plan_id: str) -> dict[str, Any]:
        """Read one plan, including its own current checkpoint or final report."""
        record = await self._row(plan_id)
        if record is None:
            raise PlanRejected("PlanNotFound")
        return {
            key: value for key, value in record.payload.items()
            if key not in {"goal_sequence", "last_change_event", "terminal_event"}
        }

    async def command(
        self, *, action: str, operation_id: str, actor: str, source_instance_id: str,
        source_occurrence_id: str, surface: str, plan_id: str = "", expected_version: int = 0,
        goal_occurrence_id: str = "", title: str | None = None, content: str | None = None,
        reason: str, next_action: str | None = None, done_when: str | None = None,
        not_before: str | None = None, checkpoint: str | None = None,
        resume_at: str | None = None, worker_run_id: str | None = None, outcome: str | None = None, report: str | None = None,
    ) -> dict[str, Any]:
        """Accept only explicit, versioned decisions from the two authorized windows."""
        if actor != _OWNER or surface not in {"chatter", "heartbeat"}:
            raise PermissionError("PlanActorNotAuthorized")
        if action not in _DECISIONS:
            raise PlanRejected("PlanActionInvalid")
        if action in _GOAL_ACTIONS and (surface != "heartbeat" or not goal_occurrence_id):
            raise PermissionError("PlanGoalRequiresActiveHeartbeatWork")
        for identity in (operation_id, source_occurrence_id, source_instance_id):
            _bounded(identity, 255, required=True)
        reason = _bounded(reason, MAX_NOTE_BYTES, required=True)
        values = {
            "title": title, "content": content, "next_action": next_action, "done_when": done_when,
            "not_before": not_before, "checkpoint": checkpoint, "resume_at": resume_at,
            "outcome": outcome, "report": report, "worker_run_id": worker_run_id,
        }
        allowed = {
            "create": {"title", "content", "next_action", "done_when", "not_before"},
            "update": {"title", "content", "next_action", "done_when", "not_before"},
            "cancel": set(),
            "checkpoint": {"checkpoint", "next_action"},
            "wait": {"checkpoint", "next_action", "resume_at", "worker_run_id"},
            "finish": {"outcome", "report"},
        }[action]
        supplied = {key: value for key, value in values.items() if value is not None}
        if supplied.keys() - allowed:
            raise PlanRejected("PlanFieldsDoNotMatchAction")
        if action in {"create", "update"}:
            for field, limit in (
                ("title", MAX_TITLE_BYTES), ("content", MAX_TEXT_BYTES),
                ("next_action", MAX_NOTE_BYTES), ("done_when", MAX_NOTE_BYTES),
            ):
                if action == "create" or field in supplied:
                    supplied[field] = _bounded(supplied.get(field, ""), limit, required=True)
        if action == "checkpoint" and "checkpoint" not in supplied:
            raise PlanRejected("PlanCheckpointRequired")
        for field in ("checkpoint", "next_action"):
            if field in supplied:
                _bounded(supplied[field], MAX_NOTE_BYTES, required=True)
        if action == "finish":
            if outcome not in {"completed", "failed"}:
                raise PlanRejected("PlanOutcomeInvalid")
            _bounded(report or "", MAX_REPORT_BYTES, required=True)
        for key in ("not_before", "resume_at"):
            if key in supplied:
                supplied[key] = _utc(supplied[key]).isoformat()

        if action == "create":
            if plan_id or expected_version:
                raise PlanRejected("PlanCreateIdentityAlreadySupplied")
            plan_id = f"plan_{_hash(operation_id)}"
        elif type(expected_version) is not int or expected_version < 1:
            raise PlanRejected("PlanExpectedVersionRequired")

        event_id = f"plan:change:{_hash(operation_id)}"
        fingerprint = _hash([
            action, actor, source_instance_id, source_occurrence_id, surface,
            plan_id, expected_version, goal_occurrence_id, reason, supplied,
        ])
        now = self._now().astimezone(UTC)
        for _ in range(_RETRIES):
            duplicate = await self._ledger.get_by_occurrence_id(event_id)
            if duplicate is not None:
                if duplicate.metadata.get("operation_sha256") != fingerprint:
                    raise PlanRejected("PlanOperationPayloadChanged")
                return dict(duplicate.metadata["receipt"])

            if worker_run_id is not None:
                if resume_at is not None:
                    raise PlanRejected("PlanWaitRequiresOneCondition")
                workers = self._service.dsh_workers
                if workers is None:
                    raise PlanRejected("PlanWorkerServiceUnavailable")
                await workers.owned_state(worker_run_id, plan_id)
            index_revision, index = await self._index()
            record = await self._row(plan_id)
            before = record.payload if record is not None else None
            if action == "create":
                if record is not None:
                    # A concurrent exact create may have committed after our event lookup.
                    if await self._ledger.get_by_occurrence_id(event_id) is not None:
                        continue
                    raise PlanRejected("PlanIdentityConflict")
                if len(index["open_ids"]) >= self._capacity:
                    raise PlanRejected("PlanPoolFull")
                plan = {
                    **supplied,
                    "plan_id": plan_id,
                    "version": 1,
                    "status": "pending",
                    "not_before": supplied.get("not_before", now.isoformat()),
                    "source_occurrence_id": source_occurrence_id,
                    "source_instance_id": source_instance_id,
                    "created_surface": surface,
                    "created_at": now.isoformat(),
                    "checkpoint": "",
                    "goal_sequence": 0,
                    "goal_occurrence_id": "",
                }
                index["open_ids"].append(plan_id)
            else:
                if before is None:
                    raise PlanRejected("PlanNotFound")
                if before["version"] != expected_version or before["status"] not in _OPEN:
                    if await self._ledger.get_by_occurrence_id(event_id) is not None:
                        continue
                    raise PlanRejected("PlanVersionOrStatusChanged")
                plan = deepcopy(before)
                plan["version"] += 1
                self._apply(action, plan, index, supplied, goal_occurrence_id, event_id, now)
            plan["last_change_event"] = event_id
            plan["updated_at"] = now.isoformat()
            plan["reason"] = reason
            receipt = {
                "plan_id": plan_id,
                "version": plan["version"],
                "status": plan["status"],
                "not_before": plan["not_before"],
            }
            event = LifeEvent(
                event_id=event_id,
                occurrence_id=event_id,
                sequence=0,
                timestamp=now.isoformat(),
                source="life_engine:plan-pool",
                source_instance_id=source_instance_id,
                channel=LifeEventChannel.LIFE.value,
                event_type=PLAN_MUTATION_EVENT,
                content=plan["report"] if action == "finish" else reason,
                causation_id=source_occurrence_id,
                correlation_id=plan_id,
                metadata={
                    "actor_consciousness_instance_id": actor,
                    "surface": surface,
                    "action": action,
                    "operation_sha256": fingerprint,
                    "goal_occurrence_id": goal_occurrence_id,
                    "before": before,
                    "after": plan,
                    "receipt": receipt,
                },
            )
            try:
                await self._commit(
                    index_revision, index, plan=plan, event=event,
                    plan_revision=record.revision if record is not None else 0,
                )
            except (RuntimeStateConflict, LifeEventOccurrenceConflict):
                continue
            return receipt
        raise RuntimeStateConflict("PlanCASExhausted")

    def _apply(
        self, action: str, plan: dict[str, Any], index: dict[str, Any],
        supplied: dict[str, str], goal_occurrence_id: str, event_id: str, now: datetime,
    ) -> None:
        plan_id = plan["plan_id"]
        if action in _GOAL_ACTIONS and (
            index["active_id"] != plan_id or plan["status"] != "active"
            or plan["goal_occurrence_id"] != goal_occurrence_id
        ):
            raise PlanRejected("PlanGoalChanged")

        if action == "checkpoint":
            plan.update(supplied)
            return
        plan.pop("worker_run_id", None)
        if action == "update":
            if not supplied:
                raise PlanRejected("PlanUpdateFieldsRequired")
            plan.update(supplied)
            if plan["status"] == "active":
                plan["status"] = "pending"
        elif action == "wait":
            plan["status"] = "waiting"
            if "worker_run_id" in supplied:
                plan["worker_run_id"] = supplied["worker_run_id"]
            else:
                resume_at = supplied.get("resume_at", (now + self._retry).isoformat())
                if _utc(resume_at) <= now:
                    raise PlanRejected("PlanResumeTimeMustBeFuture")
                plan["not_before"] = resume_at
            for field in ("checkpoint", "next_action"):
                if field in supplied:
                    plan[field] = supplied[field]
        else:
            index["open_ids"].remove(plan_id)
            plan["status"] = "cancelled" if action == "cancel" else supplied["outcome"]
            if action == "finish":
                plan["report"] = supplied["report"]
                plan["terminal_event"] = event_id
                index["outbox"][plan_id] = event_id

        if index["active_id"] == plan_id:
            index["active_id"] = ""
        plan["goal_occurrence_id"] = ""

    def receipt_write(self, event: LifeEvent) -> dict[str, Any]:
        """Stage the exact heartbeat receipt alongside its Session and cursor."""
        if not is_plan_event(event):
            raise ValueError("PlanGoalReceiptRequiresDueEvent")
        return {
            "namespace": PLAN_DELIVERY_NAMESPACE,
            "state_key": _hash(event.occurrence_id),
            "expected_revision": 0,
            "schema_version": _SCHEMA_VERSION,
            "payload": {
                "occurrence_id": event.occurrence_id,
                "plan_id": event.metadata["plan_id"],
                "target": "heartbeat",
            },
        }

    async def current(self, event: LifeEvent) -> bool:
        """Check that a due event still names the currently active plan work."""
        if not is_plan_event(event) or (
            self._blocked_windows is not None
            and self._blocked_windows.active(self._now()) is not None
        ):
            return False
        record = await self._row(str(event.metadata.get("plan_id") or ""))
        return bool(
            record and record.payload["status"] == "active"
            and record.payload["goal_occurrence_id"] == event.occurrence_id
            and not await self._state.get_state(
                PLAN_DELIVERY_NAMESPACE, _hash(event.occurrence_id),
            )
        )

    async def pending_goal(self) -> LifeEvent | None:
        """Recover the current unacknowledged due event after cursor advancement."""
        _, index = await self._index()
        active_id = index["active_id"]
        if not active_id:
            return None
        row = await self._row(active_id)
        if row is None:
            raise RuntimeError("PlanActiveStateMissing")
        occurrence = row.payload["goal_occurrence_id"]
        if not occurrence:
            return None
        event = await self._ledger.get_by_occurrence_id(occurrence)
        if event is None:
            raise RuntimeError("PlanActiveGoalEventMissing")
        return event if await self.current(event) else None

    async def render_goal(self, event: LifeEvent) -> str:
        """Return the exact bounded plan request already published in the ledger."""
        return event.content if await self.current(event) else ""

    async def poll(self) -> None:
        """Work on a single due Goal; retry terminal mail publication independently."""
        await self._poll_mail()
        now = self._now().astimezone(UTC)
        if self._blocked_windows and self._blocked_windows.active(now) is not None:
            return
        for _ in range(_RETRIES):
            index_revision, index = await self._index()
            record = await self._select(index, now)
            if record is None:
                return
            plan = deepcopy(record.payload)
            if plan["status"] != "active":
                plan["version"] += 1
            plan["status"] = "active"
            plan["updated_at"] = now.isoformat()
            plan["goal_sequence"] += 1
            occurrence = f"plan:due:{_hash([plan['plan_id'], plan['goal_sequence']])}"
            plan["goal_occurrence_id"] = occurrence
            index["active_id"] = plan["plan_id"]
            event = self._due_event(plan, occurrence, now, len(index["open_ids"]))
            try:
                await self._commit(
                    index_revision, index, plan=plan, plan_revision=record.revision, event=event,
                )
            except (RuntimeStateConflict, LifeEventOccurrenceConflict):
                continue
            self._wake_goal(occurrence, now)
            return
        raise RuntimeStateConflict("PlanSchedulerCASExhausted")

    def _wake_goal(self, occurrence: str, now: datetime) -> None:
        prior = self._goal_wake
        if prior is None or prior[0] != occurrence or now >= prior[1]:
            self._goal_wake = (occurrence, now + self._retry)
            self._service._opportunity_wake_event.set()

    async def _select(self, index: dict[str, Any], now: datetime) -> RuntimeStateRecord | None:
        if index["active_id"]:
            record = await self._row(index["active_id"])
            if record is None:
                raise RuntimeError("PlanActiveStateMissing")
            if record.payload["status"] != "active":
                # The index and plan were read separately. A concurrent decision
                # can supersede the index read before we inspect the row.
                return None
            occurrence = record.payload["goal_occurrence_id"]
            receipt = await self._state.get_state(PLAN_DELIVERY_NAMESPACE, _hash(occurrence))
            if receipt is None:
                self._wake_goal(occurrence, now)
                return None
            return record if now >= _utc(receipt.updated_at) + self._retry else None

        ready = []
        for plan_id in index["open_ids"]:
            record = await self._row(plan_id)
            if record is None:
                raise RuntimeError("PlanOpenIndexMismatch")
            plan = record.payload
            if plan["status"] not in {"pending", "waiting"}:
                continue
            if plan["status"] == "waiting" and plan.get("worker_run_id"):
                workers = self._service.dsh_workers
                if workers is not None and await workers.terminal(plan["worker_run_id"], plan_id):
                    ready.append(record)
            elif _utc(plan["not_before"]) <= now:
                ready.append(record)
        return min(
            ready,
            key=lambda row: (
                row.payload["not_before"], row.payload["created_at"], row.state_key,
            ),
            default=None,
        )

    @staticmethod
    def _due_content(plan: dict[str, Any], occurrence: str, count: int) -> str:
        fields = (
            "plan_id", "title", "content", "next_action", "done_when", "version",
            "checkpoint", "source_occurrence_id",
        )
        context = {key: plan[key] for key in fields}
        if plan.get("worker_run_id"):
            context["completed_worker_run_id"] = plan["worker_run_id"]
        context.update(goal_occurrence_id=occurrence, open_plan_count=count)
        content = _prompt_json(context)
        if len(content.encode("utf-8")) > _MAX_DUE_BODY_BYTES:
            raise PlanRejected("PlanGoalDeliveryBodyTooLarge")
        return content

    @classmethod
    def _due_event(cls, plan: dict[str, Any], occurrence: str, now: datetime, count: int) -> LifeEvent:
        return LifeEvent(
            event_id=occurrence,
            occurrence_id=occurrence,
            sequence=0,
            timestamp=now.isoformat(),
            source=PLAN_DUE_SOURCE,
            source_instance_id=PLAN_DUE_SOURCE,
            channel=LifeEventChannel.PROACTIVE.value,
            event_type=PLAN_DUE_EVENT,
            content=cls._due_content(plan, occurrence, count),
            causation_id=plan["last_change_event"],
            correlation_id=plan["plan_id"],
            metadata={
                "target": "heartbeat",
                "plan_id": plan["plan_id"],
                "plan_version": plan["version"],
                "goal_sequence": plan["goal_sequence"],
            },
        )

    async def _poll_mail(self) -> None:
        _, index = await self._index()
        if not index["outbox"]:
            return
        mailbox = getattr(self._service, "session_mailbox", None)
        now = self._now().astimezone(UTC)
        for plan_id, occurrence in index["outbox"].items():
            if self._mail_retry_after.get(plan_id, now) > now:
                continue
            record = await self._row(plan_id)
            if record is None or record.payload.get("terminal_event") != occurrence:
                raise RuntimeError("PlanReportOutboxMismatch")
            plan = record.payload
            # The report is the exact authored body. Wrapping it in JSON here
            # could double the bytes for escaping before the mailbox validates it.
            content = (
                f"计划报告 {plan_id}（{plan['status']}）\n"
                f"标题 {plan['title']}\n"
                f"起因 {plan['source_occurrence_id']}\n\n"
                f"{plan['report']}"
            )
            try:
                if mailbox is None:
                    raise RuntimeError("PlanReportMailboxUnavailable")
                await mailbox.send(
                    operation_id=f"plan-report:{occurrence}",
                    sender="heartbeat",
                    recipient="chatter",
                    content=content,
                    source_occurrence_id=occurrence,
                    correlation_id=plan_id,
                )
            except (LookupError, OSError, RuntimeError, ValueError) as error:
                self._mail_retry_after[plan_id] = now + self._retry
                logger.warning(f"计划报告仍在待交队列 error_type={type(error).__name__}")
                return
            await self._settle_mail(plan_id, occurrence)
            self._mail_retry_after.pop(plan_id, None)
            return

    async def _settle_mail(self, plan_id: str, occurrence: str) -> None:
        """Clear only publication work. The mailbox retains its own delivery state."""
        for _ in range(_RETRIES):
            revision, index = await self._index()
            if index["outbox"].get(plan_id) != occurrence:
                return
            del index["outbox"][plan_id]
            try:
                await self._commit(revision, index)
            except RuntimeStateConflict:
                continue
            return
        raise RuntimeStateConflict("PlanReportOutboxCASExhausted")
