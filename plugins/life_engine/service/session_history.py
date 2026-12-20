"""Read the existing event ledger without scheduling or acknowledging any work."""

from __future__ import annotations

import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Lock
from typing import Any

from .event_bus import LifeEvent
from .history_links import turn_links
from .history_view import (
    DELIVERY,
    HistoryAccess,
    HistoryError,
    digest,
    pack,
    project,
    ref,
    sanitize,
)

_DATE = re.compile(r"\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d+)?(?:[zZ]|[+-]\d\d:\d\d)")
_EVENT = re.compile(r"([et]):([1-9]\d{0,17}):[0-9a-f]{16}")
_KEYS = {"view", "scope", "start", "end", "limit", "around", "open", "cursor", "query"}


def _date(value: str) -> datetime:
    if not _DATE.fullmatch(value):
        raise HistoryError("timezone_required")
    try:
        return datetime.fromisoformat(value.replace("z", "Z")).astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise HistoryError("invalid_time") from exc


def validate(args: dict[str, Any], max_items: int) -> None:
    """Reject unsupported combinations instead of silently changing the scope."""
    if args.keys() - _KEYS or any(
        not isinstance(v, str) or not v.strip() or len(v.encode()) > 2048
        for k, v in args.items()
        if k != "limit"
    ):
        raise HistoryError("invalid_arguments")
    if ("open" in args or "cursor" in args) and len(args) != 1:
        raise HistoryError("open_or_cursor_must_be_alone")
    if "around" in args and args.keys() - {"around", "view", "limit"}:
        raise HistoryError("around_accepts_only_view_and_limit")
    if args.get("view", "chat") not in {"chat", "activity"}:
        raise HistoryError("invalid_view")
    if args.get("scope") == "self" and args.get("view") == "chat":
        raise HistoryError("self_requires_activity")
    if "scope" in args and not re.fullmatch(r"self|surface:\S+", args["scope"]):
        raise HistoryError("invalid_scope")
    if "limit" in args and (
        type(args["limit"]) is not int or not 1 <= args["limit"] <= max_items
    ):
        raise HistoryError("invalid_limit")
    dates = {k: _date(args[k]) for k in ("start", "end") if k in args}
    if len(dates) == 2 and dates["start"] >= dates["end"]:
        raise HistoryError("invalid_time_range")


@dataclass(frozen=True)
class _Page:
    query: dict[str, Any]
    frontier: int
    direction: str = "earlier"
    edge: int = 0
    offset: int = 0
    checksum: str = ""


# Opaque, process-local continuations contain no transcript and grant no access.
# Durable references use immutable ledger positions plus occurrence digests.
class _Cursors:
    def __init__(self) -> None:
        self._entries: OrderedDict[str, tuple[float, str, _Page]] = OrderedDict()
        self._lock = Lock()

    def issue(self, binding: str, page: _Page) -> str:
        token = secrets.token_urlsafe(18)
        with self._lock:
            self._entries[token] = (time.monotonic() + 3600, binding, page)
            if len(self._entries) > 2048:
                self._entries.popitem(last=False)
        return token

    def lookup(self, binding: str, token: str) -> _Page:
        with self._lock:
            hit = self._entries.get(token)
        if not hit or hit[0] < time.monotonic() or hit[1] != binding:
            raise HistoryError("cursor_expired_or_scope_changed")
        return hit[2]


_CURSORS = _Cursors()


class SessionHistory:
    """One authorized lookup, isolated from model state and live inbox cursors."""

    def __init__(
        self, store: Any, access: HistoryAccess, config: Any, *, service: Any = None
    ) -> None:
        self.store = store
        self.access = access
        self.cfg = config
        self.service = service
        self.binding = access.binding

    async def read(self, **args: Any) -> dict[str, Any]:
        if not self.cfg.enabled:
            raise HistoryError("disabled")
        validate(args, self.cfg.max_items)
        if "cursor" in args:
            page = _CURSORS.lookup(self.binding, args["cursor"])
            validate(page.query, self.cfg.max_items)
        else:
            latest = await self.store.read_tail(1)
            page = _Page(args, latest[-1].sequence if latest else 0)
        if "open" in page.query:
            return await self._open(page)
        return await self._list(page)

    async def _event(self, token: str, frontier: int) -> LifeEvent:
        match = _EVENT.fullmatch(token)
        if match:
            pos = int(match[2])
            rows = await self.store.scan_window(
                after_position=pos - 1, before_position=pos + 1, limit=1
            )
            event = rows[0] if rows and ref(rows[0], match[1]) == token else None
        else:
            event = await self.store.get_by_occurrence_id(
                token.removeprefix("life-event-occurrence:")
            )
        if not event or event.sequence > frontier or not self.access.permits(event):
            raise HistoryError("reference_unavailable")
        return event

    async def _neighbors(
        self, anchor: LifeEvent, frontier: int
    ) -> tuple[list[LifeEvent], bool, bool]:
        radius = self.cfg.scan_rows // 2
        left = await self.store.scan_window(
            before_position=anchor.sequence, descending=True, limit=radius
        )
        right = await self.store.scan_window(
            after_position=anchor.sequence, before_position=frontier + 1, limit=radius
        )
        return (
            [*reversed(left), anchor, *right],
            len(left) == radius,
            len(right) == radius,
        )

    async def _list(self, page: _Page) -> dict[str, Any]:
        q = page.query
        scope = q.get("scope")
        sid = self.access.current
        if scope:
            sid = "" if scope == "self" else self.access.resolve(scope)
        view = q.get("view", "chat" if sid else "activity")
        direction = page.direction
        start = _date(q["start"]) if "start" in q else None
        end = _date(q["end"]) if "end" in q else None
        anchor = None
        if "around" in q:
            anchor = await self._event(q["around"], page.frontier)
            sid = anchor.stream_id if anchor.stream_id in self.access.routes else ""
            view = q.get("view", "chat" if self._in_chat(anchor) else "activity")
            if view == "chat" and not self._in_chat(anchor):
                raise HistoryError("chat_anchor_unavailable")
            rows, older, newer = await self._neighbors(anchor, page.frontier)
        else:
            if view == "chat" and not sid:
                raise HistoryError("select_a_surface_for_chat")
            desc = direction == "earlier"
            rows = await self.store.scan_window(
                before_position=page.edge if desc and page.edge else page.frontier + 1,
                after_position=0 if desc else page.edge,
                occurred_after=start.isoformat() if start else None,
                occurred_before=end.isoformat() if end else None,
                descending=desc,
                limit=self.cfg.scan_rows,
            )
            if desc:
                rows.reverse()
            full = len(rows) == self.cfg.scan_rows
            older = full if desc else bool(page.edge)
            newer = bool(page.edge) if desc else full
        visible = [e for e in rows if self.access.permits(e)]
        links = turn_links(visible)
        term = q.get("query", "").casefold()
        selected = []
        for e in visible:
            if sid and e.stream_id != sid:
                continue
            if view == "chat" and not self._in_chat(e):
                continue
            if end or start:
                stamp = datetime.fromisoformat(e.timestamp)
                if (end and stamp >= end) or (start and stamp < start):
                    continue
            obj = project(e, self.access, full=bool(term))
            if (
                term
                and term
                not in " ".join(
                    str(obj.get(k, "")) for k in ("text", "speaker", "tool")
                ).casefold()
            ):
                continue
            if term:
                obj = project(e, self.access)
            if e.sequence in links:
                obj["turn_ref"] = ref(e, "t")
            if (
                view == "activity"
                and e.sequence not in links
                and e.event_type in DELIVERY
            ):
                obj["turn_link"] = "unknown"
            selected.append((e.sequence, obj))
        limit = q.get("limit", self.cfg.page_size)
        if anchor:
            center = next(
                (i for i, (seq, _) in enumerate(selected) if seq == anchor.sequence),
                None,
            )
            if center is None:
                raise HistoryError("reference_unavailable")
            left = max(0, min(center - limit // 2, len(selected) - limit))
        else:
            center = None
            left = max(0, len(selected) - limit) if direction == "earlier" else 0
        right = min(len(selected), left + limit)
        out: dict[str, Any] = {"view": view, "scanned": len(rows)}
        follow = dict(q, view=view)
        if anchor:
            del follow["around"]
            follow["scope"] = self.access.routes[sid].surface_ref if sid else "self"
            out["center"] = ref(anchor)
        if sid:
            route = self.access.routes[sid]
            out["place"] = f"{route.platform} · {route.display_name[:80]}"
            out["scope"] = route.surface_ref
        else:
            out["scope"] = "self"
        # Reserve both cursor fields first. Trim the outside, never the anchor.
        out.update(earlier="x" * 24, later="x" * 24)
        while True:
            out["items"] = [item for _, item in selected[left:right]]
            if len(pack(out).encode()) <= self.cfg.max_bytes:
                break
            if right - left <= 1:
                if right > left:
                    item = out["items"][0]
                    if item.get("text"):
                        item.update(text="", truncated=True)
                        continue
                raise HistoryError("history_budget_too_small")
            if (center is None and direction == "earlier") or (
                center is not None and center - left > right - center - 1
            ):
                left += 1
            else:
                right -= 1
        for key, more, boundary in (
            (
                "earlier",
                older or left > 0,
                selected[left][0] if selected else rows[0].sequence if rows else 0,
            ),
            (
                "later",
                newer or right < len(selected),
                selected[right - 1][0]
                if selected
                else rows[-1].sequence
                if rows
                else 0,
            ),
        ):
            out[key] = (
                _CURSORS.issue(
                    self.binding, _Page(follow, page.frontier, key, boundary)
                )
                if more and boundary
                else None
            )
        return out

    @staticmethod
    def _in_chat(e: LifeEvent) -> bool:
        return DELIVERY.get(e.event_type) in {"received", "confirmed"}

    async def _open(self, page: _Page) -> dict[str, Any]:
        token = page.query["open"]
        if token.startswith("ctxg_"):
            record = await self._archive(token)
        elif token.startswith("msg:"):
            record = await self._message(token)
        else:
            event = await self._event(token, page.frontier)
            if token.startswith("t:"):
                rows, left, right = await self._neighbors(event, page.frontier)
                visible = [e for e in rows if self.access.permits(e)]
                links = turn_links(visible)
                key = links.get(event.sequence)
                if not key:
                    raise HistoryError("turn_link_unavailable")
                group = [e for e in visible if links.get(e.sequence) == key]
                record = {
                    "ref": token,
                    "kind": "turn",
                    "bounded_window": left or right,
                    "items": [project(e, self.access) for e in group],
                }
            else:
                record = project(event, self.access, full=True)
        return self._chunk(page, record)

    def _chunk(self, page: _Page, record: dict[str, Any]) -> dict[str, Any]:
        if len(pack(record).encode()) <= self.cfg.max_bytes and not page.offset:
            return record
        body = record.get("text")
        direct = isinstance(body, str) and len(body.encode()) >= self.cfg.max_bytes // 2
        raw = body if direct else pack(record)
        checksum = digest(raw)
        if page.checksum and page.checksum != checksum:
            raise HistoryError("continuation_source_changed")
        out = {
            "ref": page.query["open"],
            "format": "text" if direct else "json",
            "sha256": checksum,
            "bytes": len(raw.encode()),
            "offset": page.offset,
            "next_chunk": "x" * 24,
            "partial": True,
        }
        if direct:
            out.update({k: v for k, v in record.items() if k not in ("text", "ref")})
        low = page.offset
        high = min(len(raw), low + self.cfg.max_bytes)
        while low < high:
            mid = (low + high + 1) // 2
            out["text"] = raw[page.offset : mid]
            if len(pack(out).encode()) <= self.cfg.max_bytes:
                low = mid
            else:
                high = mid - 1
        if low == page.offset:
            raise HistoryError("history_budget_too_small")
        out["text"] = raw[page.offset : low]
        out["next_chunk"] = (
            _CURSORS.issue(
                self.binding,
                _Page(page.query, page.frontier, offset=low, checksum=checksum),
            )
            if low < len(raw)
            else None
        )
        return out

    async def _message(self, token: str) -> dict[str, Any]:
        """Resolve a legacy message-store reference with its original fingerprint."""
        from sqlalchemy import select

        from src.core.models.sql_alchemy import Messages
        from src.kernel.db import get_db_session

        match = re.fullmatch(r"msg:([1-9]\d{0,17}):[a-f0-9]{16}", token)
        if not match or self.access.session != "chatter":
            raise HistoryError("reference_unavailable")
        pos = int(match[1])
        async with get_db_session() as db:
            row = (
                await db.execute(
                    select(
                        Messages.message_id,
                        Messages.stream_id,
                        Messages.processed_plain_text,
                        Messages.content,
                        Messages.time,
                    ).where(Messages.id == pos)
                )
            ).one_or_none()
        if row is None or row.stream_id not in self.access.routes:
            raise HistoryError("reference_unavailable")
        body = (
            row.processed_plain_text
            if isinstance(row.processed_plain_text, str)
            else str(row.content or "")
        )
        seed = f"{pos}\0{row.stream_id}\0{row.message_id or ''}\0{digest(body)}"
        if token != f"msg:{pos}:{digest(seed)[:16]}":
            raise HistoryError("reference_unavailable")
        return {
            "ref": token,
            "kind": "message_store",
            "at": datetime.fromtimestamp(row.time).astimezone().isoformat(),
            "text": sanitize(body),
            "delivery": "unknown",
        }

    async def _archive(self, token: str) -> dict[str, Any]:
        """Read only the caller's own archive from a trusted internal window."""
        from ..core.context_stewardship import (
            CHATTER_RUNTIME_KEY,
            HEARTBEAT_RUNTIME_KEY,
            ContextStewardshipError,
            archive_target_for_runtime,
            read_context_group_archive,
        )

        if not self.access.internal or self.service is None:
            raise HistoryError("reference_unavailable")
        runtime = (
            HEARTBEAT_RUNTIME_KEY
            if self.access.session == "heartbeat"
            else CHATTER_RUNTIME_KEY
        )
        ns, folder = archive_target_for_runtime(runtime)
        try:
            data = await read_context_group_archive(
                token,
                service=self.service,
                workspace_path=str(self.service.workspace_directory),
                namespace=ns,
                local_subdir=folder,
            )
        except ContextStewardshipError as exc:
            raise HistoryError("archive_unavailable") from exc
        parts = []
        for item in data["record"]["payloads"]:
            if item["role"] not in {"user", "assistant", "tool_result"}:
                continue
            for part in item["content"]:
                kind = part["type"]
                if kind == "text":
                    parts.append({"role": item["role"], "text": sanitize(part["text"])})
                elif kind in {"tool_call", "tool_result"}:
                    parts.append({"kind": kind, "tool": part["name"]})
                elif kind in {"image", "video", "audio", "file"}:
                    parts.append({"kind": kind, "original": "not_loaded"})
        return {"ref": token, "kind": "archive", "filtered": True, "items": parts}
