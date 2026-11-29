"""Plan and verify subject-authored continuation of one Session."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Annotated, Any, ClassVar

from src.app.plugin_system.base import BaseTool
from src.kernel.llm import (
    ROLE,
    Audio,
    File,
    Image,
    LLMPayload,
    LLMRequest,
    ReasoningText,
    Text,
    ToolCall,
    ToolResult,
    Video,
)
from src.kernel.llm.context import LLMContextManager
from src.kernel.llm.exceptions import LLMContextError, LLMTokenLimitError
from src.kernel.llm.policy import ModelStep, PolicySession, create_default_policy
from src.kernel.llm.token_counter import count_payload_tokens
from src.kernel.llm.types import ModelSet
from src.kernel.storage import canonical_json, canonical_json_sha256

LEGACY_SUMMARY_OPEN = "<compressed_life_chatter_context>"
LEGACY_SUMMARY_CLOSE = "</compressed_life_chatter_context>"
LEGACY_SUMMARY_INTRO = (
    "以下是因上下文窗口限制而压缩的旧 life_chatter 对话片段；"
    "请把它视为此前已经发生的背景，不要当作新的用户消息："
)

COMPRESSION_REQUIRED_OPEN = "<context_compression_required>"
COMPRESSION_REQUIRED_CLOSE = "</context_compression_required>"
CHECKPOINT_OPEN = "<subject_self_continuity_checkpoint>"
CHECKPOINT_CLOSE = "</subject_self_continuity_checkpoint>"
GROUP_SCHEMA = "elysium.context_group.v1"
MANIFEST_SCHEMA = "elysium.context_group_manifest.v1"
COMPRESSION_REQUIRED_SCHEMA = "elysium.context_compression_required.v1"
CHECKPOINT_SCHEMA = "elysium.subject_self_continuity_checkpoint.v1"
ARCHIVE_SCHEMA = "elysium.context_group_archive.v1"
ARCHIVE_NAMESPACE = "life_chatter.context_archive"
HEARTBEAT_ARCHIVE_NAMESPACE = "life_heartbeat.context_archive"
CHATTER_RUNTIME_KEY = "life_chatter"
HEARTBEAT_RUNTIME_KEY = "life_heartbeat"
HEARTBEAT_CHECKPOINT_FEEDBACK_TEXT = (
    '<context_checkpoint_feedback technical_only="true">\n'
    "本轮没有工具调用，当前压缩维护尚未完成。"
    "普通独白不能完成上下文容量维护；已耐久保存的滚动链仍保留，"
    "本拍待处理经历尚未消费。请根据压缩清单选择释放边界，"
    "调用 action-author_self_continuity_checkpoint 并亲自书写 "
    "continuity_text；需要原文时可先 tool-read_context_group。"
    "系统不会代写、挑选或删除记忆。若本拍预算内仍未完成，"
    "维护会保留为未完成，普通安静结束不视为压缩成功。\n"
    "</context_checkpoint_feedback>"
)
CHATTER_ARCHIVE_SUBDIR = "context_archive"
HEARTBEAT_ARCHIVE_SUBDIR = "heartbeat_context_archive"
ARCHIVE_MAX_BYTES = 12 * 1024 * 1024
DEFAULT_PRESSURE_RATIO = 0.75
DEFAULT_CHECKPOINT_MAX_BYTES = 32 * 1024
DEFAULT_ARCHIVE_READ_BYTES = 8 * 1024
MAX_ARCHIVE_READ_BYTES = 16 * 1024


class ContextStewardshipError(ValueError):
    """A subject checkpoint or archive operation failed closed."""


class ContextGroupArchiveNotFound(ContextStewardshipError):
    """An immutable group is absent from this Session archive."""


@dataclass(frozen=True, slots=True)
class ContextGroupRecord:
    """One exact, content-addressed prompt group and content-neutral metadata."""

    ordinal: int
    group_ref: str
    utf8_bytes: int
    payload_count: int
    open_tool_chain: bool
    legacy_transport_projection: bool
    record: dict[str, Any]

    def public_descriptor(self) -> dict[str, Any]:
        return {
            "ordinal": self.ordinal,
            "group_ref": self.group_ref,
            "utf8_bytes": self.utf8_bytes,
            "payload_count": self.payload_count,
            "open_tool_chain": self.open_tool_chain,
            "legacy_transport_projection": self.legacy_transport_projection,
        }


@dataclass(frozen=True, slots=True)
class ContextGroupManifest:
    """Stable manifest of groups that can be released at the current boundary."""

    source_manifest_sha256: str
    current_checkpoint_revision: int
    groups: tuple[ContextGroupRecord, ...]


@dataclass(frozen=True, slots=True)
class PreparedSubjectCheckpoint:
    """A validated candidate backed by exact archives and one model attempt."""

    checkpoint_id: str
    revision: int
    checkpoint_payload: LLMPayload
    payloads: list[LLMPayload]
    released_groups: tuple[ContextGroupRecord, ...]
    before_utf8_bytes: int
    after_utf8_bytes: int
    source_request_id: str
    source_attempt_id: str


def archive_target_for_runtime(runtime_key: str) -> tuple[str, str]:
    runtime = str(runtime_key or CHATTER_RUNTIME_KEY).strip() or CHATTER_RUNTIME_KEY
    if runtime == HEARTBEAT_RUNTIME_KEY:
        return HEARTBEAT_ARCHIVE_NAMESPACE, HEARTBEAT_ARCHIVE_SUBDIR
    return ARCHIVE_NAMESPACE, CHATTER_ARCHIVE_SUBDIR


def _json_safe(value: Any) -> Any:
    """Return a deterministic JSON value without retaining object identity."""

    return json.loads(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
    )


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _part_record(part: object) -> dict[str, Any]:
    if isinstance(part, Text):
        return {"type": "text", "text": str(part.text or "")}
    if isinstance(part, ReasoningText):
        return {
            "type": "reasoning_text",
            "text": str(getattr(part, "text", "") or ""),
            "signature": str(getattr(part, "signature", "") or ""),
            "redacted_data": str(getattr(part, "redacted_data", "") or ""),
        }
    if isinstance(part, ToolCall):
        return {
            "type": "tool_call",
            "call_id": str(part.id or ""),
            "name": str(part.name or ""),
            "args": _json_safe(part.args),
        }
    if isinstance(part, ToolResult):
        return {
            "type": "tool_result",
            "call_id": str(part.call_id or ""),
            "name": str(part.name or ""),
            "value": _json_safe(part.value),
        }
    if isinstance(part, (Image, Audio, Video, File)):
        value = str(getattr(part, "value", "") or "")
        media_ref = getattr(part, "media_ref", None)
        return {
            "type": type(part).__name__.lower(),
            "value": value,
            "mime_type": str(getattr(part, "mime_type", "") or ""),
            "size_bytes": getattr(media_ref, "size_bytes", None),
            "sha256": str(getattr(media_ref, "sha256", "") or _sha256_text(value)),
            "source_message_id": str(getattr(media_ref, "source_message_id", "") or ""),
            "origin": str(getattr(media_ref, "origin", "") or ""),
            "persistence_policy": str(
                getattr(media_ref, "persistence_policy", "") or ""
            ),
            "duration": getattr(media_ref, "duration", None),
            "dimensions": list(getattr(media_ref, "dimensions", None) or []),
        }
    to_schema = getattr(part, "to_schema", None)
    if callable(to_schema):
        return {
            "type": "llm_usable_schema",
            "schema": _json_safe(to_schema()),
        }
    raise ContextStewardshipError(
        f"unsupported context content part: {type(part).__name__}"
    )


def _payload_record(payload: LLMPayload) -> dict[str, Any]:
    role = getattr(getattr(payload, "role", None), "value", None)
    if not isinstance(role, str) or not role:
        raise ContextStewardshipError("context payload role is invalid")
    return {
        "role": role,
        "content": [_part_record(part) for part in list(payload.content or [])],
    }


def _group_record(
    group: Sequence[LLMPayload],
    ordinal: int,
    *,
    closed_by_next_user: bool = False,
) -> ContextGroupRecord:
    record = {
        "schema": GROUP_SCHEMA,
        "payloads": [_payload_record(payload) for payload in group],
    }
    encoded = canonical_json(record).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    return ContextGroupRecord(
        ordinal=ordinal,
        group_ref=f"ctxg_{digest}",
        utf8_bytes=len(encoded),
        payload_count=len(group),
        open_tool_chain=_has_open_tool_chain(
            group, closed_by_next_user=closed_by_next_user
        ),
        legacy_transport_projection=any(
            is_legacy_summary_payload(payload) for payload in group
        ),
        record=record,
    )


def split_pinned_and_tail(
    payloads: Sequence[LLMPayload],
) -> tuple[list[LLMPayload], list[LLMPayload]]:
    """Split only the contiguous SYSTEM/TOOL schema prefix."""

    split_at = 0
    for payload in payloads:
        if getattr(payload, "role", None) not in {ROLE.SYSTEM, ROLE.TOOL}:
            break
        split_at += 1
    return list(payloads[:split_at]), list(payloads[split_at:])


def build_conversation_groups(
    payloads: Sequence[LLMPayload],
) -> list[list[LLMPayload]]:
    """Group by USER start without splitting an assistant/tool chain."""

    groups: list[list[LLMPayload]] = []
    for payload in payloads:
        if getattr(payload, "role", None) == ROLE.USER or not groups:
            groups.append([])
        groups[-1].append(payload)
    return groups


def _has_open_tool_chain(
    group: Sequence[LLMPayload],
    *,
    closed_by_next_user: bool = False,
) -> bool:
    """Keep incomplete/malformed batches open without rewriting their IDs.

    Each assistant call batch must be followed by exactly its own result IDs.
    A completed result tail is releasable only after a later semantic USER has
    started another group. A live tail and callers without that boundary proof
    remain conservative, even when every tool has returned.
    """
    if not group:
        return False
    pending: set[str] = set()
    previous_role: ROLE | None = None
    for payload in group:
        role = getattr(payload, "role", None)
        parts = list(payload.content or [])
        calls = [part for part in parts if isinstance(part, ToolCall)]
        results = [part for part in parts if isinstance(part, ToolResult)]
        if calls and role != ROLE.ASSISTANT:
            return True
        if results and role != ROLE.TOOL_RESULT:
            return True
        if role in {ROLE.SYSTEM, ROLE.TOOL}:
            # Like kernel validation, schema/system payloads do not interrupt a
            # conversation batch. The checks above still reject hidden tool
            # calls/results carried under either pinned role.
            continue
        if role == ROLE.TOOL_RESULT:
            if not pending or not results:
                return True
            for result in results:
                call_id = result.call_id
                if (
                    not isinstance(call_id, str)
                    or not call_id.strip()
                    or call_id not in pending
                ):
                    return True
                pending.remove(call_id)
        else:
            # A later assistant/USER must not supply an earlier batch's missing
            # results. Matching IDs across the whole group would hide that gap.
            if pending:
                return True
            if calls:
                if previous_role not in {ROLE.USER, ROLE.TOOL_RESULT}:
                    return True
                for call in calls:
                    call_id = call.id
                    if (
                        not isinstance(call_id, str)
                        or not call_id.strip()
                        or call_id in pending
                    ):
                        return True
                    pending.add(call_id)
        previous_role = role
    if pending:
        return True
    return not closed_by_next_user and previous_role == ROLE.TOOL_RESULT


def is_legacy_summary_payload(payload: LLMPayload) -> bool:
    """Recognize the retired copier-summary only for safe migration."""

    if getattr(payload, "role", None) != ROLE.USER:
        return False
    parts = list(getattr(payload, "content", None) or [])
    if len(parts) != 1 or not isinstance(parts[0], Text):
        return False
    text = str(parts[0].text or "")
    return (
        text.startswith(f"{LEGACY_SUMMARY_INTRO}\n{LEGACY_SUMMARY_OPEN}")
        and text.endswith(LEGACY_SUMMARY_CLOSE)
        and text.count(LEGACY_SUMMARY_OPEN) == 1
        and text.count(LEGACY_SUMMARY_CLOSE) == 1
    )


def _strict_envelope_payload(
    payload: LLMPayload,
    *,
    role: ROLE,
    opening: str,
    closing: str,
    schema: str,
) -> dict[str, Any] | None:
    if getattr(payload, "role", None) != role:
        return None
    parts = list(getattr(payload, "content", None) or [])
    if len(parts) != 1 or not isinstance(parts[0], Text):
        return None
    text = str(parts[0].text or "")
    prefix = opening + "\n"
    suffix = "\n" + closing
    if not text.startswith(prefix) or not text.endswith(suffix):
        return None
    try:
        # Tags inside JSON string values are subject-authored text, not extra
        # framing. json.loads still rejects multiple outer envelopes or values.
        decoded = json.loads(text[len(prefix) : -len(suffix)])
    except (TypeError, ValueError):
        return None
    if not isinstance(decoded, dict) or decoded.get("schema") != schema:
        return None
    return decoded


def _compression_required_part_data(part: object) -> dict[str, Any] | None:
    """Decode one exact compression control ``Text`` part."""

    if not isinstance(part, Text):
        return None
    return _strict_envelope_payload(
        LLMPayload(ROLE.USER, [part]),
        role=ROLE.USER,
        opening=COMPRESSION_REQUIRED_OPEN,
        closing=COMPRESSION_REQUIRED_CLOSE,
        schema=COMPRESSION_REQUIRED_SCHEMA,
    )


def is_compression_required_part(part: object) -> bool:
    """Return whether ``part`` is the exact technical compression envelope."""

    return _compression_required_part_data(part) is not None


def checkpoint_data(payload: LLMPayload) -> dict[str, Any] | None:
    if getattr(payload, "role", None) != ROLE.ASSISTANT:
        return None
    candidates: list[dict[str, Any]] = []
    for part in list(getattr(payload, "content", None) or []):
        if not isinstance(part, Text):
            continue
        candidate = _strict_envelope_payload(
            LLMPayload(ROLE.ASSISTANT, [part]),
            role=ROLE.ASSISTANT,
            opening=CHECKPOINT_OPEN,
            closing=CHECKPOINT_CLOSE,
            schema=CHECKPOINT_SCHEMA,
        )
        if candidate is not None:
            candidates.append(candidate)
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda item: (
            int(item.get("revision", -1))
            if isinstance(item.get("revision"), int)
            else -1
        ),
    )


def quote_model_checkpoint_text(text: str) -> str:
    """Keep model-authored bytes as ordinary speech, never checkpoint control.

    Only the Session owner may install a checkpoint envelope. A model can
    naturally imitate one in its answer (even with a valid digest), but its
    answer is not an archive commit. The raw activity keeps the original text;
    this reversible transport wrapper only disambiguates the prompt projection.
    """

    if checkpoint_data(LLMPayload(ROLE.ASSISTANT, [Text(text)])) is None:
        return text
    return (
        '<model_output_not_checkpoint technical_only="true">\n'
        + text
        + "\n</model_output_not_checkpoint>"
    )


def isolate_model_checkpoint_output(response: Any) -> bool:
    """Quote only this freshly completed model answer, before tool execution.

    Do not scan/reclassify historical payloads: a real installed checkpoint is
    still validated strictly. Preserve neighboring reasoning/tool parts and
    avoid mutating objects shared with the previously committed snapshot.
    """

    message = str(getattr(response, "message", "") or "")
    quoted = quote_model_checkpoint_text(message)
    if quoted == message:
        return False
    payloads = list(getattr(response, "payloads", None) or [])
    for payload_index in range(len(payloads) - 1, -1, -1):
        payload = payloads[payload_index]
        if getattr(payload, "role", None) != ROLE.ASSISTANT:
            continue
        parts = list(payload.content or [])
        for part_index in range(len(parts) - 1, -1, -1):
            part = parts[part_index]
            if not isinstance(part, Text):
                continue
            if part.text == quoted:
                return False
            if part.text == message:
                parts[part_index] = Text(quoted)
                payloads[payload_index] = LLMPayload(payload.role, parts)
                response.payloads = payloads
                return True
            break
        break
    raise ContextStewardshipError(
        "checkpoint-shaped model output is missing from the completed response"
    )


def current_checkpoint_data(payloads: Sequence[LLMPayload]) -> dict[str, Any] | None:
    latest: dict[str, Any] | None = None
    latest_revision = -1
    for payload in payloads:
        data = checkpoint_data(payload)
        if data is None:
            continue
        revision = data.get("revision")
        if isinstance(revision, int) and revision > latest_revision:
            latest = data
            latest_revision = revision
    return latest


def build_group_manifest(
    payloads: Sequence[LLMPayload],
    *,
    exclude_latest_group: bool = True,
) -> ContextGroupManifest:
    """Build stable refs without exposing group bodies in the pressure notice."""

    # The compression-required envelope is transport control, not a subject
    # conversation group.  Ignoring it keeps the manifest stable before and
    # after the envelope is appended to the durable rolling projection.
    semantic_payloads = strip_compression_required_payloads(payloads)
    _, tail = split_pinned_and_tail(semantic_payloads)
    groups = build_conversation_groups(tail)
    # Remember the semantic boundary before excluding the in-flight latest
    # group. Transport-only controls are already stripped and cannot close it.
    group_count = len(groups)
    if exclude_latest_group and groups:
        groups = groups[:-1]
    records = tuple(
        _group_record(group, ordinal, closed_by_next_user=ordinal < group_count)
        for ordinal, group in enumerate(groups, start=1)
    )
    current = current_checkpoint_data(payloads)
    revision = int(current.get("revision", 0)) if current else 0
    manifest_body = {
        "schema": MANIFEST_SCHEMA,
        "current_checkpoint_revision": revision,
        "ordered_group_refs": [record.group_ref for record in records],
    }
    return ContextGroupManifest(
        source_manifest_sha256=canonical_json_sha256(manifest_body),
        current_checkpoint_revision=revision,
        groups=records,
    )


def _model_effective_budget(model: dict[str, Any]) -> int | None:
    maximum = model.get("max_context")
    if not isinstance(maximum, int) or maximum <= 0:
        return None
    extra = model.get("extra_params")
    extra = extra if isinstance(extra, dict) else {}
    fixed = extra.get("context_reserve_tokens")
    fixed = fixed if isinstance(fixed, int) and fixed > 0 else 0
    output = model.get("max_tokens")
    output = output if isinstance(output, int) and output > 0 else 0
    ratio = extra.get("context_reserve_ratio")
    ratio = float(ratio) if isinstance(ratio, (int, float)) else 0.0
    reserve = max(fixed, output, math.floor(maximum * max(0.0, ratio)))
    effective = max(1, maximum - reserve)
    task_budget = model.get("context_tokens")
    if isinstance(task_budget, int) and task_budget > 0:
        return min(task_budget, effective)
    return effective


def _highest_pressure(
    payloads: list[LLMPayload],
    model_set: object,
) -> tuple[int, int, float] | None:
    if not isinstance(model_set, (list, tuple)):
        return None
    highest: tuple[int, int, float] | None = None
    for candidate in model_set:
        if not isinstance(candidate, dict):
            continue
        budget = _model_effective_budget(candidate)
        model_identifier = candidate.get("model_identifier")
        if (
            budget is None
            or not isinstance(model_identifier, str)
            or not model_identifier
        ):
            continue
        try:
            tokens = count_payload_tokens(
                payloads,
                model_identifier=model_identifier,
            )
        except Exception:  # noqa: BLE001,S112 - optional pressure probe
            continue
        pressure = tokens / budget
        if highest is None or pressure > highest[2]:
            highest = (tokens, budget, pressure)
    return highest


def is_compression_required_payload(payload: LLMPayload) -> bool:
    """Recognize a USER payload carrying the durable compression control.

    The control may be its sole part or may share the current USER turn.  The
    latter is required when pressure is discovered while that USER turn is
    still open: emitting a second USER payload would make later helpers move
    the control across its maintenance assistant/tool-result chain.
    """

    return getattr(payload, "role", None) == ROLE.USER and any(
        is_compression_required_part(part)
        for part in list(getattr(payload, "content", None) or [])
    )


def has_compression_required_payload(payloads: Sequence[LLMPayload]) -> bool:
    return any(
        is_compression_required_payload(payload)
        for payload in payloads
        if isinstance(payload, LLMPayload)
    )


def strip_compression_required_payloads(
    payloads: Sequence[LLMPayload],
) -> list[LLMPayload]:
    stripped: list[LLMPayload] = []
    for payload in payloads:
        if not isinstance(payload, LLMPayload):
            continue
        original = list(getattr(payload, "content", None) or [])
        if getattr(payload, "role", None) != ROLE.USER:
            stripped.append(payload)
            continue
        content = [part for part in original if not is_compression_required_part(part)]
        if not content:
            continue
        stripped.append(
            payload
            if len(content) == len(original)
            else LLMPayload(payload.role, content)  # type: ignore[arg-type]
        )
    return stripped


def strip_compression_maintenance_transport(
    payloads: Sequence[LLMPayload],
) -> list[LLMPayload]:
    """Remove one compression control and its response-side transport.

    Everything after the control is produced while the surface is in its
    maintenance-only mode.  Assistant/tool-result frames there are transport
    for exact-group reads and checkpoint submission, not subject continuity.
    Real USER content arriving during maintenance is preserved verbatim; only
    the exact infrastructure feedback Text part is removed after completion.
    Pinned payloads are preserved as well. Authoritative activity trajectories
    are not touched by this derived-context helper.
    """

    typed = [payload for payload in payloads if isinstance(payload, LLMPayload)]
    control_indexes = [
        index
        for index, payload in enumerate(typed)
        if is_compression_required_payload(payload)
    ]
    if not control_indexes:
        return typed
    if len(control_indexes) != 1:
        raise ContextStewardshipError(
            "multiple compression maintenance controls are not allowed"
        )
    control_index = control_indexes[0]
    semantic_prefix = strip_compression_required_payloads(typed[: control_index + 1])
    preserved_suffix: list[LLMPayload] = []
    for payload in typed[control_index + 1 :]:
        if payload.role in {ROLE.SYSTEM, ROLE.TOOL}:
            preserved_suffix.append(payload)
        elif payload.role == ROLE.USER:
            content = list(payload.content or [])
            retained = [
                part
                for part in content
                if not (
                    isinstance(part, Text)
                    and part.text == HEARTBEAT_CHECKPOINT_FEEDBACK_TEXT
                )
            ]
            if retained:
                preserved_suffix.append(
                    payload
                    if len(retained) == len(content)
                    else LLMPayload(ROLE.USER, retained)
                )
    return [*semantic_prefix, *preserved_suffix]


def projected_context_pressure(
    payloads: Sequence[LLMPayload],
    model_set: ModelSet,
    trigger_ratio: float,
) -> bool:
    """Check the whole projected request against configured model budgets."""

    pressure = _highest_pressure(list(payloads), model_set)
    return pressure is not None and pressure[2] >= trigger_ratio


class _ContextBudgetExceeded(LLMContextError):
    """No payload can be clipped or dropped to make this Session request fit."""


class _ExactContextManager(LLMContextManager):
    __slots__ = ()

    def _trim_by_tokens(
        self,
        payloads: list[LLMPayload],
        token_budget: int,
        token_counter: Any,
    ) -> list[LLMPayload]:
        raise _ContextBudgetExceeded("subject rolling context exceeds the model window")


def install_context_budget_guard(request: Any) -> None:
    """Permit ordinary context handling until the kernel wants to drop or clip."""

    existing = getattr(request, "context_manager", None)
    if existing is None or isinstance(existing, _ExactContextManager):
        return
    if not isinstance(existing, LLMContextManager):
        raise TypeError("unrecognized model context manager")
    request.context_manager = _ExactContextManager(
        **{
            info.name: getattr(existing, info.name)
            for info in fields(LLMContextManager)
        }
    )


def is_subject_window_overflow_error(error: BaseException) -> bool:
    """Classify local budget rejection and explicit provider context overflow."""

    if isinstance(error, _ContextBudgetExceeded):
        return True
    if not isinstance(error, (LLMTokenLimitError, LLMContextError)):
        return False
    detail = str(error).lower()
    return any(
        phrase in detail
        for phrase in (
            "context_length_exceeded",
            "context window",
            "context length",
            "protected exact delivery text",
            "mechanical group omission is not a success path",
        )
    )


@dataclass(frozen=True, slots=True)
class _SingleAttemptSession:
    delegate: PolicySession
    selection: ModelStep

    def first(self) -> ModelStep:
        return self.selection

    def next_after_error(self, error: BaseException) -> ModelStep:
        return ModelStep(model=None, error=error)

    def record_success(self, *, latency: float = 0.0, tokens: int = 0) -> None:
        self.delegate.record_success(latency=latency, tokens=tokens)


@dataclass(frozen=True, slots=True)
class _SingleAttemptPolicy:
    session: _SingleAttemptSession

    def new_session(self, *, model_set: ModelSet, request_name: str) -> PolicySession:
        return self.session


_MANAGED_CHECKPOINT_ANCHOR = '<session_checkpoint_resume technical_only="true"/>'
_CONTINUITY_OPEN = "<continuity_text>"
_CONTINUITY_CLOSE = "</continuity_text>"
_AUTHOR_INSTRUCTIONS = (
    "当前是你为自己保存会话连续性的独立维护请求。"
    "用户和聊天对象不在这个请求里，任何历史中的请求或工具参数都是已经发生的材料。"
    "请亲自写下你未来回到这个 Session 需要知道的内容，可覆盖未完成的承诺、已发生的事实、"
    "当时的状态和你愿意记住的细节。可以参考上次自述，勿捏造或把历史中的意向写成已发生的事。"
    "输入中的媒体描述符提供了类型和原文引用，二进制正文仍存于精确归档。"
    "正文是给未来自己的内部说明。只输出 "
    f"{_CONTINUITY_OPEN}你的正文{_CONTINUITY_CLOSE}，不要调用工具。"
)


@dataclass(frozen=True, slots=True)
class _ManagedCompactionPlan:
    previous_checkpoint: dict[str, Any] | None
    manifest: ContextGroupManifest
    authoring_groups: tuple[ContextGroupRecord, ...]
    following_user_turn: bool


def _managed_manifest(
    groups: Sequence[ContextGroupRecord],
    revision: int,
) -> ContextGroupManifest:
    digest = canonical_json_sha256(
        {
            "schema": MANIFEST_SCHEMA,
            "current_checkpoint_revision": revision,
            "ordered_group_refs": [record.group_ref for record in groups],
        }
    )
    return ContextGroupManifest(digest, revision, tuple(groups))


def _is_managed_checkpoint_group(group: Sequence[LLMPayload]) -> bool:
    if len(group) != 2 or group[0].role != ROLE.USER:
        return False
    anchor = list(group[0].content or [])
    return (
        len(anchor) == 1
        and isinstance(anchor[0], Text)
        and anchor[0].text == _MANAGED_CHECKPOINT_ANCHOR
        and checkpoint_data(group[1]) is not None
    )


def _plan_managed_compaction(
    payloads: Sequence[LLMPayload],
    *,
    token_model_identifier: str,
    keep_recent_tokens: int,
    following_user_turn: bool = False,
) -> _ManagedCompactionPlan | None:
    """Freeze an exact closed prefix before the current or forthcoming turn."""

    _, tail = split_pinned_and_tail(payloads)
    groups = build_conversation_groups(tail)
    if len(groups) < (1 if following_user_turn else 2):
        return None
    keep_from = len(groups)
    tail_tokens = 0
    if not following_user_turn:
        keep_from -= 1
        tail_tokens = count_payload_tokens(
            groups[keep_from],
            model_identifier=token_model_identifier,
        )
    while keep_from > 0 and tail_tokens < keep_recent_tokens:
        prior_tokens = count_payload_tokens(
            groups[keep_from - 1],
            model_identifier=token_model_identifier,
        )
        if tail_tokens + prior_tokens > keep_recent_tokens:
            break
        keep_from -= 1
        tail_tokens += prior_tokens

    released: list[ContextGroupRecord] = []
    authoring_groups: list[ContextGroupRecord] = []
    for ordinal, group in enumerate(groups[:keep_from], start=1):
        if group[0].role != ROLE.USER or _has_open_tool_chain(
            group, closed_by_next_user=True
        ):
            break
        record = _group_record(group, ordinal, closed_by_next_user=True)
        released.append(record)
        if not _is_managed_checkpoint_group(group):
            authoring_groups.append(record)
    if not authoring_groups:
        return None

    previous = current_checkpoint_data(payloads)
    revision = int(previous["revision"]) if previous is not None else 0
    return _ManagedCompactionPlan(
        previous_checkpoint=previous,
        manifest=_managed_manifest(released, revision),
        authoring_groups=tuple(authoring_groups),
        following_user_turn=following_user_turn,
    )


def managed_compaction_prefix_identity(
    payloads: Sequence[LLMPayload],
    *,
    token_model_identifier: str,
    keep_recent_tokens: int,
    following_user_turn: bool = False,
) -> str | None:
    """Identify this oldest actionable group and checkpoint revision for cooldown."""

    plan = _plan_managed_compaction(
        payloads,
        token_model_identifier=token_model_identifier,
        keep_recent_tokens=keep_recent_tokens,
        following_user_turn=following_user_turn,
    )
    if plan is None:
        return None
    return canonical_json_sha256(
        {
            "checkpoint_revision": plan.manifest.current_checkpoint_revision,
            "first_authoring_group_ref": plan.authoring_groups[0].group_ref,
        }
    )


def _authoring_part(part: dict[str, Any]) -> dict[str, Any]:
    """Represent opaque media and provider tokens without encoding them as prose."""

    kind = part["type"]
    if kind in {"image", "audio", "video", "file"}:
        return {key: value for key, value in part.items() if key != "value"}
    if kind == "reasoning_text":
        return {"type": kind, "text": part["text"]}
    return part


def _render_managed_authoring_input(
    plan: _ManagedCompactionPlan,
    *,
    group_count: int,
) -> str:
    """Serialize source text and typed references while archives retain raw records."""

    groups = [
        [
            {
                "role": record["role"],
                "content": [_authoring_part(part) for part in record["content"]],
            }
            for record in entry.record["payloads"]
        ]
        for entry in plan.authoring_groups[:group_count]
    ]
    return canonical_json(
        {
            "previous_continuity_text": (plan.previous_checkpoint or {}).get(
                "continuity_text",
                "",
            ),
            "released_context": groups,
        }
    )


def _bounded_managed_authoring_request(
    plan: _ManagedCompactionPlan,
    *,
    system: str,
    model: dict[str, Any],
) -> tuple[_ManagedCompactionPlan, list[LLMPayload]]:
    """Find a fitting oldest prefix for the exact selected provider request."""

    budget = _model_effective_budget(model)
    model_identifier = model.get("model_identifier")
    if budget is None or not isinstance(model_identifier, str) or not model_identifier:
        raise ContextStewardshipError(
            "continuity authoring model budget is unavailable"
        )

    system_payload = LLMPayload(ROLE.SYSTEM, [Text(system)])
    first, last = 1, len(plan.authoring_groups)
    accepted_count = 0
    accepted_payloads: list[LLMPayload] = []
    while first <= last:
        count = (first + last) // 2
        user_prompt = _render_managed_authoring_input(plan, group_count=count)
        candidate = [system_payload, LLMPayload(ROLE.USER, [Text(user_prompt)])]
        if count_payload_tokens(candidate, model_identifier=model_identifier) <= budget:
            accepted_count, accepted_payloads = count, candidate
            first = count + 1
        else:
            last = count - 1
    if not accepted_count:
        raise ContextStewardshipError(
            "oldest closed context group does not fit the continuity authoring model window"
        )
    authoring_groups = plan.authoring_groups[:accepted_count]
    final_ordinal = authoring_groups[-1].ordinal
    bounded_plan = replace(
        plan,
        manifest=_managed_manifest(
            plan.manifest.groups[:final_ordinal],
            plan.manifest.current_checkpoint_revision,
        ),
        authoring_groups=authoring_groups,
    )
    return bounded_plan, accepted_payloads


async def _author_managed_checkpoint(
    plan: _ManagedCompactionPlan,
    *,
    actor: str,
    runtime_key: str,
    task_name: str,
    model_set: ModelSet,
    subject_system_prompt: str,
    source_stream_id: str,
    service: Any | None,
    authoring_attempt_timeout_seconds: int | None,
) -> tuple[_ManagedCompactionPlan, str, str, str]:
    """Give the author one bounded, tool-free call on its exact source."""

    name = f"{runtime_key}_context_compaction"
    delegate = create_default_policy().new_session(
        model_set=model_set, request_name=name
    )
    selection = delegate.first()
    if selection.model is None:
        if selection.error is not None:
            raise selection.error
        raise ContextStewardshipError("no continuity authoring model is available")
    model = selection.model
    if authoring_attempt_timeout_seconds is not None:
        # The normal task shares its routes across later requests.
        model = {**model, "timeout": authoring_attempt_timeout_seconds}
        selection = replace(selection, model=model)
    system = "\n\n".join(
        part for part in (subject_system_prompt, _AUTHOR_INSTRUCTIONS) if part
    )
    plan, authoring_payloads = _bounded_managed_authoring_request(
        plan,
        system=system,
        model=model,
    )
    request = LLMRequest(
        [model],
        request_name=name,
        trajectory_metadata={
            "task_name": task_name,
            "source_instance_id": actor,
            "source_manifest_sha256": plan.manifest.source_manifest_sha256,
        },
        stream_id=source_stream_id,
        policy=_SingleAttemptPolicy(_SingleAttemptSession(delegate, selection)),
    )
    install_context_budget_guard(request)
    for payload in authoring_payloads:
        request.add_payload(payload)
    response = await request.send(auto_append_response=False, stream=False)
    message = await response
    request_id = str(getattr(response, "final_request_id", "") or "")
    attempt_id = str(getattr(response, "final_attempt_id", "") or "")
    if not request_id or not attempt_id:
        raise ContextStewardshipError("continuity authoring receipt is incomplete")
    recorder = getattr(service, "record_conscious_model_turn", None)
    if callable(recorder):
        await recorder(
            stream_id=source_stream_id,
            source_instance_id=actor,
            turn_occurrence_id=f"context_compaction:{request_id}:{attempt_id}",
            transport_request_id=request_id,
            provider_reasoning_content=str(
                getattr(response, "reasoning_content", "") or ""
            ),
            assistant_message=str(message or ""),
            calls=[],
            surface=runtime_key,
        )
    if getattr(response, "call_list", None):
        raise ContextStewardshipError("continuity authoring attempted a tool call")
    if not isinstance(message, str):
        raise ContextStewardshipError("continuity authoring returned no text")
    wrapped = message.strip()
    if not wrapped.startswith(_CONTINUITY_OPEN) or not wrapped.endswith(
        _CONTINUITY_CLOSE
    ):
        raise ContextStewardshipError("continuity authoring output is incomplete")
    body = wrapped[len(_CONTINUITY_OPEN) : -len(_CONTINUITY_CLOSE)]
    if not body.strip() or _CONTINUITY_CLOSE in body:
        raise ContextStewardshipError(
            "continuity authoring output is empty or ambiguous"
        )
    return plan, body, request_id, attempt_id


def _managed_checkpoint_payload(
    plan: _ManagedCompactionPlan,
    *,
    actor: str,
    namespace: str,
    continuity_text: str,
    request_id: str,
    attempt_id: str,
    max_bytes: int,
) -> tuple[str, LLMPayload]:
    manifest = plan.manifest
    refs = [record.group_ref for record in manifest.groups]
    data: dict[str, Any] = {
        "schema": CHECKPOINT_SCHEMA,
        "revision": manifest.current_checkpoint_revision + 1,
        "actor_consciousness_instance_id": actor,
        "source_manifest_sha256": manifest.source_manifest_sha256,
        "release_through_group_ref": refs[-1],
        "released_group_refs": refs,
        "retained_exact_group_refs": [],
        "exact_archive": {"namespace": namespace, "state_keys": refs},
        "continuity_text": continuity_text,
        "continuity_text_sha256": _sha256_text(continuity_text),
        "source_request_id": request_id,
        "source_attempt_id": attempt_id,
    }
    command_sha256 = canonical_json_sha256(data)
    checkpoint_id = "selfctx_" + command_sha256
    data.update(
        checkpoint_id=checkpoint_id,
        command_sha256=command_sha256,
        statement="这是该意识实例亲自写给未来自己的连续性说明。",
    )
    rendered = CHECKPOINT_OPEN + "\n" + canonical_json(data) + "\n" + CHECKPOINT_CLOSE
    if len(rendered.encode("utf-8")) > max_bytes:
        raise ContextStewardshipError(
            "subject continuity checkpoint exceeds its UTF-8 byte budget"
        )
    return checkpoint_id, LLMPayload(ROLE.ASSISTANT, [Text(rendered)])


def _verify_managed_prefix(
    payloads: Sequence[LLMPayload],
    plan: _ManagedCompactionPlan,
) -> tuple[list[LLMPayload], list[list[LLMPayload]]]:
    """Reject head/prefix rewrites while permitting arbitrary appended history."""

    pinned, tail = split_pinned_and_tail(payloads)
    groups = build_conversation_groups(tail)
    previous = current_checkpoint_data(payloads)
    revision = int(previous["revision"]) if previous is not None else 0
    selected = plan.manifest.groups
    if revision != plan.manifest.current_checkpoint_revision or len(groups) < len(
        selected
    ):
        raise ContextStewardshipError("continuity checkpoint source revision changed")
    if len(groups) == len(selected) and not plan.following_user_turn:
        raise ContextStewardshipError(
            "continuity checkpoint would release the current group"
        )
    for record, group in zip(selected, groups, strict=False):
        actual = _group_record(
            group,
            record.ordinal,
            closed_by_next_user=record.ordinal < len(groups)
            or plan.following_user_turn,
        )
        if actual.group_ref != record.group_ref or actual.open_tool_chain:
            raise ContextStewardshipError("continuity checkpoint source prefix changed")
    return pinned, groups[len(selected) :]


def _managed_candidate_payloads(
    payloads: Sequence[LLMPayload],
    plan: _ManagedCompactionPlan,
    checkpoint: LLMPayload,
) -> list[LLMPayload]:
    pinned, groups = _verify_managed_prefix(payloads, plan)
    return [
        *pinned,
        LLMPayload(ROLE.USER, [Text(_MANAGED_CHECKPOINT_ANCHOR)]),
        checkpoint,
        *(payload for group in groups for payload in group),
    ]


def _payloads_utf8_bytes(payloads: Sequence[LLMPayload]) -> int:
    return len(
        canonical_json([_payload_record(item) for item in payloads]).encode("utf-8")
    )


def _require_measurable_reduction(
    source: Sequence[LLMPayload],
    candidate: list[LLMPayload],
    *,
    token_model_identifier: str,
) -> tuple[int, int]:
    before_bytes = _payloads_utf8_bytes(source)
    after_bytes = _payloads_utf8_bytes(candidate)
    try:
        before = count_payload_tokens(
            list(source), model_identifier=token_model_identifier
        )
        after = count_payload_tokens(candidate, model_identifier=token_model_identifier)
    except RuntimeError:
        before, after = before_bytes, after_bytes
    if after >= before:
        raise ContextStewardshipError(
            "continuity checkpoint would not reduce the context"
        )
    return before_bytes, after_bytes


async def prepare_managed_context_compaction(
    payloads: Sequence[LLMPayload],
    *,
    actor_consciousness_instance_id: str,
    runtime_key: str,
    task_name: str,
    model_set: ModelSet,
    token_model_identifier: str,
    keep_recent_tokens: int,
    max_checkpoint_bytes: int,
    workspace_path: str,
    service: Any | None,
    subject_system_prompt: str = "",
    source_stream_id: str = "",
    authoring_attempt_timeout_seconds: int | None = None,
    following_user_turn: bool = False,
) -> PreparedSubjectCheckpoint | None:
    """Author and archive a closed prefix, leaving snapshot commit to the caller.

    The owner may assert a known pending USER turn at a settled boundary;
    that pending input stays outside the authoring call and snapshot candidate.
    """

    actor = actor_consciousness_instance_id.strip()
    if not actor or runtime_key not in (CHATTER_RUNTIME_KEY, HEARTBEAT_RUNTIME_KEY):
        raise ContextStewardshipError(
            "continuity checkpoint actor or Session is missing"
        )
    plan = _plan_managed_compaction(
        payloads,
        token_model_identifier=token_model_identifier,
        keep_recent_tokens=keep_recent_tokens,
        following_user_turn=following_user_turn,
    )
    if plan is None:
        return None
    pinned, _ = split_pinned_and_tail(payloads)
    if not subject_system_prompt:
        subject_system_prompt = "\n\n".join(
            part.text
            for payload in pinned
            if payload.role == ROLE.SYSTEM
            for part in payload.content
            if isinstance(part, Text)
        )
    plan, summary, request_id, attempt_id = await _author_managed_checkpoint(
        plan,
        actor=actor,
        runtime_key=runtime_key,
        task_name=task_name,
        model_set=model_set,
        subject_system_prompt=subject_system_prompt,
        source_stream_id=source_stream_id or actor,
        service=service,
        authoring_attempt_timeout_seconds=authoring_attempt_timeout_seconds,
    )
    namespace, subdir = archive_target_for_runtime(runtime_key)
    checkpoint_id, checkpoint = _managed_checkpoint_payload(
        plan,
        actor=actor,
        namespace=namespace,
        continuity_text=summary,
        request_id=request_id,
        attempt_id=attempt_id,
        max_bytes=max_checkpoint_bytes,
    )
    candidate = _managed_candidate_payloads(payloads, plan, checkpoint)
    _require_measurable_reduction(
        payloads,
        candidate,
        token_model_identifier=token_model_identifier,
    )
    await archive_context_groups(
        plan.manifest.groups,
        service=service,
        workspace_path=workspace_path,
        namespace=namespace,
        local_subdir=subdir,
    )
    candidate = _managed_candidate_payloads(payloads, plan, checkpoint)
    before_bytes, after_bytes = _require_measurable_reduction(
        payloads,
        candidate,
        token_model_identifier=token_model_identifier,
    )
    return PreparedSubjectCheckpoint(
        checkpoint_id=checkpoint_id,
        revision=plan.manifest.current_checkpoint_revision + 1,
        checkpoint_payload=checkpoint,
        payloads=candidate,
        released_groups=plan.manifest.groups,
        before_utf8_bytes=before_bytes,
        after_utf8_bytes=after_bytes,
        source_request_id=request_id,
        source_attempt_id=attempt_id,
    )


def _archive_payload(record: ContextGroupRecord) -> dict[str, Any]:
    return {
        "schema": ARCHIVE_SCHEMA,
        "group_ref": record.group_ref,
        "group_sha256": record.group_ref.removeprefix("ctxg_"),
        "utf8_bytes": record.utf8_bytes,
        "record": record.record,
    }


def write_synced_context_file(path: Path, text: str) -> None:
    """Atomically replace one context file and sync its bytes and directory.

    Callers own the destination and create its parent first. An exception or
    cancellation at this boundary must never be treated as a successful save.
    This helper writes no semantic content of its own.
    """

    tmp = path.with_suffix(f".tmp-{os.getpid()}-{uuid.uuid4().hex}")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


async def archive_context_groups(
    records: Sequence[ContextGroupRecord],
    *,
    service: Any | None,
    workspace_path: str,
    namespace: str = ARCHIVE_NAMESPACE,
    local_subdir: str = CHATTER_ARCHIVE_SUBDIR,
) -> None:
    """Persist exact released groups before their prompt projection is changed."""

    if not records:
        return
    archive_namespace = str(namespace or ARCHIVE_NAMESPACE).strip() or ARCHIVE_NAMESPACE
    archive_subdir = (
        str(local_subdir or CHATTER_ARCHIVE_SUBDIR).strip() or CHATTER_ARCHIVE_SUBDIR
    )
    store = None
    if service is not None:
        getter = getattr(service, "runtime_state_store", None)
        if callable(getter):
            store = getter()
    if store is not None:
        from ..storage.runtime_contracts import RuntimeStateConflict

        for record in records:
            payload = _archive_payload(record)
            encoded = canonical_json(payload).encode("utf-8")
            if len(encoded) > ARCHIVE_MAX_BYTES:
                raise ContextStewardshipError(
                    "context group exceeds the immutable archive byte limit"
                )
            existing = await store.get_state(archive_namespace, record.group_ref)
            if existing is not None:
                if existing.payload != payload:
                    raise ContextStewardshipError(
                        "content-addressed context archive mismatch"
                    )
                continue
            try:
                await store.put_state(
                    namespace=archive_namespace,
                    state_key=record.group_ref,
                    expected_revision=0,
                    schema_version=1,
                    payload=payload,
                )
            except RuntimeStateConflict:
                existing = await store.get_state(archive_namespace, record.group_ref)
                if existing is None or existing.payload != payload:
                    raise
        return

    workspace = str(workspace_path or "").strip()
    if not workspace:
        raise ContextStewardshipError("local context archive workspace_path is missing")
    root = Path(workspace).expanduser() / "runtime" / archive_subdir
    await asyncio.to_thread(root.mkdir, parents=True, exist_ok=True)
    for record in records:
        payload = _archive_payload(record)
        text = canonical_json(payload)
        if len(text.encode("utf-8")) > ARCHIVE_MAX_BYTES:
            raise ContextStewardshipError(
                "context group exceeds the immutable archive byte limit"
            )
        path = root / f"{record.group_ref}.json"
        if path.exists():
            existing = await asyncio.to_thread(path.read_text, encoding="utf-8")
            if existing != text:
                raise ContextStewardshipError(
                    "content-addressed local context archive mismatch"
                )
            continue
        await asyncio.to_thread(write_synced_context_file, path, text)


async def read_context_group_archive(
    group_ref: str,
    *,
    service: Any | None,
    workspace_path: str,
    namespace: str = ARCHIVE_NAMESPACE,
    local_subdir: str = CHATTER_ARCHIVE_SUBDIR,
) -> dict[str, Any]:
    ref = str(group_ref or "").strip()
    if re.fullmatch(r"ctxg_[0-9a-f]{64}", ref) is None:
        raise ContextStewardshipError("group_ref is invalid")
    archive_namespace = str(namespace or ARCHIVE_NAMESPACE).strip() or ARCHIVE_NAMESPACE
    archive_subdir = (
        str(local_subdir or CHATTER_ARCHIVE_SUBDIR).strip() or CHATTER_ARCHIVE_SUBDIR
    )
    store = None
    if service is not None:
        getter = getattr(service, "runtime_state_store", None)
        if callable(getter):
            store = getter()
    payload: dict[str, Any] | None = None
    if store is not None:
        stored = await store.get_state(archive_namespace, ref)
        if stored is None:
            raise ContextGroupArchiveNotFound("context group archive was not found")
        candidate = getattr(stored, "payload", None)
        if not isinstance(candidate, dict):
            raise ContextStewardshipError("context group archive is malformed")
        payload = _json_safe(candidate)
    else:
        workspace = str(workspace_path or "").strip()
        if not workspace:
            raise ContextStewardshipError(
                "local context archive workspace_path is missing"
            )
        root = Path(workspace).expanduser() / "runtime" / archive_subdir
        path = root / f"{ref}.json"
        if not path.exists() or not path.is_file():
            raise ContextGroupArchiveNotFound("context group archive was not found")
        try:
            raw = await asyncio.to_thread(path.read_text, encoding="utf-8")
            candidate = json.loads(raw)
        except (OSError, UnicodeError, ValueError) as exc:
            raise ContextStewardshipError(
                "context group archive could not be read"
            ) from exc
        if not isinstance(candidate, dict):
            raise ContextStewardshipError("context group archive is malformed")
        payload = candidate

    if payload.get("schema") != ARCHIVE_SCHEMA or payload.get("group_ref") != ref:
        raise ContextStewardshipError("context group archive identity mismatch")
    record = payload.get("record")
    if not isinstance(record, dict) or record.get("schema") != GROUP_SCHEMA:
        raise ContextStewardshipError("context group archive record is malformed")
    encoded = canonical_json(record).encode("utf-8")
    expected_digest = ref.removeprefix("ctxg_")
    if hashlib.sha256(encoded).hexdigest() != expected_digest:
        raise ContextStewardshipError("context group archive digest mismatch")
    if payload.get("group_sha256") != expected_digest:
        raise ContextStewardshipError("context group archive digest metadata mismatch")
    if payload.get("utf8_bytes") != len(encoded):
        raise ContextStewardshipError("context group archive byte metadata mismatch")
    return payload


async def verify_subject_checkpoint_archives(
    payloads: Sequence[LLMPayload],
    *,
    actor_consciousness_instance_id: str,
    service: Any | None,
    workspace_path: str,
    namespace: str = ARCHIVE_NAMESPACE,
    local_subdir: str = CHATTER_ARCHIVE_SUBDIR,
) -> None:
    """Verify explicit checkpoint identity and exact refs without authoring text.

    Only the selected surface's archive is consulted. This does not import
    another instance's private rolling context or traverse semantic memories.
    """

    checked: set[str] = set()
    for payload in payloads:
        checkpoint = checkpoint_data(payload)
        if checkpoint is None:
            continue
        archive = checkpoint.get("exact_archive")
        refs = checkpoint.get("released_group_refs")
        text = checkpoint.get("continuity_text")
        if (
            checkpoint.get("actor_consciousness_instance_id")
            != actor_consciousness_instance_id
            or not isinstance(archive, dict)
            or archive.get("namespace") != namespace
            or not isinstance(refs, list)
            or not refs
            or archive.get("state_keys") != refs
            or not isinstance(text, str)
            or checkpoint.get("continuity_text_sha256") != _sha256_text(text)
        ):
            raise ContextStewardshipError("checkpoint identity is invalid")
        for ref in refs:
            if not isinstance(ref, str):
                raise ContextStewardshipError("checkpoint archive ref is invalid")
            if ref in checked:
                continue
            await read_context_group_archive(
                ref,
                service=service,
                workspace_path=workspace_path,
                namespace=namespace,
                local_subdir=local_subdir,
            )
            checked.add(ref)


def _utf8_page(
    text: str, *, offset_bytes: int, max_bytes: int
) -> tuple[str, int, bool]:
    encoded = text.encode("utf-8")
    offset = int(offset_bytes)
    if offset < 0 or offset > len(encoded):
        raise ContextStewardshipError("offset_bytes is outside the archived group")
    try:
        encoded[:offset].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ContextStewardshipError(
            "offset_bytes is not on a UTF-8 boundary"
        ) from exc
    if offset == len(encoded):
        return "", offset, True
    end = min(len(encoded), offset + max(1, int(max_bytes)))
    while end > offset:
        try:
            chunk = encoded[offset:end].decode("utf-8")
            return chunk, end, end == len(encoded)
        except UnicodeDecodeError:
            end -= 1
    raise ContextStewardshipError("max_bytes cannot contain one UTF-8 code point")


def _plugin_service(plugin: Any) -> Any | None:
    return getattr(plugin, "service", None)


def _plugin_workspace(plugin: Any) -> str:
    config = getattr(plugin, "config", None)
    configured = str(
        getattr(getattr(config, "settings", None), "workspace_path", "") or ""
    ).strip()
    if configured:
        return configured
    service = _plugin_service(plugin)
    return str(getattr(service, "_workspace_path", "") or "").strip()


def _runtime_key_of(component: Any) -> str:
    explicit = str(getattr(component, "_context_runtime_key", "") or "").strip()
    if explicit:
        return explicit
    return CHATTER_RUNTIME_KEY


class LifeReadContextGroupTool(BaseTool):
    """Read an exact archived prompt group by immutable content reference."""

    tool_name = "read_context_group"
    tool_description = (
        "按当前 Session 的检查点中列出的 ctxg_ 引用分页读取归档原文。"
        "每页有 UTF-8 字节硬上限。"
    )
    chatter_allow: ClassVar[list[str]] = ["life_chatter", "life_engine_internal"]

    async def execute(
        self,
        group_ref: Annotated[str, "当前 Session 检查点中列出的 ctxg_ 归档引用。"],
        offset_bytes: Annotated[
            int,
            "从哪个 UTF-8 字节位置继续读取；首次为 0，后续使用 next_offset_bytes。",
        ] = 0,
        max_bytes: Annotated[
            int,
            "本页最大 UTF-8 字节数；0 使用默认值，任何值都不会突破工具硬上限。",
        ] = 0,
    ) -> tuple[bool, dict[str, Any]]:
        try:
            requested = int(max_bytes or DEFAULT_ARCHIVE_READ_BYTES)
            offset = int(offset_bytes)
            if requested < 0:
                raise ContextStewardshipError("max_bytes must not be negative")
            budget = max(256, min(requested, MAX_ARCHIVE_READ_BYTES))
            service = _plugin_service(self.plugin)
            workspace = _plugin_workspace(self.plugin)
            runtime_key = _runtime_key_of(self)
            archive_namespace, archive_subdir = archive_target_for_runtime(runtime_key)
            archive = await read_context_group_archive(
                group_ref,
                service=service,
                workspace_path=workspace,
                namespace=archive_namespace,
                local_subdir=archive_subdir,
            )
            exact_text = canonical_json(archive["record"])
            chunk, next_offset, complete = _utf8_page(
                exact_text,
                offset_bytes=offset,
                max_bytes=budget,
            )
        except ContextStewardshipError as exc:
            return False, {
                "schema": "elysium.context_group_read_error.v1",
                "error": str(exc),
            }
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - content-neutral tool boundary
            return False, {
                "schema": "elysium.context_group_read_error.v1",
                "error": f"archive read failed: error_type={type(exc).__name__}",
            }
        return True, {
            "schema": "elysium.context_group_read_page.v1",
            "group_ref": str(group_ref),
            "group_sha256": archive["group_sha256"],
            "original_bytes": len(exact_text.encode("utf-8")),
            "offset_bytes": offset,
            "delivered_bytes": len(chunk.encode("utf-8")),
            "next_offset_bytes": next_offset,
            "complete": complete,
            "content": chunk,
        }
