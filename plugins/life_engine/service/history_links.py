"""Recover turn membership from authorized facts, without touching the ledger."""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict, deque
from typing import Any

from ..opportunity.appointments import is_appointment_event
from .event_bus import LifeEvent
from .session_mailbox import SESSION_MAIL_CHATTER_STREAM_ID, is_session_mail
from .silence_revisit import _SILENCE_REVISIT_SOURCE, SILENCE_REVISIT_EVENT

_MODEL = "conscious_activity_model_turn"
_CHOICE = "conscious_activity_tool_call"
_RESULT = "conscious_activity_tool_result"
_SEND_STAGES = {
    "chat.message.send_requested",
    "chat.message.delivery_confirmed",
    "chat.message.delivery_failed",
    "chat.message.delivery_unknown",
}
# Limit only the compatibility search. Longer legacy batches remain unlinked.
_LEGACY_BATCH = 32


def _id(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _activity_turn(event: LifeEvent) -> str:
    """A provider call id is local to a generation and never a turn id."""
    kind = event.event_type
    actor = event.source_instance_id
    if (
        event.source == "life_chatter"
        and actor == "chat_global"
        and event.stream_id
        and kind in {_MODEL, _CHOICE, _RESULT, "conscious_activity_state"}
    ):
        return _id(event.correlation_id)
    if kind == _MODEL and event.source == actor == "life_engine_subconscious":
        return _id(event.metadata.get("heartbeat_run_id"))
    # The native heartbeat executor records its own tool envelope, without
    # stream_id or source_instance_id. Only accept the internal producer.
    if (
        event.source == "life_engine"
        and actor in {"", "life_engine_subconscious"}
        and (
            (kind in {"tool_call", "tool_result"} and event.channel == "tool")
            or (kind == "heartbeat_reply" and event.channel == "life")
        )
    ):
        return _id(event.metadata.get("heartbeat_run_id"))
    return ""


def _delivery_turn(event: LifeEvent, choices: dict[str, LifeEvent]) -> str:
    """Join a receipt to the exact chosen action, even on another destination."""
    lineage = event.metadata.get("conscious_activity_lineage")
    chat = event.metadata.get("chat")
    if not isinstance(lineage, dict) or not isinstance(chat, dict):
        return ""
    activity = _id(lineage.get("conscious_activity_id"))
    choice = choices.get(f"{activity}:chosen")
    direction = (
        "requested"
        if event.event_type == "chat.message.send_requested"
        else "delivered"
    )
    if (
        not activity
        or choice is None
        or choice.sequence >= event.sequence
        or event.channel != "chat"
        or event.source_instance_id != choice.source_instance_id
        or event.metadata.get("actor_type") != "consciousness"
        or not event.stream_id
        or chat.get("stream_id") != event.stream_id
        or chat.get("direction") != direction
        or event.causation_id != activity
        or not event.correlation_id
        or event.correlation_id != lineage.get("origin_turn_key")
        or event.correlation_id != choice.correlation_id
        or choice.stream_id != lineage.get("origin_stream_id")
        or not choice.metadata.get("call_id")
        or choice.metadata.get("call_id") != lineage.get("tool_call_id")
    ):
        return ""
    if (
        choice.metadata.get("tool_name") == "action-life_send_to"
        or choice.stream_id != event.stream_id
    ):
        # A send_to leaves the waking surface. Check the actual destination
        # against the chosen surface, not the origin stream or display name.
        from ..initiative.reachability import _opaque_ref

        args = choice.metadata.get("tool_args")
        if (
            not isinstance(args, dict)
            or not chat.get("platform")
            or chat.get("chat_type") not in ("private", "group")
            or args.get("surface_ref")
            != _opaque_ref(
                "surface", chat["platform"], chat["chat_type"], event.stream_id
            )
        ):
            return ""
    return event.correlation_id


def _legacy_wake_stream(event: LifeEvent) -> str:
    """Return a known wake route only. Never infer one from a nearby chat."""
    if event.event_type == "session.mail.sent" and is_session_mail(
        event, recipient="chatter"
    ):
        return SESSION_MAIL_CHATTER_STREAM_ID
    if event.event_type == SILENCE_REVISIT_EVENT and (
        event.source == event.source_instance_id == _SILENCE_REVISIT_SOURCE
        and event.channel == "proactive"
    ):
        return event.stream_id
    if (
        event.event_type == "appointment.due"
        and is_appointment_event(event, target="chatter")
        and event.stream_id == event.metadata.get("target_stream_id")
    ):
        return event.stream_id
    return ""


def _legacy_batches(
    events: list[LifeEvent],
    targets: dict[tuple[str, str], int],
    links: dict[int, str],
) -> None:
    """Reproduce LifeChatter._unread_turn_key for bounded id-only batches.

    Look only for matching digests of consecutive inbox items in one stream.
    Missing or repeated message identities invalidate a candidate; do not use
    text, relative timing, or the nearest generation as a substitute.
    """
    if not targets:
        return
    streams = {stream for stream, _ in targets}
    batches: dict[str, deque[tuple[int, Any]]] = defaultdict(
        lambda: deque(maxlen=_LEGACY_BATCH)
    )
    inbox: list[tuple[LifeEvent, str]] = []
    for event in events:
        if event.event_type != "chat.message.received":
            # _wake_stream_for_personal_opportunity creates a synthetic
            # message id from the occurrence id. Only prove singleton wakes.
            stream = _legacy_wake_stream(event)
            if (
                stream in streams
                and event.occurrence_id
                and event.occurrence_id == event.event_id
            ):
                stable = hashlib.sha256(event.occurrence_id.encode()).hexdigest()
                key = hashlib.sha256(
                    f"{stream}\u241fid:personal_opportunity_{stable}".encode()
                ).hexdigest()
                if targets.get((stream, key), 0) > event.sequence:
                    links.setdefault(event.sequence, key)
            continue
        if event.stream_id not in streams:
            continue
        chat = event.metadata.get("chat")
        mid = ""
        if (
            event.source_instance_id == "chat_global"
            and event.channel == "chat"
            and isinstance(chat, dict)
            and chat.get("stream_id") == event.stream_id
            and chat.get("direction") == "received"
        ):
            mid = _id(chat.get("message_id"))
        inbox.append((event, mid))
    counts = Counter((event.stream_id, mid) for event, mid in inbox)
    for event, mid in inbox:
        stream = event.stream_id
        batch = batches[stream]
        if not mid or counts[stream, mid] != 1 or "\u241f" in mid:
            batch.clear()
            continue
        # Each active prefix consumes each new identifier once. Do not hash
        # every complete concatenation again as the batch grows.
        batch.append(
            (
                event.sequence,
                hashlib.sha256(stream.strip().encode("utf-8", errors="replace")),
            )
        )
        fragment = ("\u241fid:" + mid).encode("utf-8", errors="replace")
        for first, digest in batch:
            digest.update(fragment)
            key = digest.hexdigest()
            if targets.get((stream, key), 0) > event.sequence:
                for seq, _ in batch:
                    if seq >= first:
                        links.setdefault(seq, key)


def _input_ids(event: LifeEvent) -> list[str] | None:
    """Use None only for the legacy schema. Explicit empty input stays empty."""
    try:
        body = json.loads(event.content)
    except (ValueError, RecursionError):
        return []
    if not isinstance(body, dict):
        return []
    if "input_occurrence_ids" not in body:
        return None
    ids = body["input_occurrence_ids"]
    if not isinstance(ids, list) or not all(isinstance(i, str) and i for i in ids):
        return []
    return ids


def turn_links(events: list[LifeEvent]) -> dict[int, str]:
    """Link a bounded, visible, position-ordered Session window to its turns.

    The caller owns access control. The result is evidence only, never a grant.
    An unread batch can grow during follow-up, so keep the earliest proven
    reception of each input. A source action keeps its own original turn.
    """
    links: dict[int, str] = {}
    inputs: dict[str, LifeEvent] = {}
    choices: dict[str, LifeEvent] = {}
    legacy: dict[tuple[str, str], int] = {}
    explicit: set[tuple[str, str]] = set()
    occurrences = Counter(e.occurrence_id for e in events)
    for event in events:
        key = _activity_turn(event)
        if key:
            links[event.sequence] = key
        if (
            key
            and event.event_type == _CHOICE
            and event.event_id == event.occurrence_id
            and occurrences[event.event_id] == 1
        ):
            choices[event.event_id] = event
        if key and event.event_type == _MODEL and event.source == "life_chatter":
            ids = _input_ids(event)
            group = (event.stream_id, key)
            if ids is None:
                legacy.setdefault(group, event.sequence)
            else:
                explicit.add(group)
                for identity in ids:
                    item = inputs.get(identity)
                    if item and (
                        not item.stream_id or item.stream_id == event.stream_id
                    ):
                        links.setdefault(item.sequence, key)
        if (
            event.occurrence_id
            and occurrences[event.occurrence_id] == 1
            and event.event_type not in _SEND_STAGES
            and (
                event.channel in ("chat", "proactive")
                or event.event_type == "session.mail.sent"
            )
        ):
            inputs[event.occurrence_id] = event

    for event in events:
        if event.event_type in _SEND_STAGES:
            key = _delivery_turn(event, choices)
            if key:
                links[event.sequence] = key
    for group in explicit:
        legacy.pop(group, None)
    _legacy_batches(events, legacy, links)
    return links
