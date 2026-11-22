"""Durable native conversation of the heartbeat Session."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from src.kernel.llm import ROLE, LLMPayload, ReasoningText, Text, ToolCall, ToolResult
from src.kernel.storage import canonical_json_sha256

from ..core.context_stewardship import (
    CHECKPOINT_OPEN,
    HEARTBEAT_CHECKPOINT_FEEDBACK_TEXT,
    build_conversation_groups,
    checkpoint_data,
    strip_compression_required_payloads,
    write_synced_context_file,
)
from .event_builder import EventType, LifeEngineEvent
from .heartbeat_inbox import HEARTBEAT_RAW_CLOSE, heartbeat_delivery_identity
from .historical_redelivery import format_historical_redelivery

HEARTBEAT_ROLLING_NAMESPACE = "life_heartbeat.rolling_context"
HEARTBEAT_ROLLING_STATE_KEY = "subconscious"
HEARTBEAT_ROLLING_SNAPSHOT_VERSION = 2
HEARTBEAT_ROLLING_FILENAME = "life_heartbeat_rolling_context.json"
HEARTBEAT_QUIET_TURN_TEXT = "<heartbeat_turn/>"

_VISIBLE_JSON_KEYS = (
    "assistant_message",
    "thought",
    "content",
    "text",
    "statement",
    "continuity_text",
)


def format_visible_event(event: LifeEngineEvent) -> str:
    """Render a declared projection, labelling explicit historical redelivery."""

    return format_historical_redelivery(event, _format_visible_event_body(event))


def _format_visible_event_body(event: LifeEngineEvent) -> str:
    """Render one life-domain event as first-person-readable text.

    Infrastructure protocol JSON is not copied into the rolling window.
    """

    event_type = event.event_type
    if event_type == EventType.SUMMARY:
        return ""
    content = str(event.content or "").strip()
    if event_type == EventType.MESSAGE:
        sender = str(event.sender or event.source or "").strip()
        body = content or _visible_from_raw(event.raw_content)
        if not body:
            return ""
        return f"{sender}: {body}" if sender else body
    if event_type in {EventType.HEARTBEAT, EventType.SYSTEM_OPPORTUNITY}:
        return content or _visible_from_raw(event.raw_content)
    if event_type == EventType.CONSCIOUS_ACTIVITY:
        extracted = _visible_from_raw(event.raw_content) or content
        return extracted
    if event_type == EventType.TOOL_CALL:
        name = str(event.tool_name or "tool").strip() or "tool"
        args = event.tool_args if isinstance(event.tool_args, dict) else {}
        rendered_args = _short_args(args)
        return f"{name}({rendered_args})" if rendered_args else name
    if event_type == EventType.TOOL_RESULT:
        name = str(event.tool_name or "tool").strip() or "tool"
        body = content or _visible_from_raw(event.raw_content)
        status = "ok" if event.tool_success is not False else "fail"
        if body:
            return f"{name} [{status}] {body}"
        return f"{name} [{status}]"
    if event_type == EventType.AGENT_RESULT:
        name = str(event.tool_name or "agent").strip() or "agent"
        body = content or _visible_from_raw(event.raw_content)
        return f"{name}: {body}" if body else name
    return content


def rolling_payloads_only(payloads: Sequence[LLMPayload]) -> list[LLMPayload]:
    """Drop pinned SYSTEM/TOOL prefix; rolling never owns those bytes."""

    return [
        payload
        for payload in payloads
        if isinstance(payload, LLMPayload)
        and getattr(payload, "role", None) not in {ROLE.SYSTEM, ROLE.TOOL}
    ]


def is_heartbeat_quiet_turn_payload(payload: LLMPayload) -> bool:
    """Return True for the request-only quiet-turn USER frame."""

    if getattr(payload, "role", None) != ROLE.USER:
        return False
    texts = [
        str(getattr(part, "text", "") or "")
        for part in list(getattr(payload, "content", None) or [])
        if isinstance(part, Text)
    ]
    return "".join(texts) == HEARTBEAT_QUIET_TURN_TEXT


def ensure_heartbeat_user_turn(
    payloads: Sequence[LLMPayload],
) -> list[LLMPayload]:
    """Guarantee the rolling conversation can legally start a model turn.

    Kernel validation rejects assistant-first conversations.  A quiet
    heartbeat has no new life-domain USER body; this inserts a stable,
    content-free protocol frame so the request can still append an
    assistant reply. A quiet frame with native activity can enter the session.
    """

    typed = [payload for payload in payloads if isinstance(payload, LLMPayload)]
    convo = rolling_payloads_only(typed)
    if convo and convo[0].role != ROLE.ASSISTANT:
        return typed
    opener = LLMPayload(ROLE.USER, [Text(HEARTBEAT_QUIET_TURN_TEXT)])
    if not convo:
        typed.append(opener)
        return typed
    insert_at = 0
    for index, payload in enumerate(typed):
        if payload.role not in {ROLE.SYSTEM, ROLE.TOOL}:
            insert_at = index
            break
    typed.insert(insert_at, opener)
    return typed


def copy_rolling_payloads(payloads: Sequence[LLMPayload]) -> list[LLMPayload]:
    """Copy rolling payloads so live request merges cannot mutate the snapshot."""

    copied: list[LLMPayload] = []
    for payload in payloads:
        if not isinstance(payload, LLMPayload):
            continue
        copied.append(
            LLMPayload(payload.role, list(getattr(payload, "content", None) or []))
        )
    return copied


def trajectory_history_payloads(payloads: Sequence[LLMPayload]) -> list[LLMPayload]:
    """Keep user, assistant, and tool-result turns. Drop system text and tool schemas."""

    kept: list[LLMPayload] = []
    for payload in payloads:
        if not isinstance(payload, LLMPayload):
            continue
        if payload.role == ROLE.SYSTEM:
            continue
        if payload.role == ROLE.TOOL and not any(
            isinstance(part, ToolResult) for part in list(payload.content or [])
        ):
            continue
        kept.append(payload)
    return kept


def serialize_rolling_payloads(payloads: Sequence[LLMPayload]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for payload in trajectory_history_payloads(payloads):
        serialized = _serialize_payload(payload)
        if serialized is not None:
            items.append(serialized)
    return items


def deserialize_rolling_payloads(raw: Any) -> list[LLMPayload]:
    if not isinstance(raw, dict):
        raise RuntimeError("HeartbeatRollingSnapshotNotObject")
    version = raw.get("version", 1)
    if version not in (1, HEARTBEAT_ROLLING_SNAPSHOT_VERSION):
        raise RuntimeError(f"HeartbeatRollingSnapshotVersionUnsupported:{version}")
    # Early local snapshots may omit this envelope field. An explicit other
    # surface is never a compatible heartbeat snapshot.
    if raw.get("runtime_key") not in {None, HEARTBEAT_ROLLING_NAMESPACE}:
        raise RuntimeError("HeartbeatRollingRuntimeKeyMismatch")
    payload_items = raw.get("payloads")
    if not isinstance(payload_items, list):
        raise RuntimeError("HeartbeatRollingPayloadsNotList")
    expected = raw.get("payload_digest")
    actual = canonical_json_sha256(payload_items)
    if not isinstance(expected, str) or expected != actual:
        raise RuntimeError("HeartbeatRollingPayloadDigestMismatch")
    payloads: list[LLMPayload] = []
    for item in payload_items:
        if not isinstance(item, dict) or not isinstance(item.get("content"), list):
            raise RuntimeError("HeartbeatRollingPayloadCannotBeDecoded")
        payload = _deserialize_payload(item)
        if payload is None or len(payload.content) != len(item["content"]):
            raise RuntimeError("HeartbeatRollingPayloadCannotBeDecoded")
        payloads.append(payload)
    return payloads


def snapshot_dict(payloads: Sequence[LLMPayload]) -> dict[str, Any]:
    serialized = serialize_rolling_payloads(payloads)
    return {
        "version": HEARTBEAT_ROLLING_SNAPSHOT_VERSION,
        "runtime_key": HEARTBEAT_ROLLING_NAMESPACE,
        "payload_digest": canonical_json_sha256(serialized),
        "payloads": serialized,
    }


async def load_heartbeat_rolling(
    *,
    service: Any | None,
    workspace_path: str,
) -> list[LLMPayload]:
    store = _runtime_store(service)
    if store is not None:
        record = await store.get_state(
            HEARTBEAT_ROLLING_NAMESPACE,
            HEARTBEAT_ROLLING_STATE_KEY,
        )
        if record is None:
            service._heartbeat_rolling_revision = 0
            return []
        payloads = _restore_heartbeat_rolling(record.payload)
        service._heartbeat_rolling_revision = int(record.revision)
        return payloads

    path = _local_snapshot_path(workspace_path)
    if not path.exists():
        return []
    try:
        raw = json.loads(await asyncio.to_thread(path.read_text, encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - never turn corruption into empty state
        raise RuntimeError("HeartbeatRollingSnapshotUnreadable") from exc
    return _restore_heartbeat_rolling(raw)


def _restore_heartbeat_rolling(raw: Any) -> list[LLMPayload]:
    payloads = deserialize_rolling_payloads(raw)
    return heartbeat_legacy_history(payloads) if raw.get("version", 1) == 1 else payloads


def heartbeat_rolling_state_write(
    payloads: Sequence[LLMPayload], *, expected_revision: int,
) -> dict[str, Any]:
    """Build the optimistic state write used for a committed native Session."""

    return {
        "namespace": HEARTBEAT_ROLLING_NAMESPACE,
        "state_key": HEARTBEAT_ROLLING_STATE_KEY,
        "expected_revision": expected_revision,
        "schema_version": HEARTBEAT_ROLLING_SNAPSHOT_VERSION,
        "payload": snapshot_dict(payloads),
    }


async def save_heartbeat_rolling(
    payloads: Sequence[LLMPayload],
    *,
    service: Any | None,
    workspace_path: str,
) -> None:
    data = snapshot_dict(payloads)
    store = _runtime_store(service)
    if store is not None:
        expected_revision = getattr(service, "_heartbeat_rolling_revision", None)
        if expected_revision is None:
            # Compatibility for an isolated first save. Production loads before
            # every heartbeat; subsequent writes must use that observed version.
            latest = await store.get_state(
                HEARTBEAT_ROLLING_NAMESPACE,
                HEARTBEAT_ROLLING_STATE_KEY,
            )
            expected_revision = int(latest.revision) if latest is not None else 0
            service._heartbeat_rolling_revision = expected_revision
        record = await store.put_state(
            namespace=HEARTBEAT_ROLLING_NAMESPACE,
            state_key=HEARTBEAT_ROLLING_STATE_KEY,
            expected_revision=expected_revision,
            schema_version=HEARTBEAT_ROLLING_SNAPSHOT_VERSION,
            payload=data,
        )
        if record is None or int(record.revision) != expected_revision + 1:
            raise RuntimeError("HeartbeatRollingCommitReceiptInvalid")
        # A failed/cancelled put may have committed. Do not adopt an unobserved
        # revision; the caller must explicitly read back before another save.
        service._heartbeat_rolling_revision = int(record.revision)
        return

    path = _local_snapshot_path(workspace_path)
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)
    await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(write_synced_context_file, path, text)


def estimate_payload_chars(payloads: Sequence[LLMPayload]) -> int:
    try:
        return len(
            json.dumps(
                snapshot_dict(payloads),
                ensure_ascii=False,
                separators=(",", ":"),
                default=str,
            )
        )
    except Exception:  # noqa: BLE001
        return sum(len(str(payload)) for payload in payloads)


def _runtime_store(service: Any | None) -> Any | None:
    if service is None:
        return None
    getter = getattr(service, "runtime_state_store", None)
    if not callable(getter):
        return None
    return getter()


def _local_snapshot_path(workspace_path: str) -> Path:
    workspace = str(workspace_path or "").strip()
    if not workspace:
        raise RuntimeError("HeartbeatRollingWorkspaceMissing")
    return Path(workspace).expanduser() / "runtime" / HEARTBEAT_ROLLING_FILENAME


def _visible_from_raw(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return ""
    if isinstance(parsed, dict):
        for key in _VISIBLE_JSON_KEYS:
            value = parsed.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        payload = parsed.get("payload")
        if isinstance(payload, dict):
            for key in _VISIBLE_JSON_KEYS:
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    return ""


def _short_args(args: dict[str, Any]) -> str:
    parts: list[str] = []
    for key, value in list(args.items())[:6]:
        rendered = str(value)
        if len(rendered) > 80:
            rendered = rendered[:77] + "..."
        parts.append(f"{key}={rendered}")
    return ", ".join(parts)


def _serialize_payload(payload: LLMPayload) -> dict[str, Any] | None:
    role = getattr(getattr(payload, "role", None), "value", None)
    if not isinstance(role, str) or not role:
        return None
    content: list[dict[str, Any]] = []
    for part in list(payload.content or []):
        item = _serialize_part(part)
        if item is not None:
            content.append(item)
    if not content:
        return None
    return {"role": role, "content": content}


def _serialize_part(part: object) -> dict[str, Any] | None:
    if isinstance(part, Text):
        return {"type": "text", "text": str(part.text or "")}
    if isinstance(part, ReasoningText):
        return {
            "type": "reasoning_text",
            "text": str(getattr(part, "text", "") or ""),
            "signature": part.signature,
            "redacted_data": part.redacted_data,
        }
    if isinstance(part, ToolCall):
        return {
            "type": "tool_call",
            "call_id": part.id,
            "name": part.name,
            "args": part.args if isinstance(part.args, (dict, str)) else {},
        }
    if isinstance(part, ToolResult):
        return {
            "type": "tool_result",
            "call_id": part.call_id,
            "name": part.name,
            "value": part.value,
        }
    return None


def _deserialize_payload(data: Any) -> LLMPayload | None:
    if not isinstance(data, dict):
        return None
    try:
        role = ROLE(str(data.get("role") or ""))
    except ValueError:
        return None
    if role == ROLE.SYSTEM:
        return None
    content = [
        item
        for item in (
            _deserialize_part(part) for part in list(data.get("content") or [])
        )
        if item is not None
    ]
    if not content:
        return None
    return LLMPayload(role, content)  # type: ignore[arg-type]


def _deserialize_part(part: Any) -> object | None:
    if not isinstance(part, dict):
        return None
    kind = str(part.get("type") or "")
    if kind == "text":
        return Text(str(part.get("text") or ""))
    if kind == "reasoning_text":
        return ReasoningText(
            str(part.get("text") or ""),
            signature=part.get("signature"),
            redacted_data=part.get("redacted_data"),
        )
    if kind == "tool_call":
        args = part.get("args")
        return ToolCall(
            id=part.get("call_id"),
            name=str(part.get("name") or ""),
            args=args if isinstance(args, (dict, str)) else {},
        )
    if kind == "tool_result":
        return ToolResult(
            value=part.get("value"),
            call_id=part.get("call_id"),
            name=part.get("name"),
        )
    return None


def legalize_heartbeat_history(payloads: Sequence[LLMPayload]) -> list[LLMPayload]:
    """Preserve native call/result pairs and discard unpaired legacy tool parts."""

    typed = [payload for payload in payloads if isinstance(payload, LLMPayload)]
    legal: list[LLMPayload] = []
    index = 0
    while index < len(typed):
        payload = typed[index]
        index += 1
        if payload.role == ROLE.USER:
            legal.append(LLMPayload(ROLE.USER, list(payload.content)))
            continue
        if payload.role != ROLE.ASSISTANT:
            # Old snapshots occasionally left an orphan tool result.
            continue

        calls = [part for part in payload.content if isinstance(part, ToolCall)]
        batches: list[list[ToolResult]] = []
        while index < len(typed) and typed[index].role in {ROLE.TOOL, ROLE.TOOL_RESULT}:
            batches.append([
                part for part in typed[index].content if isinstance(part, ToolResult)
            ])
            index += 1
        call_counts = Counter(call.id for call in calls if call.id)
        result_counts = Counter(
            part.call_id for batch in batches for part in batch if part.call_id
        )
        paired = {
            identity for identity, count in call_counts.items()
            if count == 1 and result_counts[identity] == 1
        }
        parts = [
            part for part in payload.content
            if not isinstance(part, ToolCall) or part.id in paired
        ]
        if parts:
            if legal and legal[-1].role == ROLE.ASSISTANT:
                legal[-1].content.extend(parts)
            else:
                legal.append(LLMPayload(ROLE.ASSISTANT, parts))
        for batch in batches:
            matched = [part for part in batch if part.call_id in paired]
            if matched:
                legal.append(LLMPayload(ROLE.TOOL_RESULT, matched))
    return legal


def _heartbeat_conversation_groups(
    payloads: Sequence[LLMPayload],
) -> list[list[LLMPayload]]:
    """Split native turns after removing scoped, transient kernel controls."""

    cleaned: list[LLMPayload] = []
    for payload in strip_compression_required_payloads(trajectory_history_payloads(payloads)):
        parts = list(payload.content)
        if payload.role == ROLE.USER:
            parts = [
                part for part in parts
                if not isinstance(part, Text) or part.text != HEARTBEAT_CHECKPOINT_FEEDBACK_TEXT
            ]
        if parts:
            cleaned.append(LLMPayload(payload.role, parts))
    return build_conversation_groups(cleaned)


def heartbeat_session_history(payloads: Sequence[LLMPayload]) -> list[LLMPayload]:
    """Retain original native USER, assistant, and paired tool-result turns."""

    history: list[LLMPayload] = []
    for group in _heartbeat_conversation_groups(payloads):
        if group[0].role != ROLE.USER:
            continue
        history.extend(legalize_heartbeat_history(group))
    return history


def heartbeat_confirmed_local_history(
    payloads: Sequence[LLMPayload], *, cursor_position: int,
) -> list[LLMPayload]:
    """Hide a local snapshot's last turn until its inbox cursor is confirmed."""

    history = list(payloads)
    for index in range(len(history) - 1, -1, -1):
        payload = history[index]
        if payload.role != ROLE.USER:
            continue
        for part in payload.content:
            if not isinstance(part, Text) or not part.text.endswith(HEARTBEAT_RAW_CLOSE):
                continue
            delivery_id, marker = heartbeat_delivery_identity(part.text)
            if not delivery_id:
                continue
            _, position, digest = delivery_id.split(":")
            body = part.text[len(marker) + 1:-len(HEARTBEAT_RAW_CLOSE)]
            if int(position) > cursor_position and (
                hashlib.sha256(body.encode("utf-8")).hexdigest()[:24] == digest
            ):
                return history[:index]
        break
    return history


def heartbeat_legacy_history(payloads: Sequence[LLMPayload]) -> list[LLMPayload]:
    """Keep supported v1 history without replaying obsolete projected wake input."""

    groups = _heartbeat_conversation_groups(payloads)
    compatible: list[LLMPayload] = []
    checkpoint = None
    for group in groups:
        opener = group[0]
        if opener.role == ROLE.USER:
            parts = [
                part for part in opener.content
                if isinstance(part, Text) and (
                    part.text == HEARTBEAT_QUIET_TURN_TEXT or heartbeat_delivery_identity(part.text)[0]
                )
            ]
            if parts:
                compatible.extend([LLMPayload(ROLE.USER, parts), *group[1:]])
        for payload in group:
            if payload.role != ROLE.ASSISTANT:
                continue
            for part in payload.content:
                if isinstance(part, Text) and part.text.startswith(CHECKPOINT_OPEN):
                    candidate = LLMPayload(ROLE.ASSISTANT, part)
                    if checkpoint_data(candidate) is not None:
                        checkpoint = candidate

    history = [
        payload
        for group in build_conversation_groups(heartbeat_session_history(compatible))
        if len(group) > 1 or not is_heartbeat_quiet_turn_payload(group[0])
        for payload in group
    ]
    if checkpoint is not None:
        current = checkpoint_data(checkpoint)
        if not any(checkpoint_data(payload) == current for payload in history):
            history = [
                LLMPayload(ROLE.USER, Text(HEARTBEAT_QUIET_TURN_TEXT)),
                checkpoint,
                *history,
            ]
    return history
