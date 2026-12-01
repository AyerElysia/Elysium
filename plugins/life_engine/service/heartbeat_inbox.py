"""Direct, exact delivery of recent Life Events to the heartbeat."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from ..storage.event_contracts import LifeEventConsumerCursor, LifeEventStorePort
from ..storage.runtime_contracts import RuntimeStateRecord, RuntimeStateStorePort
from .event_bus import LifeEvent
from .heartbeat_workers import is_worker_result
from .plan_pool import is_plan_event
from .session_mailbox import is_session_mail

HEARTBEAT_RAW_CONSUMER_ID = "life_engine_heartbeat_raw:v1"
HEARTBEAT_RAW_OPEN = '<heartbeat_raw_events delivery_id="'
HEARTBEAT_RAW_CLOSE = "</heartbeat_raw_events>"
HEARTBEAT_RAW_RECORD_MARKER = b"@event "
_DELIVERY_ID = re.compile(r"heartbeat-raw:[1-9][0-9]*:[0-9a-f]{24}")
RECENT_START_ROWS = 256
SCAN_ROWS = 64
MAX_PAGE_BYTES = 24_000

_INBOUND = {"chat.message.received", "direct_message"}
_CHATTER_TOOLS = {"conscious_activity_tool_call", "conscious_activity_tool_result"}
_OPPORTUNITY = "opportunity.available"
# Allow room for the stable delivery marker and closing line.
_PAGE_BODY_BUDGET = MAX_PAGE_BYTES - 256


@dataclass(slots=True)
class HeartbeatRawPage:
    """One transport page; events retain their immutable ledger representation."""

    cursor: LifeEventConsumerCursor | None = None
    through_position: int = 0
    events: tuple[LifeEvent, ...] = ()
    reference_only_ids: tuple[str, ...] = ()
    has_more: bool = False
    content: str = ""
    delivery_id: str = ""
    delivery_marker: str = ""
    delivery_sha256: str = ""
    delivery_bytes: int = 0
    committed: bool = False
    acknowledged_mail_ids: set[str] = field(default_factory=set)

    def matches_selected_content(self, text: str) -> bool:
        """Bind every selected event and reference flag to the entire sealed page."""
        if not self.delivery_id or not self.events or text != self.content:
            return False
        references = frozenset(self.reference_only_ids)
        occurrence_ids = {event.occurrence_id for event in self.events}
        if len(occurrence_ids) != len(self.events) or not references <= occurrence_ids:
            return False
        body = b"".join(
            _record(event, event.content.encode(), reference=event.occurrence_id in references)
            for event in self.events
        )
        delivery_id = f"heartbeat-raw:{self.through_position}:{hashlib.sha256(body).hexdigest()[:24]}"
        marker = f'{HEARTBEAT_RAW_OPEN}{delivery_id}">'
        content = marker.encode() + b"\n" + body + HEARTBEAT_RAW_CLOSE.encode()
        return (
            self.delivery_id == delivery_id
            and self.delivery_marker == marker
            and text.encode() == content
            and self.delivery_bytes == len(content)
            and self.delivery_sha256 == hashlib.sha256(content).hexdigest()
        )

    @property
    def snapshot_high_water(self) -> int:
        return self.through_position

    @property
    def selected_event_ids(self) -> list[str]:
        return [event.occurrence_id for event in self.events]

    @property
    def has_inbound_messages(self) -> bool:
        return any(event.event_type in _INBOUND for event in self.events)


def heartbeat_delivery_identity(wake_context: str | None) -> tuple[str, str]:
    """Identify a sealed raw page from its protocol header, when present."""
    header, separator, _body = (wake_context or "").partition("\n")
    if (
        not separator
        or not header.startswith(HEARTBEAT_RAW_OPEN)
        or not header.endswith('">')
    ):
        return "", ""
    delivery_id = header[len(HEARTBEAT_RAW_OPEN) : -2]
    return (delivery_id, header) if _DELIVERY_ID.fullmatch(delivery_id) else ("", "")


def _candidate(event: LifeEvent) -> bool:
    """Accept only typed source facts, not other windows' sessions or our output."""
    if event.source_instance_id == "chat_global":
        if event.event_type in _INBOUND and event.channel == "chat":
            return True
        if event.event_type in _CHATTER_TOOLS and event.channel == "tool":
            return event.source == "life_chatter"
    if event.event_type == _OPPORTUNITY:
        return (
            event.source == "opportunity_runtime"
            and event.channel == "life"
            and event.source_instance_id == "infrastructure:opportunity-scheduler"
        )
    return False


def _record(
    event: LifeEvent,
    raw: bytes,
    *,
    reference: bool,
) -> bytes:
    """Frame the original body separately from inert, length-tagged metadata."""
    header: dict[str, Any] = {
        "occurrence_id": event.occurrence_id,
        "position": event.sequence,
        "kind": event.event_type,
        "timestamp": event.timestamp,
        "source": event.source,
        "actor": event.source_instance_id,
        "channel": event.channel,
        "stream_id": event.stream_id,
        "delivery": "reference" if reference else "raw",
        "body_bytes": 0 if reference else len(raw),
        "raw_bytes": len(raw),
        "raw_sha256": hashlib.sha256(raw).hexdigest(),
    }
    if event.causation_id:
        header["causation_id"] = event.causation_id
    if event.correlation_id:
        header["correlation_id"] = event.correlation_id
    if event.event_type in _INBOUND:
        chat = event.metadata.get("chat")
        if isinstance(chat, dict):
            sender = chat.get("sender")
            if isinstance(sender, dict):
                header["sender"] = {
                    key: sender[key][:256]
                    for key in ("id", "name", "card_name", "role")
                    if isinstance(sender.get(key), str) and sender[key]
                }
            if chat.get("attachments"):
                header["attachments_read_view"] = "attachments"
                header["read_with"] = "nucleus_read_event"
        elif isinstance(event.metadata.get("sender"), str):
            header["sender"] = event.metadata["sender"][:256]
    if event.event_type in _CHATTER_TOOLS:
        for key in ("call_id", "tool_name", "tool_success"):
            if key in event.metadata:
                header[key] = event.metadata[key]
    if is_session_mail(event, recipient="heartbeat"):
        header.update({
            key: event.metadata[key]
            for key in ("sender_session", "recipient_session", "reply_to")
        })
    if reference:
        header["content_ref"] = f"life-event-occurrence:{event.occurrence_id}"
        header["read_with"] = "nucleus_read_event"
    metadata = json.dumps(header, separators=(",", ":"), sort_keys=True).encode()
    return (
        HEARTBEAT_RAW_RECORD_MARKER
        + metadata
        + b"\n"
        + (b"" if reference else raw)
        + b"\n"
    )


class HeartbeatInbox:
    """Read the ledger directly and commit only successful pages."""

    consumer_id = HEARTBEAT_RAW_CONSUMER_ID

    def __init__(
        self, store: LifeEventStorePort, *,
        personal_candidate: Callable[[LifeEvent], Awaitable[bool]] | None = None,
        pending_internal: Callable[[int], Awaitable[tuple[LifeEvent, ...]]] | None = None,
    ) -> None:
        self._store = store
        self._personal_candidate = personal_candidate
        self._pending_internal = pending_internal

    async def _pending_before_cursor(self, position: int) -> tuple[LifeEvent, ...]:
        if not position or self._pending_internal is None:
            return ()
        return await self._pending_internal(position)

    async def _eligible(self, event: LifeEvent) -> bool:
        return _candidate(event) or (
            self._personal_candidate is not None
            and await self._personal_candidate(event)
        )

    async def _cursor(self) -> LifeEventConsumerCursor:
        cursor = await self._store.consumer_cursor(HEARTBEAT_RAW_CONSUMER_ID)
        if cursor.position or cursor.revision:
            return cursor
        tail = await self._store.read_tail(RECENT_START_ROWS)
        if not tail:
            return cursor
        start = int(tail[0].sequence) - 1
        if start <= 0:
            return cursor
        # This is an explicit recent-read scope, not a receipt for earlier rows.
        # Older authoritative events remain available by occurrence.
        return await self._store.commit_consumer_cursor(
            HEARTBEAT_RAW_CONSUMER_ID,
            expected_position=cursor.position,
            expected_revision=cursor.revision,
            through_position=start,
            metadata={
                "recent_start_rows": RECENT_START_ROWS,
                "recent_start_boundary": start,
                "checkpoint": "initial_recent_scope_not_delivery",
            },
        )

    async def has_pending(self) -> bool:
        """Bound look-ahead; a full scanned page can be drained without an LLM."""
        cursor = await self._store.consumer_cursor(HEARTBEAT_RAW_CONSUMER_ID)
        if await self._pending_before_cursor(cursor.position):
            return True
        if not cursor.position and not cursor.revision:
            rows = await self._store.read_tail(RECENT_START_ROWS)
        else:
            rows = await self._store.read_since(
                cursor.position, limit=RECENT_START_ROWS + 1
            )
        if len(rows) > RECENT_START_ROWS:
            return True
        for event in rows:
            if await self._eligible(event):
                return True
        return False

    async def prepare(self) -> HeartbeatRawPage:
        """Build a bounded envelope without interpreting or rewriting event bodies."""
        cursor = await self._cursor()
        rows = await self._store.read_since(cursor.position, limit=SCAN_ROWS + 1)
        records: list[bytes] = []
        accepted: list[LifeEvent] = []
        refs: list[str] = []
        size = 0
        through = cursor.position
        more = len(rows) > SCAN_ROWS
        old_pending = await self._pending_before_cursor(cursor.position)
        candidates = [(event, False) for event in old_pending]
        candidates.extend((event, True) for event in rows[:SCAN_ROWS])

        for event, advance_cursor in candidates:
            position = int(event.sequence)
            if advance_cursor and position <= through:
                raise ValueError("HeartbeatRawLedgerNotOrdered")
            if not advance_cursor and not (
                0 < position <= cursor.position
                and (is_plan_event(event) or is_worker_result(event) or is_session_mail(event, recipient="heartbeat"))
            ):
                raise ValueError("HeartbeatPendingInternalEventInvalid")
            if not await self._eligible(event):
                if advance_cursor:
                    through = position
                continue
            if not event.occurrence_id:
                raise ValueError("HeartbeatRawOccurrenceRequired")
            raw = event.content.encode("utf-8")
            record = _record(event, raw, reference=False)
            reference = len(record) > _PAGE_BODY_BUDGET
            if reference:
                if is_plan_event(event) or is_worker_result(event) or is_session_mail(event, recipient="heartbeat"):
                    raise ValueError("HeartbeatInternalEventExceedsPageBudget")
                record = _record(event, raw, reference=True)
                if len(record) > _PAGE_BODY_BUDGET:
                    raise ValueError("HeartbeatRawRecordMetadataExceedsBudget")
            if size + len(record) > _PAGE_BODY_BUDGET:
                more = True
                break
            records.append(record)
            accepted.append(event)
            if reference:
                refs.append(event.occurrence_id)
            size += len(record)
            if advance_cursor:
                through = position

        if not records:
            return HeartbeatRawPage(cursor, through, has_more=more)
        body = b"".join(records)
        delivery_id = f"heartbeat-raw:{through}:{hashlib.sha256(body).hexdigest()[:24]}"
        marker = f'{HEARTBEAT_RAW_OPEN}{delivery_id}">'
        sealed = marker.encode() + b"\n" + body + HEARTBEAT_RAW_CLOSE.encode()
        if len(sealed) > MAX_PAGE_BYTES:
            raise ValueError("HeartbeatRawPageExceedsBudget")
        return HeartbeatRawPage(
            cursor=cursor,
            through_position=through,
            events=tuple(accepted),
            reference_only_ids=tuple(refs),
            has_more=more,
            content=sealed.decode("utf-8"),
            delivery_id=delivery_id,
            delivery_marker=marker,
            delivery_sha256=hashlib.sha256(sealed).hexdigest(),
            delivery_bytes=len(sealed),
        )

    @staticmethod
    def _cursor_write(page: HeartbeatRawPage) -> dict[str, Any]:
        if page.cursor is None:
            raise ValueError("HeartbeatRawCursorRequired")
        durable_metadata = {
            key: page.cursor.metadata[key]
            for key in ("recent_start_rows", "recent_start_boundary")
            if key in page.cursor.metadata
        }
        durable_metadata["checkpoint"] = (
            "exact_page_delivery" if page.content else "no_matching_events_scanned"
        )
        if page.content:
            durable_metadata.update(
                delivery_id=page.delivery_id,
                delivery_sha256=page.delivery_sha256,
                delivery_bytes=page.delivery_bytes,
                events=len(page.events),
                references=len(page.reference_only_ids),
            )
        return {
            "expected_position": page.cursor.position,
            "expected_revision": page.cursor.revision,
            "through_position": page.through_position,
            "metadata": durable_metadata,
        }

    async def commit(self, page: HeartbeatRawPage) -> None:
        """Advance via CAS after the caller verifies the final model receipt."""
        if page.cursor is None or page.through_position == page.cursor.position:
            return
        await self._store.commit_consumer_cursor(
            self.consumer_id, **self._cursor_write(page),
        )

    async def commit_session(
        self,
        page: HeartbeatRawPage,
        *,
        runtime_store: RuntimeStateStorePort,
        state_write: dict[str, Any],
        receipt_writes: tuple[dict[str, Any], ...] = (),
    ) -> RuntimeStateRecord:
        """Commit the native session and the verified receipt in one transaction."""
        from ..storage.runtime_adapters import commit_heartbeat_session_and_cursor

        state, _cursor = await commit_heartbeat_session_and_cursor(
            runtime_store,
            self._store,
            state_write=state_write,
            consumer_id=self.consumer_id,
            cursor_write=self._cursor_write(page),
            receipt_writes=receipt_writes,
        )
        return state
