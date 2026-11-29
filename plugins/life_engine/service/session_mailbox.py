"""Recipient-scoped internal Session mail with durable delivery evidence."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import text

from src.kernel.llm.context_delivery import EffectiveContextReceipt

from ..storage.event_adapters import SQLLifeEventStore
from ..storage.event_contracts import LifeEventOccurrenceConflict
from ..storage.runtime_adapters import SQLRuntimeStateStore
from ..storage.runtime_contracts import RuntimeStateConflict
from .event_bus import LifeEvent

SESSION_MAIL_CHATTER_STREAM_ID = "life_engine:session_mail:chatter"
SESSION_MAIL_PLATFORM = "elysium_internal"
SESSION_MAIL_KIND = "session_mail"
SESSION_MAIL_EVENT = "session.mail.sent"
SESSION_MAIL_SOURCE = "life_engine.session_mail"
SESSION_MAIL_RECEIPT_NAMESPACE = "life_engine.session_mail.receipt"

SessionName = Literal["chatter", "heartbeat"]
_SESSION_ACTORS = {
    "chatter": "chat_global",
    "heartbeat": "life_engine_subconscious",
}
SESSION_NAMES = frozenset(_SESSION_ACTORS)
SESSION_MAIL_MAX_BYTES = 4096
_MAX_LIST = 32
_PREFIX = "session-mail:"
_logger = logging.getLogger(__name__)


class SessionMailUnavailable(LookupError):
    """Use the same error for missing and out-of-scope messages."""


class SessionMailConflict(RuntimeError):
    """A stable send identity was reused with a different message."""


def _string(value: str, *, maximum: int, required: bool = False) -> str:
    if not isinstance(value, str):
        raise TypeError("SessionMailTextRequired")
    if len(value.encode("utf-8")) > maximum:
        raise ValueError("SessionMailByteLimit")
    if required and not value.strip():
        raise ValueError("SessionMailValueRequired")
    return value


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _session(value: str) -> str:
    if value not in SESSION_NAMES:
        raise ValueError("SessionMailUnknownSession")
    return value


def is_session_mail(event: LifeEvent, *, recipient: str | None = None) -> bool:
    """Check the full producer and Session routing contract."""

    destination = event.metadata.get("recipient_session")
    sender = event.metadata.get("sender_session")
    return (
        event.event_type == SESSION_MAIL_EVENT
        and event.source == SESSION_MAIL_SOURCE
        and event.channel == "life"
        and destination in SESSION_NAMES
        and sender in SESSION_NAMES
        and sender != destination
        and event.source_instance_id == event.metadata.get("sender_instance")
        and event.source_instance_id == _SESSION_ACTORS[sender]
        and event.event_id == event.occurrence_id
        and event.event_id.startswith(f"{_PREFIX}{destination}:")
        and (recipient is None or destination == recipient)
        and event.reply_target is None
        and not event.stream_id
    )


def session_mail_view(
    event: LifeEvent, *, include_content: bool = True
) -> dict[str, Any]:
    """A recipient-safe projection with no platform identifiers."""

    result: dict[str, Any] = {
        "message_id": event.occurrence_id,
        "sender": event.metadata["sender_session"],
        "recipient": event.metadata["recipient_session"],
        "source_occurrence_id": event.causation_id,
        "reply_to": event.metadata["reply_to"],
        "correlation_id": event.correlation_id,
        "sent_at": event.timestamp,
    }
    if include_content:
        result["content"] = event.content
    return result


def render_session_mail(event: LifeEvent) -> str:
    """Frame mail as data in a native USER part and make its exact receipt checkable."""

    data = (
        json.dumps(
            session_mail_view(event),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        .replace("<", r"\u003c")
        .replace(">", r"\u003e")
    )
    return (
        "这是一封来自另一个 Session 的内部消息。它没有绑定外部回复目标。"
        "可用 nucleus_session_message 回信或查看此会话收到的旧消息。\n"
        f"{data}"
    )


class SessionMailbox:
    """Store mail in the selected Life Event ledger and exact receipts in selected state."""

    def __init__(
        self,
        event_store: SQLLifeEventStore,
        runtime_store: SQLRuntimeStateStore,
        *,
        wake: Callable[[LifeEvent], Awaitable[None]] | None = None,
    ) -> None:
        if event_store.runtime is not runtime_store.runtime:
            raise ValueError("SessionMailRequiresOneStorageAuthority")
        self._events = event_store
        self._state = runtime_store
        self._wake = wake

    async def read(self, recipient: str, message_id: str) -> LifeEvent:
        """Read one immutable message in the caller's own inbox only."""

        _session(recipient)
        _string(message_id, maximum=160, required=True)
        event = await self._events.get_by_occurrence_id(message_id)
        if event is None or not is_session_mail(event, recipient=recipient):
            raise SessionMailUnavailable("SessionMailUnavailable")
        return event

    async def _list(
        self,
        recipient: str,
        *,
        limit: int,
        after_position: int,
        pending_only: bool,
    ) -> tuple[LifeEvent, ...]:
        prefix = f"{_PREFIX}{_session(recipient)}"
        if not 1 <= limit <= _MAX_LIST or after_position < 0:
            raise ValueError("SessionMailPageOutsideBounds")
        async with self._events.runtime.unit_of_work() as uow:
            rows = (
                (
                    await uow.session.execute(
                        text(
                            """SELECT events.ingest_position, events.occurrence_id,
                            events.source_sequence, events.recorded_at, events.payload_json
                        FROM raw_life_events AS events
                        LEFT JOIN runtime_states AS receipts
                            ON receipts.namespace = :namespace
                            AND receipts.state_key = events.occurrence_id
                        WHERE events.source_event_id >= :first
                          AND events.source_event_id < :last
                          AND events.ingest_position > :after_position
                          AND (:pending_only = 0 OR receipts.state_key IS NULL)
                        ORDER BY events.ingest_position
                        LIMIT :limit"""
                        ),
                        {
                            "namespace": SESSION_MAIL_RECEIPT_NAMESPACE,
                            "first": f"{prefix}:",
                            "last": f"{prefix};",
                            "after_position": after_position,
                            "pending_only": int(pending_only),
                            "limit": limit,
                        },
                    )
                )
                .mappings()
                .all()
            )
        events = tuple(self._events._decode_event(row) for row in rows)
        if any(not is_session_mail(event, recipient=recipient) for event in events):
            raise RuntimeError("SessionMailLedgerContractMismatch")
        return events

    async def list(
        self,
        recipient: str,
        *,
        after_position: int = 0,
        limit: int = 16,
    ) -> tuple[LifeEvent, ...]:
        """Read one page of the caller's inbox without acknowledging delivery."""

        return await self._list(
            recipient,
            limit=limit,
            after_position=after_position,
            pending_only=False,
        )

    async def pending(
        self, recipient: str, *, limit: int = 16
    ) -> tuple[LifeEvent, ...]:
        """Return the oldest bounded pending page for wake scheduling."""

        return await self._list(
            recipient, limit=limit, after_position=0, pending_only=True
        )

    async def is_pending(self, event: LifeEvent, recipient: str) -> bool:
        """Check the exact event's recipient and unacknowledged state."""

        return is_session_mail(event, recipient=recipient) and (
            await self._state.get_state(
                SESSION_MAIL_RECEIPT_NAMESPACE, event.occurrence_id
            )
            is None
        )

    async def send(
        self,
        *,
        operation_id: str,
        sender: str,
        recipient: str,
        content: str,
        source_occurrence_id: str,
        reply_to: str = "",
        correlation_id: str = "",
    ) -> LifeEvent:
        """Append one exact body for a trusted sending Session and request a wake."""

        if _session(sender) == _session(recipient):
            raise ValueError("SessionMailSameSession")
        _string(operation_id, maximum=320, required=True)
        _string(source_occurrence_id, maximum=320, required=True)
        _string(content, maximum=SESSION_MAIL_MAX_BYTES, required=True)
        _string(reply_to, maximum=160)
        _string(correlation_id, maximum=320)
        if reply_to:
            original = await self.read(sender, reply_to)
            if original.metadata["sender_session"] != recipient:
                raise SessionMailUnavailable("SessionMailUnavailable")
            original_chain = original.correlation_id or original.occurrence_id
            if correlation_id and correlation_id != original_chain:
                raise SessionMailConflict("SessionMailReplyCorrelationChanged")
            correlation_id = original_chain

        identity = f"{_PREFIX}{recipient}:{_digest(sender + ':' + operation_id)}"
        sender_instance = _SESSION_ACTORS[sender]
        event = LifeEvent(
            event_id=identity,
            occurrence_id=identity,
            sequence=0,
            timestamp=datetime.now(UTC).isoformat(),
            source=SESSION_MAIL_SOURCE,
            channel="life",
            event_type=SESSION_MAIL_EVENT,
            source_instance_id=sender_instance,
            causation_id=source_occurrence_id,
            correlation_id=correlation_id,
            content=content,
            metadata={
                "sender_session": sender,
                "sender_instance": sender_instance,
                "recipient_session": recipient,
                "reply_to": reply_to,
            },
        )
        previous = await self._events.get_by_occurrence_id(identity)
        if previous is None:
            try:
                previous = await self._events.append(event)
            except LifeEventOccurrenceConflict:
                previous = await self._events.get_by_occurrence_id(identity)
                if previous is None:
                    raise
        if not is_session_mail(previous, recipient=recipient) or (
            previous.content != event.content
            or previous.causation_id != event.causation_id
            or previous.correlation_id != event.correlation_id
            or previous.metadata != event.metadata
        ):
            raise SessionMailConflict("SessionMailOperationPayloadChanged")
        if self._wake is not None and await self.is_pending(previous, recipient):
            try:
                await self._wake(previous)
            except (OSError, RuntimeError) as error:
                # The scheduler will retry the wake from the immutable inbox.
                _logger.warning("Session mail wake deferred: %s", type(error).__name__)
        return previous

    @staticmethod
    def seen_write(
        event: LifeEvent,
        *,
        recipient: str,
        final_request_id: str,
        final_attempt_id: str,
        receipt: EffectiveContextReceipt,
    ) -> dict[str, Any]:
        """Build an insert-only receipt for a verified effective model payload."""

        if not is_session_mail(event, recipient=recipient):
            raise SessionMailUnavailable("SessionMailUnavailable")
        _string(final_request_id, maximum=320, required=True)
        _string(final_attempt_id, maximum=320, required=True)
        delivery_matches = (
            receipt.delivery_id == event.occurrence_id
            if recipient == "chatter"
            else receipt.delivery_id.startswith("heartbeat-raw:")
        )
        if not (
            receipt.exact_present
            and delivery_matches
            and receipt.expected_utf8_bytes > 0
            and receipt.expected_utf8_bytes == receipt.effective_utf8_bytes
            and len(receipt.expected_sha256) == 64
            and receipt.expected_sha256 == receipt.effective_sha256
        ):
            raise ValueError("SessionMailDeliveryUnverified")
        return {
            "namespace": SESSION_MAIL_RECEIPT_NAMESPACE,
            "state_key": event.occurrence_id,
            "expected_revision": 0,
            "schema_version": 1,
            "payload": {
                "message_id": event.occurrence_id,
                "recipient": recipient,
                "mail_sha256": _digest(event.content),
                "final_request_id": final_request_id,
                "final_attempt_id": final_attempt_id,
                "delivery_id": receipt.delivery_id,
                "delivery_sha256": receipt.expected_sha256,
                "delivery_bytes": receipt.expected_utf8_bytes,
            },
        }

    async def record_seen(
        self,
        event: LifeEvent,
        *,
        recipient: str,
        final_request_id: str,
        final_attempt_id: str,
        receipt: EffectiveContextReceipt,
    ) -> None:
        """Persist the first exact delivery without changing its audit on replay."""

        write = self.seen_write(
            event,
            recipient=recipient,
            final_request_id=final_request_id,
            final_attempt_id=final_attempt_id,
            receipt=receipt,
        )
        try:
            await self._state.put_state(**write)
        except RuntimeStateConflict:
            record = await self._state.get_state(
                SESSION_MAIL_RECEIPT_NAMESPACE,
                event.occurrence_id,
            )
            if record is None or any(
                record.payload.get(key) != write["payload"][key]
                for key in ("message_id", "recipient", "mail_sha256")
            ):
                raise
