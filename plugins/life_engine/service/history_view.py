"""Authorization and minimal projections for the read-only Session timeline."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..initiative.contracts import ReachableSurface
from .event_bus import LifeEvent
from .heartbeat_inbox import _candidate
from .session_mailbox import is_session_mail

DELIVERY = {
    "chat.message.received": "received",
    "chat.message.delivery_confirmed": "confirmed",
    "chat.message.delivery_unknown": "unknown",
    "chat.message.delivery_failed": "failed",
    "chat.message.send_requested": "requested",
}
MODEL = "conscious_activity_model_turn"
CALL = {"tool_call", "conscious_activity_tool_call"}
RESULT = {"tool_result", "conscious_activity_tool_result"}
WAKE = {
    "chat.silence_revisit.available",
    "chat.silence_revisit.reflected",
    "chat.care_emergence.available",
    "appointment.due",
}


class HistoryError(ValueError):
    """A safe, model-visible failure code."""


def pack(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def ref(event: LifeEvent, kind: str = "e") -> str:
    return f"{kind}:{event.sequence}:{digest(event.occurrence_id)[:16]}"


@dataclass(frozen=True)
class HistoryAccess:
    """Snapshot of the caller's verified read scope, rebuilt for each call."""

    session: str
    origin: str
    current: str
    routes: dict[str, ReachableSurface]
    internal: bool

    @property
    def binding(self) -> str:
        scope = sorted(
            (sid, s.surface_ref, s.audience_ref, s.chat_type)
            for sid, s in self.routes.items()
        )
        return digest(
            pack([self.session, self.origin, self.current, self.internal, scope])
        )

    def resolve(self, surface: str) -> str:
        ids = [
            sid for sid, route in self.routes.items() if route.surface_ref == surface
        ]
        if len(ids) != 1:
            raise HistoryError("scope_unavailable")
        return ids[0]

    def permits(self, e: LifeEvent) -> bool:
        """A reference never grants authority, even when supplied by another Session."""
        k = e.event_type
        m = e.metadata
        sid = e.stream_id
        if is_session_mail(e):
            return self.internal and self.session in (
                m.get("sender_session"),
                m.get("recipient_session"),
            )
        if k == "session.mail.sent":
            return False
        if self.session == "heartbeat":
            if k == MODEL:
                return e.source == e.source_instance_id == "life_engine_subconscious"
            if k in {"tool_call", "tool_result"}:
                return (
                    e.source == "life_engine"
                    and e.channel == "tool"
                    and bool(m.get("heartbeat_run_id"))
                )
            if k == "heartbeat_reply":
                return e.source == "life_engine" and bool(m.get("heartbeat_run_id"))
            # Limit cross-Session reads to the raw inbox's shared source types.
            if not _candidate(e):
                return False
        if k in WAKE:
            target = sid or m.get("target_stream_id")
            return (
                self.session == "chatter"
                and (
                    (bool(target) and target in self.routes)
                    or (not target and self.internal)
                )
                and (
                    e.source_instance_id == "chat_global"
                    or e.source_instance_id.startswith("infrastructure:")
                )
            )
        if e.source_instance_id != "chat_global":
            return False
        if k in DELIVERY:
            chat = m.get("chat") or {}
            return (
                sid in self.routes
                and e.channel == "chat"
                and isinstance(chat, dict)
                and chat.get("stream_id", sid) == sid
                and chat.get("chat_type", self.routes[sid].chat_type)
                == self.routes[sid].chat_type
            )
        if k in {
            MODEL,
            "conscious_activity_tool_call",
            "conscious_activity_tool_result",
        }:
            from .session_mailbox import SESSION_MAIL_CHATTER_STREAM_ID

            return e.source == "life_chatter" and (
                sid in self.routes
                or (
                    self.internal
                    and self.session == "chatter"
                    and sid == SESSION_MAIL_CHATTER_STREAM_ID
                )
            )
        return False


_PRIVATE_KEYS = re.compile(
    r"(?:^|_)(?:thought|reasoning|reasoning_content|provider_reasoning_content|signature|"
    r"password|secret|api_key|token|authorization|cookie|base64|storage_key|system_prompt|"
    r"redacted_data|request_headers|raw_payload)(?:$|_)",
    re.I,
)
_SECRET = re.compile(
    r"(?i)(?:\b(?:bearer|basic)\s+[a-z0-9._~+/-]+=*|\bsk-[a-z0-9_-]{12,}|"
    r"(?:api[_-]?key|password|access_token|authorization|cookie|secret)\s*[:=]\s*[^\s,;]+|"
    r"data:[\w/+.-]+;base64,[a-z0-9+/=]+)"
)


def sanitize(value: Any, depth: int = 0) -> Any:
    """Strip internal fields even in nested JSON tool output."""
    if depth > 12:
        return "[omitted]"
    if isinstance(value, dict):
        return {
            k: sanitize(v, depth + 1)
            for k, v in value.items()
            if not _PRIVATE_KEYS.search(k)
        }
    if isinstance(value, list):
        return [sanitize(v, depth + 1) for v in value]
    if isinstance(value, str):
        if value.lstrip().startswith(("{", "[")):
            try:
                return pack(sanitize(json.loads(value), depth + 1))
            except (ValueError, RecursionError):
                pass
        return _SECRET.sub("[redacted]", value)
    return value


def _activity_data(event: LifeEvent) -> dict[str, Any]:
    try:
        obj = json.loads(event.content)
    except (ValueError, RecursionError):
        return {}
    return obj if isinstance(obj, dict) else {}


def project(
    e: LifeEvent, access: HistoryAccess, *, full: bool = False
) -> dict[str, Any]:
    """Keep public messages, attempted sends and actions distinguishable."""
    k = e.event_type
    m = e.metadata
    row: dict[str, Any] = {
        "ref": ref(e),
        "at": datetime.fromisoformat(e.timestamp)
        .astimezone()
        .isoformat(timespec="seconds"),
    }
    route = access.routes.get(e.stream_id)
    if route and e.stream_id != access.current:
        row["surface_ref"] = route.surface_ref
    if k in DELIVERY:
        chat = m.get("chat") or {}
        sender = chat.get("sender") or {}
        inbound = DELIVERY[k] == "received"
        row.update(
            kind="message",
            delivery=DELIVERY[k],
            speaker=(
                str(sender.get("card_name") or sender.get("name") or "对方")[:96]
                if inbound
                else "爱莉"
            ),
        )
        if chat.get("attachments"):
            row["attachments"] = "descriptors_only"
        body = e.content
    elif k in CALL | RESULT:
        tool = str(m.get("tool_name") or "")[:120]
        row.update(kind="call" if k in CALL else "result", tool=tool)
        if k in RESULT:
            row["success"] = m.get("tool_success")
        if not access.internal:
            # A tool may have read another conversation in the same rolling Session.
            row["details"] = "private"
            return row
        data = _activity_data(e)
        if k in CALL:
            # Never re-inject model-authored private reasoning or inline media.
            args = data.get("arguments") or m.get("tool_args") or {}
            body = pack(
                {
                    key: args[key]
                    for key in (
                        "action",
                        "file_path",
                        "query",
                        "recipient",
                        "delay",
                        "surface_ref",
                        "message_id",
                    )
                    if isinstance(args, dict) and key in args
                }
            )
        else:
            result = data.get("result")
            if tool in {"history", "view_screen", "generate_image", "bash"}:
                row["details"] = "withheld"
                return row
            body = (
                result
                if isinstance(result, str)
                else pack(result)
                if result is not None
                else ""
            )
    elif k == MODEL:
        row["kind"] = "turn"
        return row
    elif k == "session.mail.sent":
        row.update(
            kind="mail", sender=m["sender_session"], recipient=m["recipient_session"]
        )
        body = e.content
    else:
        row["kind"] = k
        if not access.internal:
            return row
        body = e.content
    text = sanitize(str(body))
    if text != body:
        row["filtered"] = True
    if not full and len(text.encode()) > 512:
        row.update(truncated=True, bytes=len(body.encode()))
        text = text.encode()[:480].decode("utf-8", "ignore")
    row["text"] = text
    return row
