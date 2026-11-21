"""Direct, exact delivery of recent Life Events to the heartbeat."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from src.kernel.logger import get_logger

from ..storage.event_contracts import LifeEventConsumerCursor, LifeEventStorePort
from .event_bus import LifeEvent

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
_REVISIT_SOURCE = "infrastructure:chat-global-silence-revisit"
_SILENCE_REVISIT = "chat.silence_revisit.available"
_RevisitClock = tuple[str, datetime, datetime | None, str]
_logger = get_logger("life_engine")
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
    return (
        event.event_type == _SILENCE_REVISIT
        and event.source == _REVISIT_SOURCE
        and event.channel == "proactive"
        and event.source_instance_id == _REVISIT_SOURCE
    )


def _record(
    event: LifeEvent,
    raw: bytes,
    *,
    reference: bool,
    last_chat_id: str = "",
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
    if last_chat_id:
        header["latest_chat_ref"] = f"life-event-occurrence:{last_chat_id}"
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
        self, store: LifeEventStorePort, *, silence_enabled: bool = True
    ) -> None:
        self._store = store
        self._silence_enabled = silence_enabled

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

    async def _revisit_clock(self, rows: list[LifeEvent]) -> _RevisitClock | None:
        if not self._silence_enabled or not any(
            _candidate(event) and event.event_type == _SILENCE_REVISIT for event in rows
        ):
            return None
        get_clock = getattr(self._store, "chat_global_revisit_clock", None)
        if not callable(get_clock):
            return None
        try:
            return await get_clock()
        except Exception:  # noqa: BLE001 - Freshness is optional for delivery.
            _logger.warning("Silence revisit freshness unavailable")
            return None

    async def has_pending(self) -> bool:
        """Bound look-ahead; a full scanned page can be drained without an LLM."""
        cursor = await self._store.consumer_cursor(HEARTBEAT_RAW_CONSUMER_ID)
        if not cursor.position and not cursor.revision:
            rows = await self._store.read_tail(RECENT_START_ROWS)
        else:
            rows = await self._store.read_since(
                cursor.position, limit=RECENT_START_ROWS + 1
            )
        if len(rows) > RECENT_START_ROWS or any(
            _candidate(event) and event.event_type != _SILENCE_REVISIT for event in rows
        ):
            return True
        revisit_clock = await self._revisit_clock(rows)
        return revisit_clock is not None and any(
            _candidate(event)
            and event.event_type == _SILENCE_REVISIT
            and event.occurrence_id == revisit_clock[0]
            for event in rows
        )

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
        candidates = rows[:SCAN_ROWS]
        revisit_clock = await self._revisit_clock(candidates)

        for event in candidates:
            position = int(event.sequence)
            if position <= through:
                raise ValueError("HeartbeatRawLedgerNotOrdered")
            if not _candidate(event):
                through = position
                continue
            last_chat_id = ""
            if event.event_type == _SILENCE_REVISIT:
                if revisit_clock is None or revisit_clock[0] != event.occurrence_id:
                    through = position
                    continue
                if revisit_clock[3] in (event.correlation_id, event.causation_id):
                    last_chat_id = str(revisit_clock[3])
            if not event.occurrence_id:
                raise ValueError("HeartbeatRawOccurrenceRequired")
            raw = event.content.encode("utf-8")
            record = _record(event, raw, reference=False, last_chat_id=last_chat_id)
            reference = len(record) > _PAGE_BODY_BUDGET
            if reference:
                record = _record(event, raw, reference=True, last_chat_id=last_chat_id)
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

    async def commit(self, page: HeartbeatRawPage) -> None:
        """Advance via CAS after the caller verifies the final model receipt."""
        if page.cursor is None or page.through_position == page.cursor.position:
            return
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
        await self._store.commit_consumer_cursor(
            HEARTBEAT_RAW_CONSUMER_ID,
            expected_position=page.cursor.position,
            expected_revision=page.cursor.revision,
            through_position=page.through_position,
            metadata=durable_metadata,
        )
