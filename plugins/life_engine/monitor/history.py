"""Bounded, read-only message history for the operator dashboard."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select

from src.core.models.sql_alchemy import ChatStreams, Messages
from src.kernel.db import get_db_session


# Preserve the existing dashboard response schema and cursor domain.
_SCHEMA = "elysium.conversation_evidence.v1"
_ALGORITHM = "keyset-utf8-v1"
_CURSOR_DOMAIN = b"elysium.conversation_evidence.cursor.v1\0"
_DEFAULT_LIMIT = 20
_MAX_LIMIT = 100
_MIN_RESULT_BYTES = 2 * 1024


class HistoryError(ValueError):
    """A content-free, caller-actionable retrieval failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class _MessageRow:
    position: int
    message_id: str
    stream_id: str
    person_id: str
    occurred_at: float
    message_type: str
    text: str
    reply_to: str
    platform: str


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _json_size(value: Any) -> int:
    return len(_canonical_json(value).encode("utf-8"))


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _encode_cursor(payload: dict[str, Any]) -> str:
    body = _canonical_json(payload).encode("utf-8")
    checksum = hashlib.sha256(_CURSOR_DOMAIN + body).digest()[:16]
    return base64.urlsafe_b64encode(body + checksum).decode("ascii").rstrip("=")


def _decode_cursor(token: str) -> dict[str, Any]:
    try:
        padded = token + "=" * (-len(token) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        body, checksum = raw[:-16], raw[-16:]
        expected = hashlib.sha256(_CURSOR_DOMAIN + body).digest()[:16]
        if len(body) == 0 or not hmac.compare_digest(checksum, expected):
            raise ValueError
        value = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HistoryError(
            "cursor_invalid", "cursor is invalid or has been modified"
        ) from exc
    if not isinstance(value, dict) or int(value.get("v", 0) or 0) != 1:
        raise HistoryError("cursor_invalid", "cursor version is not supported")
    return value


def _utf8_prefix(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, True
    if max_bytes <= 0:
        return "", False
    chunk = encoded[:max_bytes]
    while chunk:
        try:
            return chunk.decode("utf-8"), False
        except UnicodeDecodeError:
            chunk = chunk[:-1]
    return "", False


def _message_ref(row: _MessageRow) -> str:
    seed = (
        f"{row.position}\0{row.stream_id}\0{row.message_id}\0{_sha256_text(row.text)}"
    )
    return f"msg:{row.position}:{_sha256_text(seed)[:16]}"


def _iso_time(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).astimezone().isoformat()


class DashboardHistory:
    """Query local message rows without registering a model capability."""

    def __init__(self, config: Any) -> None:
        self.config = config

    async def _resolve_streams(
        self, stream_id: str, *, operation: str
    ) -> tuple[str, ...]:
        if not stream_id and operation != "search":
            raise HistoryError("stream_required", "choose a stream or enter a query")
        # Never treat a failed explicit lookup as an unrestricted search.
        if stream_id.startswith("surface:"):
            from ..initiative.reachability import load_reachable_surfaces

            matches = [
                s.stream_id
                for s in await load_reachable_surfaces()
                if s.surface_ref == stream_id and s.stream_id
            ]
            if len(matches) != 1:
                raise HistoryError("stream_not_found", "unknown conversation reference")
            stream_id = matches[0]
        statement = select(ChatStreams.stream_id).where(
            ChatStreams.platform.is_not(None),
            ChatStreams.platform != "",
            ChatStreams.stream_id != "chat_global",
        )
        if stream_id:
            statement = statement.where(ChatStreams.stream_id == stream_id)
        async with get_db_session() as session:
            result = await session.execute(statement.order_by(ChatStreams.stream_id))
            streams = tuple(
                str(v) for v in result.scalars().all() if v and v != "chat_global"
            )
        if stream_id and streams != (stream_id,):
            raise HistoryError("stream_not_found", "unknown conversation stream")
        if not streams:
            raise HistoryError(
                "stream_required", "no conversation streams are available"
            )

        from ..service import LifeEngineService

        registry = getattr(
            LifeEngineService.get_instance(), "consciousness_registry", None
        )
        if registry is None:
            raise HistoryError(
                "instance_unverified", "conversation owner is unavailable"
            )
        # The dashboard's unscoped search is limited to ordinary chat surfaces.
        permitted = tuple(
            sid
            for sid in streams
            if getattr(registry.get_for_stream(sid), "instance_id", None)
            == "chat_global"
        )
        if not permitted:
            raise HistoryError("cross_instance_denied", "no available chat surfaces")
        return permitted

    async def _frontier(self, streams: tuple[str, ...]) -> int:
        async with get_db_session() as session:
            result = await session.execute(
                select(func.max(Messages.id)).where(Messages.stream_id.in_(streams))
            )
            return int(result.scalar_one_or_none() or 0)

    async def _load_rows(
        self,
        *,
        streams: tuple[str, ...],
        frontier: int,
        before: int | None,
        limit: int,
    ) -> list[_MessageRow]:
        statement = select(
            Messages.id,
            Messages.message_id,
            Messages.stream_id,
            Messages.person_id,
            Messages.time,
            Messages.message_type,
            Messages.processed_plain_text,
            Messages.content,
            Messages.reply_to,
            Messages.platform,
        ).where(Messages.stream_id.in_(streams))
        statement = statement.where(Messages.id <= frontier)
        if before is not None:
            statement = statement.where(Messages.id < before)
        statement = statement.order_by(Messages.id.desc()).limit(limit)
        async with get_db_session() as session:
            result = await session.execute(statement)
            rows = result.all()
        output: list[_MessageRow] = []
        for raw in rows:
            item = raw._mapping
            processed = item["processed_plain_text"]
            content = item["content"]
            text = processed if isinstance(processed, str) else str(content or "")
            output.append(
                _MessageRow(
                    position=int(item["id"]),
                    message_id=str(item["message_id"] or ""),
                    stream_id=str(item["stream_id"] or ""),
                    person_id=str(item["person_id"] or ""),
                    occurred_at=float(item["time"] or 0.0),
                    message_type=str(item["message_type"] or "unknown"),
                    text=text,
                    reply_to=str(item["reply_to"] or ""),
                    platform=str(item["platform"] or ""),
                )
            )
        return output

    @staticmethod
    def _row_item(row: _MessageRow, text_budget: int) -> dict[str, Any]:
        content_bytes = len(row.text.encode("utf-8"))
        excerpt, exact = _utf8_prefix(row.text, text_budget)
        item: dict[str, Any] = {
            "message_ref": _message_ref(row),
            "position": row.position,
            "stream_id": row.stream_id,
            "message_id": row.message_id,
            "occurred_at": _iso_time(row.occurred_at),
            "actor_ref": row.person_id or None,
            "message_type": row.message_type,
            "reply_to": row.reply_to or None,
            "platform": row.platform or None,
            "content_sha256": _sha256_text(row.text),
            "content_bytes": content_bytes,
            "exact": exact,
        }
        if excerpt:
            item["text"] = excerpt
        return item

    async def search(
        self,
        *,
        query: str = "",
        stream_id: str = "",
        limit: int = _DEFAULT_LIMIT,
        cursor: str = "",
        cross_stream: bool = True,
    ) -> dict[str, Any]:
        """Keep a stable high-water mark and recheck scope on every request."""
        cfg = self.config
        if not cfg.enabled:
            raise HistoryError("disabled", "history search is disabled")
        operation = "search" if query else "page"
        stream_id = stream_id.strip()
        if not cross_stream and not stream_id:
            raise HistoryError("stream_required", "select a conversation")
        streams = await self._resolve_streams(stream_id, operation=operation)
        scope = {
            "v": 1,
            "op": operation,
            "streams_sha256": _sha256_text(_canonical_json(streams)),
            "query_sha256": _sha256_text(query),
            "regex": False,
        }
        if cursor:
            decoded = _decode_cursor(cursor)
            if any(decoded.get(key) != value for key, value in scope.items()):
                raise HistoryError("cursor_mismatch", "scope or query changed")
            frontier = decoded.get("frontier")
            before = decoded.get("before")
            if (
                type(frontier) is not int
                or type(before) is not int
                or not 1 <= before <= frontier
            ):
                raise HistoryError("cursor_invalid", "cursor positions are invalid")
        else:
            frontier, before = await self._frontier(streams), None
        limit = max(1, min(limit, cfg.tool_max_limit, _MAX_LIMIT))
        budget = max(_MIN_RESULT_BYTES, cfg.core_max_result_bytes)
        scan = min(cfg.max_scan_rows_per_stream, 2000) if query else limit
        rows = await self._load_rows(
            streams=streams, frontier=frontier, before=before, limit=scan + 1
        )
        scanned = rows[:scan]
        selected: list[int] = []
        needle = query.casefold()
        hits = 0
        for i, row in enumerate(scanned):
            if needle and needle not in row.text.casefold():
                continue
            hits += 1
            # Include neighbors only within the same conversation.
            for j in range(max(0, i - 1), min(len(scanned), i + 2)) if needle else (i,):
                if scanned[j].stream_id == row.stream_id and (
                    not selected or j > selected[-1]
                ):
                    selected.append(j)
            if hits >= limit:
                break
        consumed = selected[-1] + 1 if hits >= limit else len(scanned)
        count = min(len(selected), max(1, (budget - 1200) // 650))
        while True:
            # On a byte overflow resume at the last returned row, not the end
            # of the scan. Never skip candidates that did not fit.
            used = (
                selected[count - 1] + 1 if count < len(selected) and count else consumed
            )
            more = used < len(rows)
            token = (
                _encode_cursor(
                    {
                        **scope,
                        "frontier": frontier,
                        "before": scanned[used - 1].position,
                    }
                )
                if more and used
                else None
            )
            chosen = [scanned[i] for i in selected[:count]]
            payload = self._page(
                chosen, streams, frontier, operation, token, used, budget
            )
            if payload["delivered_bytes"] <= budget and all(
                item["exact"] or item.get("text") for item in payload["items"]
            ):
                return payload
            if count <= 1:
                raise HistoryError(
                    "budget_too_small",
                    "history page does not fit the configured byte budget",
                )
            count -= 1

    def _page(
        self,
        rows: list[_MessageRow],
        streams: tuple[str, ...],
        frontier: int,
        operation: str,
        token: str | None,
        scanned: int,
        budget: int,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": _SCHEMA,
            "algorithm_version": _ALGORITHM,
            "operation": operation,
            "task": "monitor",
            "authority": "message_store",
            "training_semantics": "external_evidence_not_persona_supervision",
            "scope": {
                "stream_ids": list(streams) if len(streams) == 1 else None,
                "stream_count": len(streams),
                "source_frontier": frontier,
            },
            "items": [self._row_item(row, 0) for row in rows],
            "continuation": token,
            "has_more": bool(token),
            "stats": {
                "scanned_count": scanned,
                "candidate_count": len(rows),
                "omitted_count": 0,
                "original_content_bytes": sum(len(r.text.encode()) for r in rows),
                "delivered_content_bytes": 0,
                "max_result_bytes": budget,
            },
        }
        allowance = min(
            2048, max(0, budget - _json_size(payload) - 256) // max(1, len(rows))
        )
        while True:
            items = [self._row_item(row, allowance) for row in rows]
            payload["items"] = items
            payload["stats"]["delivered_content_bytes"] = sum(
                len(item.get("text", "").encode()) for item in items
            )
            if _json_size(payload) + 192 <= budget or not allowance:
                break
            allowance //= 2
        digest = _sha256_text(_canonical_json(payload))
        payload["projection_sha256"] = digest
        payload["delivery_id"] = f"conversation:{digest[:24]}"
        payload["delivered_bytes"] = 0
        for _ in range(4):
            size = _json_size(payload)
            if payload["delivered_bytes"] == size:
                break
            payload["delivered_bytes"] = size
        return payload
