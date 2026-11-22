"""Durable, owner-bound revisit opportunities for the main chat session."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from .event_bus import LifeEvent, LifeEventChannel, LifeEventPriority

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ..storage.event_adapters import SQLLifeEventStore

SILENCE_REVISIT_EVENT = "chat.silence_revisit.available"
_SILENCE_REVISIT_SEEN = "chat.silence_revisit.seen"
_SILENCE_REVISIT_DECIDED = "chat.silence_revisit.decided"
_SILENCE_REVISIT_SOURCE = "infrastructure:chat-global-silence-revisit"
_PREFIX = "chat:silence-revisit:v2:"


def _identity(kind: str, *parts: str) -> str:
    digest = hashlib.sha256("\0".join(parts).encode()).hexdigest()
    return f"{_PREFIX}{kind}:{digest}"


def _time(text: str) -> datetime:
    value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        raise ValueError("SilenceRevisitTimeRequiresZone")
    return value.astimezone(UTC)


def _event(
    *,
    identity: str,
    kind: str,
    when: datetime,
    stream_id: str,
    generation: str,
    cause: str,
    content: str,
    metadata: dict[str, object],
) -> LifeEvent:
    return LifeEvent(
        event_id=identity,
        occurrence_id=identity,
        sequence=0,
        timestamp=when.astimezone(UTC).isoformat(),
        source=_SILENCE_REVISIT_SOURCE,
        source_instance_id=_SILENCE_REVISIT_SOURCE,
        channel=LifeEventChannel.PROACTIVE.value,
        event_type=kind,
        stream_id=stream_id,
        correlation_id=generation,
        causation_id=cause,
        priority=int(LifeEventPriority.LOW),
        content=content,
        metadata=metadata,
    )


class RevisitStore:
    """Keep one silence generation, with each transition on the Life Event ledger."""

    def __init__(
        self,
        ledger: SQLLifeEventStore,
        *,
        silence_minutes: int,
        delay_min_minutes: int = 1,
        delay_max_minutes: int = 1440,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if silence_minutes < 1 or not 1 <= delay_min_minutes <= delay_max_minutes:
            raise ValueError("SilenceRevisitInvalidDurationConfig")
        self._ledger = ledger
        self._first_delay = timedelta(minutes=silence_minutes)
        self._delay_min = delay_min_minutes
        self._delay_max = delay_max_minutes
        self._now = now

    async def _frontier(
        self, session: AsyncSession
    ) -> tuple[LifeEvent | None, LifeEvent | None]:
        head_id = await self._ledger.lock_chat_global_silence(session)
        inbound = await self._ledger.latest_chat_global_inbound(session)
        if not head_id:
            return inbound, None
        head = await self._ledger.get_by_occurrence_id(head_id, session=session)
        if head is None or head.source != _SILENCE_REVISIT_SOURCE:
            raise RuntimeError("SilenceRevisitHeadInvalid")
        if inbound is None or head.correlation_id != inbound.occurrence_id:
            head = None
        return inbound, head

    async def _append(
        self, session: AsyncSession, event: LifeEvent, *, advance: bool
    ) -> LifeEvent:
        recorded_at = await self._ledger._database_now(session)
        row = await self._ledger._append_one(session, event, database_now=recorded_at)
        if advance:
            await self._ledger.advance_chat_global_silence(
                session, occurrence_id=row.occurrence_id, at=recorded_at,
            )
        return row

    async def poll(self) -> LifeEvent | None:
        """Publish a unique due occurrence, or return the same unacknowledged one."""
        async def operation(session: AsyncSession) -> LifeEvent | None:
            inbound, head = await self._frontier(session)
            if inbound is None:
                return None

            ordinal = 1
            cause = inbound.occurrence_id
            # Time starts when a genuine distinct message was first recorded,
            # so late provider delivery and replay cannot move it backwards.
            due = _time(inbound.recorded_at or inbound.timestamp) + self._first_delay
            reason = ""
            if head is not None:
                if head.event_type == SILENCE_REVISIT_EVENT:
                    return head
                next_due = head.metadata.get("next_due_at")
                if not isinstance(next_due, str) or not next_due:
                    return None
                due = _time(next_due)
                ordinal = int(head.metadata["ordinal"]) + 1
                cause = head.occurrence_id
                reason = head.content

            if self._now() < due:
                return None
            identity = _identity("wake", inbound.occurrence_id, str(ordinal))
            content = (
                "主会话已安静一段时间。这是一次系统回望机会。"
                "你可以查看主会话历史，决定行动、继续等待或结束本段回望。"
            )
            content += f"\n最近真实消息引用 `life-event-occurrence:{inbound.occurrence_id}`"
            if reason:
                content += f"\n你上次记录的回望原因\n{reason}"
            return await self._append(
                session,
                _event(
                    identity=identity,
                    kind=SILENCE_REVISIT_EVENT,
                    when=due,
                    stream_id=inbound.stream_id,
                    generation=inbound.occurrence_id,
                    cause=cause,
                    content=content,
                    metadata={"ordinal": ordinal, "opportunity_id": identity},
                ),
                advance=True,
            )

        return await self._ledger._write(operation)

    @staticmethod
    def _is_current(
        inbound: LifeEvent | None,
        head: LifeEvent | None,
        occurrence_id: str,
        stream_id: str,
    ) -> bool:
        return bool(
            inbound and head
            and inbound.stream_id == stream_id
            and head.metadata.get("opportunity_id") == occurrence_id
        )

    async def is_current(
        self, occurrence_id: str, *, stream_id: str, require_pending: bool = False,
    ) -> bool:
        """Check the same generation, ingress and optional pending delivery."""
        async def operation(session: AsyncSession) -> bool:
            inbound, head = await self._frontier(session)
            if require_pending and (head is None or head.event_type != SILENCE_REVISIT_EVENT):
                return False
            return self._is_current(inbound, head, occurrence_id, stream_id)

        return await self._ledger._write(operation)

    async def record_seen(self, occurrence_id: str, *, stream_id: str) -> bool:
        """Record an exact delivery, without resurrecting a stale generation."""
        if not occurrence_id.startswith(f"{_PREFIX}wake:"):
            return False

        async def operation(session: AsyncSession) -> bool:
            inbound, head = await self._frontier(session)
            wake = await self._ledger.get_by_occurrence_id(occurrence_id, session=session)
            if wake is None or wake.event_type != SILENCE_REVISIT_EVENT:
                return False
            if wake.stream_id != stream_id:
                return False
            identity = _identity("seen", occurrence_id)
            if await self._ledger.get_by_occurrence_id(identity, session=session):
                return True
            await self._append(
                session,
                _event(
                    identity=identity,
                    kind=_SILENCE_REVISIT_SEEN,
                    when=self._now(),
                    stream_id=stream_id,
                    generation=wake.correlation_id,
                    cause=occurrence_id,
                    content="回望机会已送入主意识的模型请求。",
                    metadata={
                        "ordinal": wake.metadata["ordinal"],
                        "opportunity_id": occurrence_id,
                    },
                ),
                advance=bool(
                    self._is_current(inbound, head, occurrence_id, stream_id)
                    and head is not None and head.event_type == SILENCE_REVISIT_EVENT
                ),
            )
            return True

        return await self._ledger._write(operation)

    async def decide(
        self,
        occurrence_id: str,
        *,
        delay_minutes: int | None,
        action_id: str,
        reason: str,
    ) -> bool:
        """Accept a pass or explicit replacement delay in the active generation."""
        if not action_id.strip() or not reason.strip():
            raise ValueError("SilenceRevisitDecisionRequiresActionAndReason")
        if delay_minutes is not None and (
            type(delay_minutes) is not int
            or not self._delay_min <= delay_minutes <= self._delay_max
        ):
            raise ValueError(
                f"回望 delay 须为 {self._delay_min} 到 {self._delay_max} 的整数分钟。"
            )

        async def operation(session: AsyncSession) -> bool:
            inbound, head = await self._frontier(session)
            identity = _identity("decided", occurrence_id, action_id)
            existing = await self._ledger.get_by_occurrence_id(identity, session=session)
            if existing is not None:
                if existing.content != reason or existing.metadata.get("delay_minutes") != delay_minutes:
                    raise ValueError("SilenceRevisitDecisionConflict")
                return True
            if (
                inbound is None or head is None
                or head.event_type == SILENCE_REVISIT_EVENT
                or not self._is_current(inbound, head, occurrence_id, inbound.stream_id)
            ):
                return False
            now = self._now()
            next_due = (
                (now + timedelta(minutes=delay_minutes)).astimezone(UTC).isoformat()
                if delay_minutes is not None else ""
            )
            await self._append(
                session,
                _event(
                    identity=identity,
                    kind=_SILENCE_REVISIT_DECIDED,
                    when=now,
                    stream_id=inbound.stream_id,
                    generation=inbound.occurrence_id,
                    cause=occurrence_id,
                    content=reason,
                    metadata={
                        "actor_instance_id": "chat_global",
                        "action_id": action_id,
                        "ordinal": head.metadata["ordinal"],
                        "opportunity_id": occurrence_id,
                        "delay_minutes": delay_minutes,
                        "next_due_at": next_due,
                    },
                ),
                advance=True,
            )
            return True

        return await self._ledger._write(operation)
