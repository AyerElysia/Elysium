"""Durable, owner-bound revisit opportunities for the main chat session."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from sqlalchemy import text

from .event_bus import LifeEvent, LifeEventChannel, LifeEventPriority

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ..storage.event_adapters import SQLLifeEventStore
    from .opportunity_windows import DailyWindows

SILENCE_REVISIT_EVENT = "chat.silence_revisit.available"
_SILENCE_REVISIT_SEEN = "chat.silence_revisit.seen"
_SILENCE_REVISIT_DECIDED = "chat.silence_revisit.decided"
_SILENCE_REVISIT_REFLECTED = "chat.silence_revisit.reflected"
_SILENCE_REVISIT_REFLECTION_MISSING = "chat.silence_revisit.reflection_missing"
_SILENCE_REVISIT_SOURCE = "infrastructure:chat-global-silence-revisit"
_PREFIX = "chat:silence-revisit:v2:"
_DEFAULT_PROMPT_PATH = Path(__file__).resolve().parents[1] / "templates" / "REVISIT.md"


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
    source_instance_id: str = _SILENCE_REVISIT_SOURCE,
) -> LifeEvent:
    return LifeEvent(
        event_id=identity,
        occurrence_id=identity,
        sequence=0,
        timestamp=when.astimezone(UTC).isoformat(),
        source=_SILENCE_REVISIT_SOURCE,
        source_instance_id=source_instance_id,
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
        default_delay_minutes: int,
        delay_min_minutes: int = 1,
        delay_max_minutes: int = 1440,
        prompt_path: Path | None = None,
        blocked_windows: DailyWindows | None = None,
        timezone: str = "UTC",
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if (
            silence_minutes < 1
            or default_delay_minutes < 1
            or not 1 <= delay_min_minutes <= delay_max_minutes
        ):
            raise ValueError("SilenceRevisitInvalidDurationConfig")
        self._ledger = ledger
        self._first_delay = timedelta(minutes=silence_minutes)
        self._default_delay_minutes = default_delay_minutes
        self._delay_min = delay_min_minutes
        self._delay_max = delay_max_minutes
        self._now = now
        self._prompt_path = prompt_path or _DEFAULT_PROMPT_PATH
        self._blocked_windows = blocked_windows
        self._timezone = ZoneInfo(timezone)

    @property
    def default_delay_minutes(self) -> int:
        return self._default_delay_minutes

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

    async def _last_next_focus(self, session: AsyncSession) -> str:
        prefix = f"{_PREFIX}reflection"
        result = await session.execute(
            text(
                """SELECT ingest_position, occurrence_id, source_sequence,
                    recorded_at, payload_json FROM raw_life_events
                    WHERE source_event_id >= :prefix AND source_event_id < :prefix_end
                    ORDER BY ingest_position DESC LIMIT 1"""
            ),
            {"prefix": f"{prefix}:", "prefix_end": f"{prefix};"},
        )
        row = result.mappings().first()
        if row is None:
            return "无"
        note = self._ledger._decode_event(row)
        focus = note.metadata.get("next_focus")
        if (
            note.event_type != _SILENCE_REVISIT_REFLECTED
            or note.source_instance_id != "chat_global"
            or not isinstance(focus, str) or not focus
        ):
            return "无"
        # Quote authored text as data within the personal-opportunity wrapper.
        return json.dumps(focus, ensure_ascii=False).replace("<", r"\u003c").replace(">", r"\u003e")

    async def _prompt_template(self) -> str:
        try:
            return await asyncio.to_thread(self._prompt_path.read_text, encoding="utf-8")
        except FileNotFoundError:
            if self._prompt_path == _DEFAULT_PROMPT_PATH:
                raise
            return await asyncio.to_thread(_DEFAULT_PROMPT_PATH.read_text, encoding="utf-8")

    def _delivery_open(self, at: datetime) -> bool:
        return self._blocked_windows is None or self._blocked_windows.active(at) is None

    async def poll(self) -> LifeEvent | None:
        """Publish a unique due occurrence, or return the same unacknowledged one."""
        async def operation(session: AsyncSession) -> LifeEvent | None:
            inbound, head = await self._frontier(session)
            now = self._now()
            if inbound is None or not self._delivery_open(now):
                return None

            ordinal = 1
            cause = inbound.occurrence_id
            # Time starts when a genuine distinct message was first recorded,
            # so late provider delivery and replay cannot move it backwards.
            inbound_at = _time(inbound.recorded_at or inbound.timestamp)
            due = inbound_at + self._first_delay
            if head is not None:
                if head.event_type == SILENCE_REVISIT_EVENT:
                    return head
                next_due = head.metadata.get("next_due_at")
                if isinstance(next_due, str) and next_due:
                    due = _time(next_due)
                elif head.event_type == _SILENCE_REVISIT_SEEN or (
                    head.event_type == _SILENCE_REVISIT_DECIDED
                    and head.metadata.get("delay_minutes") is None
                    and next_due in (None, "")
                ):
                    # An observed wake can end without a decision. Older passes
                    # also had no due time. Both continue from the recorded time.
                    due = _time(head.timestamp) + timedelta(minutes=self.default_delay_minutes)
                else:
                    raise ValueError("SilenceRevisitNextDueInvalid")
                ordinal = int(head.metadata["ordinal"]) + 1
                cause = head.occurrence_id

            if self._blocked_windows is not None:
                due = self._blocked_windows.next_open(due)
            if now < due:
                return None
            identity = _identity("wake", inbound.occurrence_id, str(ordinal))
            quiet_minutes = (now - inbound_at) // timedelta(minutes=1)
            template = await self._prompt_template()
            content = template.strip().format(
                current_time=now.astimezone(self._timezone).isoformat(timespec="seconds"),
                elapsed_since_inbound=quiet_minutes,
                inbound_occurrence_ref=f"life-event-occurrence:{inbound.occurrence_id}",
                last_next_focus=await self._last_next_focus(session),
            )
            return await self._append(
                session,
                _event(
                    identity=identity,
                    kind=SILENCE_REVISIT_EVENT,
                    when=due,
                    # Preserve wake provenance independently of any outbound target.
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
            if require_pending and (
                head is None
                or head.event_type != SILENCE_REVISIT_EVENT
                or not self._delivery_open(self._now())
            ):
                return False
            return self._is_current(inbound, head, occurrence_id, stream_id)

        return await self._ledger._write(operation)

    async def _get_wake(
        self, session: AsyncSession, occurrence_id: str, stream_id: str,
    ) -> LifeEvent | None:
        wake = await self._ledger.get_by_occurrence_id(occurrence_id, session=session)
        if (
            wake is not None
            and wake.event_type == SILENCE_REVISIT_EVENT
            and wake.source == _SILENCE_REVISIT_SOURCE
            and wake.stream_id == stream_id
        ):
            return wake
        return None

    async def record_seen(self, occurrence_id: str, *, stream_id: str) -> bool:
        """Record an exact delivery, without resurrecting a stale generation."""
        if not occurrence_id.startswith(f"{_PREFIX}wake:"):
            return False

        async def operation(session: AsyncSession) -> bool:
            inbound, head = await self._frontier(session)
            wake = await self._get_wake(session, occurrence_id, stream_id)
            if wake is None:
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

    async def record_reflection(
        self,
        occurrence_id: str,
        *,
        stream_id: str,
        action_id: str,
        monologue: str,
        next_focus: str | None = None,
    ) -> bool:
        """Persist one authored note on a verified wake without moving its head."""
        if not isinstance(monologue, str) or not monologue.strip() or not action_id.strip():
            raise ValueError("SilenceRevisitReflectionRequiresMonologueAndAction")
        if next_focus is not None and not isinstance(next_focus, str):
            raise ValueError("SilenceRevisitNextFocusInvalid")
        focus = next_focus if next_focus and next_focus.strip() else None
        if not occurrence_id.startswith(f"{_PREFIX}wake:"):
            return False

        async def operation(session: AsyncSession) -> bool:
            await self._ledger.lock_chat_global_silence(session)
            wake = await self._get_wake(session, occurrence_id, stream_id)
            if wake is None:
                return False
            seen = await self._ledger.get_by_occurrence_id(
                _identity("seen", occurrence_id), session=session,
            )
            if (
                seen is None or seen.event_type != _SILENCE_REVISIT_SEEN
                or seen.source != _SILENCE_REVISIT_SOURCE or seen.stream_id != stream_id
            ):
                return False
            identity = _identity("reflection", occurrence_id)
            existing = await self._ledger.get_by_occurrence_id(identity, session=session)
            if existing is not None:
                if existing.content != monologue or existing.metadata.get("next_focus") != focus:
                    raise ValueError("SilenceRevisitReflectionConflict")
                return True
            await self._append(
                session,
                _event(
                    identity=identity,
                    kind=_SILENCE_REVISIT_REFLECTED,
                    when=self._now(),
                    stream_id=stream_id,
                    generation=wake.correlation_id,
                    cause=occurrence_id,
                    content=monologue,
                    metadata={
                        "actor_instance_id": "chat_global",
                        "action_id": action_id,
                        "ordinal": wake.metadata["ordinal"],
                        "opportunity_id": occurrence_id,
                        "next_focus": focus,
                    },
                    source_instance_id="chat_global",
                ),
                advance=False,
            )
            return True

        return await self._ledger._write(operation)

    async def record_missing_reflection(
        self, occurrence_id: str, *, stream_id: str, reason: str,
    ) -> bool:
        """Record a technical outcome without impersonating the actor."""
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("SilenceRevisitReflectionMissingRequiresReason")
        if not occurrence_id.startswith(f"{_PREFIX}wake:"):
            return False

        async def operation(session: AsyncSession) -> bool:
            await self._ledger.lock_chat_global_silence(session)
            wake = await self._get_wake(session, occurrence_id, stream_id)
            reflection_id = _identity("reflection", occurrence_id)
            if wake is None or await self._ledger.get_by_occurrence_id(reflection_id, session=session):
                return False
            identity = _identity("reflection-missing", occurrence_id)
            if await self._ledger.get_by_occurrence_id(identity, session=session):
                return True
            await self._append(
                session,
                _event(
                    identity=identity,
                    kind=_SILENCE_REVISIT_REFLECTION_MISSING,
                    when=self._now(),
                    stream_id=stream_id,
                    generation=wake.correlation_id,
                    cause=occurrence_id,
                    content="本次未生成独白。",
                    metadata={
                        "ordinal": wake.metadata["ordinal"],
                        "opportunity_id": occurrence_id,
                        "reason": reason,
                    },
                ),
                advance=False,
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
        """Schedule the next wake after a pass in the active generation."""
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
            minutes = self.default_delay_minutes if delay_minutes is None else delay_minutes
            next_due = (now + timedelta(minutes=minutes)).astimezone(UTC).isoformat()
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
