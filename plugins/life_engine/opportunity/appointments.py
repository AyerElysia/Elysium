"""Durable appointments owned by chat_global and delivered through the Life ledger."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..service.event_bus import LifeEvent, LifeEventChannel
from ..storage.runtime_contracts import RuntimeStateConflict, RuntimeStateStorePort

APPOINTMENT_DUE_EVENT = "appointment.due"
APPOINTMENT_SOURCE = "infrastructure:appointment-scheduler"
_NAMESPACE = "life_engine.appointments"
_OWNER = "chat_global"
_MUTABLE_FIELDS = {
    "title",
    "content",
    "reason",
    "recurrence",
    "due_at",
    "daily_time",
    "timezone",
    "target",
}
_TIME_PATTERN = re.compile(r"[0-9]{2}:[0-9]{2}")
_MAX_ACTIVE = 64
# Reserve room for the 24 KB Heartbeat exact-text record envelope.
_MAX_EVENT_BODY_BYTES = 18_000
_CAS_ATTEMPTS = 6


class AppointmentRejected(ValueError):
    """A subject-facing command failed validation or named a stale revision."""


def is_appointment_event(event: LifeEvent, *, target: str | None = None) -> bool:
    return (
        event.event_type == APPOINTMENT_DUE_EVENT
        and event.source == APPOINTMENT_SOURCE
        and event.source_instance_id == APPOINTMENT_SOURCE
        and event.channel == LifeEventChannel.PROACTIVE.value
        and (target is None or event.metadata.get("target") == target)
    )


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _now(value: datetime | None = None) -> datetime:
    current = datetime.now(UTC) if value is None else value
    if current.utcoffset() is None:
        raise AppointmentRejected("时间必须包含时区偏移。")
    return current.astimezone(UTC)


def _text(value: object, label: str, max_bytes: int = 4096) -> str:
    if not isinstance(value, str):
        raise AppointmentRejected(f"{label}必须为文本。")
    text = value.strip()
    if not text or len(text.encode("utf-8")) > max_bytes:
        raise AppointmentRejected(f"{label}不能为空，最多 {max_bytes} UTF-8 字节。")
    return text


def _zone(value: object) -> ZoneInfo:
    name = _text(value, "时区", 128)
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise AppointmentRejected(
            "请提供有效的 IANA 时区，例如 Asia/Shanghai。"
        ) from exc


def _daily_at(day: date, clock: time, zone: ZoneInfo) -> datetime:
    # First fold on a repeated clock time. On skipped times, normalize forward.
    return datetime.combine(day, clock, zone).astimezone(UTC)


def _daily_clock(value: object) -> time:
    if not isinstance(value, str) or not _TIME_PATTERN.fullmatch(value):
        raise AppointmentRejected("每日预约时间必须是 HH:MM。")
    try:
        return time.fromisoformat(value)
    except ValueError as exc:
        raise AppointmentRejected("每日预约时间必须是有效的 HH:MM。") from exc


def _once_at(value: object) -> datetime:
    try:
        return _now(datetime.fromisoformat(str(value)))
    except ValueError as exc:
        raise AppointmentRejected("一次性预约时间必须包含日期和时区偏移。") from exc


def _details(
    fields: dict[str, Any], *, stream_id: str, now: datetime
) -> dict[str, Any]:
    title = _text(fields["title"], "预约标题", 512) if fields.get("title") else ""
    content = _text(fields.get("content"), "预约内容")
    reason = _text(fields.get("reason"), "预约原因")
    zone = _zone(fields.get("timezone"))
    target = fields.get("target")
    if target not in {"chatter", "heartbeat"}:
        raise AppointmentRejected("交付目标必须是 chatter 或 heartbeat。")
    if target == "chatter" and not stream_id:
        raise AppointmentRejected("主意识交付需要已核对的聊天来源。")
    recurrence = fields.get("recurrence") or "once"
    due_at = ""
    daily_time = ""
    if recurrence == "once":
        first_due = _once_at(fields.get("due_at"))
        due_at = first_due.isoformat()
    elif recurrence == "daily":
        clock = _daily_clock(fields.get("daily_time"))
        daily_time = clock.isoformat(timespec="minutes")
        day = now.astimezone(zone).date()
        first_due = _daily_at(day, clock, zone)
        if first_due <= now:
            first_due = _daily_at(day + timedelta(days=1), clock, zone)
    else:
        raise AppointmentRejected("重复方式必须是 once 或 daily。")
    return {
        "title": title,
        "content": content,
        "reason": reason,
        "target": target,
        "target_stream_id": stream_id if target == "chatter" else "",
        "recurrence": recurrence,
        "due_at": due_at,
        "daily_time": daily_time,
        "timezone": zone.key,
        "next_due_at": first_due.isoformat(),
    }


def _schedule_key(item: dict[str, Any]) -> str:
    recurrence = item["recurrence"]
    schedule = (
        item["due_at"]
        if recurrence == "once"
        else [item["daily_time"], item["timezone"]]
    )
    return _digest(
        [
            item["source_occurrence_id"],
            item["target"],
            item["target_stream_id"],
            recurrence,
            schedule,
        ]
    )


def _event_content(item: dict[str, Any], scheduled_for: str) -> str:
    return _canonical(
        {
            "title": item["title"],
            "content": item["content"],
            "reason": item["reason"],
            "scheduled_for": scheduled_for,
            "timezone": item["timezone"],
            "source_occurrence_id": item["source_occurrence_id"],
        }
    )


def _validate_event_size(item: dict[str, Any]) -> None:
    content = _event_content(item, item["next_due_at"])
    if len(content.encode("utf-8")) > _MAX_EVENT_BODY_BYTES:
        raise AppointmentRejected(
            "预约内容与原因编码后过长，无法完整送达，请缩短文本。"
        )


def _event(item: dict[str, Any]) -> LifeEvent:
    scheduled_for = item["pending_due_at"]
    due_key = scheduled_for
    if item["recurrence"] == "daily":
        zone = ZoneInfo(item["timezone"])
        due_key = (
            datetime.fromisoformat(scheduled_for).astimezone(zone).date().isoformat()
        )
    occurrence = "appointment:due:" + _digest([item["id"], item["revision"], due_key])
    stream_id = item["target_stream_id"]
    return LifeEvent(
        event_id=occurrence,
        occurrence_id=occurrence,
        sequence=0,
        timestamp=scheduled_for,
        source=APPOINTMENT_SOURCE,
        source_instance_id=APPOINTMENT_SOURCE,
        channel=LifeEventChannel.PROACTIVE.value,
        event_type=APPOINTMENT_DUE_EVENT,
        content=_event_content(item, scheduled_for),
        stream_id=stream_id,
        reply_target={"type": "chat", "id": stream_id} if stream_id else None,
        causation_id=item["source_occurrence_id"],
        metadata={
            "target": item["target"],
            "target_stream_id": stream_id,
            "appointment_id": item["id"],
            "appointment_revision": item["revision"],
        },
    )


def _matches(item: dict[str, Any] | None, event: LifeEvent) -> bool:
    return bool(
        item
        and item["status"] == "scheduled"
        and item["pending_due_at"]
        and _event(item).occurrence_id == event.occurrence_id
        and item["pending_due_at"] == event.timestamp
        and item["target"] == event.metadata.get("target")
        and item["target_stream_id"] == event.stream_id
        and item["target_stream_id"] == event.metadata.get("target_stream_id")
        and item["revision"] == event.metadata.get("appointment_revision")
    )


class AppointmentStore:
    def __init__(self, runtime_store: RuntimeStateStorePort) -> None:
        self._runtime_store = runtime_store

    async def _load(self) -> tuple[int, dict[str, Any]]:
        row = await self._runtime_store.get_state(_NAMESPACE, _OWNER)
        if row is None:
            return 0, {"items": {}, "commands": {}}
        if row.schema_version != 1:
            raise RuntimeError("UnsupportedAppointmentStateSchema")
        return row.revision, row.payload

    async def _change(
        self, change: Callable[[dict[str, Any]], tuple[Any, bool]]
    ) -> Any:
        for _ in range(_CAS_ATTEMPTS):
            revision, state = await self._load()
            result, changed = change(state)
            if not changed:
                return result
            try:
                await self._runtime_store.put_state(
                    namespace=_NAMESPACE,
                    state_key=_OWNER,
                    expected_revision=revision,
                    schema_version=1,
                    payload=state,
                )
            except RuntimeStateConflict:
                continue
            return result
        raise RuntimeStateConflict("AppointmentStateCASExhausted")

    async def list(
        self,
        *,
        appointment_id: str = "",
        offset: int = 0,
        limit: int = 10,
    ) -> dict[str, Any]:
        _, state = await self._load()
        items = state["items"]
        if appointment_id:
            item = items.get(appointment_id)
            if item is None:
                raise AppointmentRejected("找不到这项预约。")
            return {"appointment": item}
        offset = max(0, int(offset))
        limit = max(1, min(10, int(limit)))
        ordered = sorted(
            items.values(),
            key=lambda item: (
                item["status"] != "scheduled",
                item["next_due_at"] or item["created_at"],
                item["id"],
            ),
        )
        page = ordered[offset : offset + limit]
        summaries = [
            {
                key: value
                for key, value in item.items()
                if key not in {"content", "reason"}
            }
            for item in page
        ]
        return {
            "appointments": summaries,
            "next_offset": offset + limit if offset + limit < len(ordered) else None,
        }

    async def command(
        self,
        operation: str,
        *,
        decision_id: str,
        source_occurrence_id: str,
        actor: str,
        via: str,
        stream_id: str = "",
        appointment_id: str = "",
        expected_revision: int = 0,
        fields: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        if actor != _OWNER or via not in {"chatter", "heartbeat"}:
            raise PermissionError("AppointmentActorIsNotActive")
        if operation not in {"create", "update", "cancel"}:
            raise AppointmentRejected("未知预约操作。")
        current = _now(now)
        settings = dict(fields or {})
        if settings.keys() - _MUTABLE_FIELDS:
            raise AppointmentRejected("存在未知的预约字段。")
        if operation == "cancel" and settings:
            raise AppointmentRejected("取消预约时只需要 ID 和版本。")
        source = _text(source_occurrence_id, "来源事件", 255)
        decision_id = _text(decision_id, "调用标识", 255)
        if stream_id:
            stream_id = _text(stream_id, "聊天范围", 255)
        fingerprint = _digest(
            [
                operation,
                appointment_id,
                expected_revision,
                settings,
                source,
                stream_id,
                actor,
                via,
            ]
        )

        def change(state: dict[str, Any]) -> tuple[dict[str, Any], bool]:
            commands = state["commands"]
            prior = commands.get(decision_id)
            if prior is not None:
                if prior["fingerprint"] != fingerprint:
                    raise AppointmentRejected("同一次调用的预约参数发生变化。")
                return prior["result"], False

            items = state["items"]
            if operation == "create":
                item = self._create(
                    items, settings, source, stream_id, via, current, decision_id
                )
            else:
                item = self._revise(
                    items,
                    operation,
                    appointment_id,
                    expected_revision,
                    settings,
                    stream_id,
                    via,
                    current,
                )
            result = {
                "appointment_id": item["id"],
                "revision": item["revision"],
                "status": item["status"],
                "next_due_at": item["next_due_at"],
            }
            commands[decision_id] = {"fingerprint": fingerprint, "result": result}
            return result, True

        return await self._change(change)

    @staticmethod
    def _create(
        items: dict[str, Any],
        settings: dict[str, Any],
        source: str,
        stream: str,
        via: str,
        now: datetime,
        decision_id: str,
    ) -> dict[str, Any]:
        item = _details(settings, stream_id=stream, now=now)
        item["source_occurrence_id"] = source
        _validate_event_size(item)
        schedule_key = _schedule_key(item)
        for existing in items.values():
            if _schedule_key(existing) == schedule_key:
                if any(existing[key] != item[key] for key in ("content", "reason")):
                    raise AppointmentRejected(
                        "该来源已有同一时间和目标的预约，请编辑已有预约。"
                    )
                return existing
        if (
            item["recurrence"] == "once"
            and datetime.fromisoformat(item["due_at"]) <= now
        ):
            raise AppointmentRejected("一次性预约时间必须晚于当前时间。")
        if sum(item["status"] == "scheduled" for item in items.values()) >= _MAX_ACTIVE:
            raise AppointmentRejected("已达到同时有效的预约上限。")
        appointment_id = "appointment:" + _digest([schedule_key, decision_id])
        item.update(
            id=appointment_id,
            revision=1,
            status="scheduled",
            pending_due_at="",
            last_delivery=None,
            created_at=now.isoformat(),
            updated_at=now.isoformat(),
            created_by=via,
            updated_by=via,
        )
        items[appointment_id] = item
        return item

    @staticmethod
    def _revise(
        items: dict[str, Any],
        operation: str,
        appointment_id: str,
        expected_revision: int,
        settings: dict[str, Any],
        stream: str,
        via: str,
        now: datetime,
    ) -> dict[str, Any]:
        item = items.get(appointment_id)
        if item is None or item["status"] != "scheduled":
            raise AppointmentRejected("找不到仍有效的预约。")
        if item["revision"] != expected_revision:
            raise AppointmentRejected("预约版本已变更。请查看当前版本后再操作。")
        if operation == "cancel":
            item.update(status="cancelled", next_due_at="")
        else:
            if not settings:
                raise AppointmentRejected("请提供要修改的预约字段。")
            stream_id = stream or item["target_stream_id"]
            if (
                stream
                and item["target_stream_id"]
                and stream != item["target_stream_id"]
            ):
                raise AppointmentRejected("已有预约绑定的聊天范围不能通过编辑切换。")
            details = _details({**item, **settings}, stream_id=stream_id, now=now)
            revised = {**item, **details}
            _validate_event_size(revised)
            if _schedule_key(revised) != _schedule_key(item):
                if any(
                    other["id"] != appointment_id
                    and _schedule_key(other) == _schedule_key(revised)
                    for other in items.values()
                ):
                    raise AppointmentRejected("该来源已有同一时间和目标的预约。")
                if details["recurrence"] == "once" and (
                    datetime.fromisoformat(details["due_at"]) <= now
                ):
                    raise AppointmentRejected("一次性预约时间必须晚于当前时间。")
            if all(
                details[key] == item[key]
                for key in ("recurrence", "due_at", "daily_time", "timezone")
            ):
                details["next_due_at"] = item["next_due_at"]
            previous = item["last_delivery"]
            if previous and item["recurrence"] == details["recurrence"] == "daily":
                zone = ZoneInfo(details["timezone"])
                last_day = (
                    datetime.fromisoformat(previous["scheduled_for"])
                    .astimezone(zone)
                    .date()
                )
                next_day = (
                    datetime.fromisoformat(details["next_due_at"])
                    .astimezone(zone)
                    .date()
                )
                if next_day <= last_day:
                    clock = _daily_clock(details["daily_time"])
                    details["next_due_at"] = _daily_at(
                        last_day + timedelta(days=1), clock, zone
                    ).isoformat()
            if all(item[key] == value for key, value in details.items()):
                return item
            item.update(details)
        item.update(
            revision=item["revision"] + 1,
            pending_due_at="",
            updated_at=now.isoformat(),
            updated_by=via,
        )
        return item

    async def is_current(self, event: LifeEvent) -> bool:
        if not is_appointment_event(event):
            return False
        _, state = await self._load()
        item = state["items"].get(event.metadata.get("appointment_id"))
        return _matches(item, event)

    async def is_current_revision(self, event: LifeEvent) -> bool:
        """Allow the active delivery turn to finish after the scheduler settles it."""
        if not is_appointment_event(event):
            return False
        _, state = await self._load()
        item = state["items"].get(event.metadata.get("appointment_id"))
        if _matches(item, event):
            return True
        if not item or item["status"] not in {"scheduled", "completed"}:
            return False
        previous = item["last_delivery"]
        if not previous or previous["occurrence_id"] != event.occurrence_id:
            return False
        return _matches(
            {
                **item,
                "status": "scheduled",
                "pending_due_at": previous["scheduled_for"],
            },
            event,
        )

    async def _prepare(self, appointment_id: str, now: datetime) -> LifeEvent | None:
        def change(state: dict[str, Any]) -> tuple[LifeEvent | None, bool]:
            item = state["items"].get(appointment_id)
            if not item or item["status"] != "scheduled":
                return None, False
            if item["pending_due_at"]:
                return _event(item), False
            due = datetime.fromisoformat(item["next_due_at"])
            if due > now:
                return None, False
            if item["recurrence"] == "daily":
                zone = ZoneInfo(item["timezone"])
                clock = _daily_clock(item["daily_time"])
                local_date = now.astimezone(zone).date()
                latest_due = _daily_at(local_date, clock, zone)
                if latest_due > now:
                    latest_due = _daily_at(local_date - timedelta(days=1), clock, zone)
                due = max(due, latest_due)
            item["pending_due_at"] = due.isoformat()
            return _event(item), True

        return await self._change(change)

    async def _settle(self, event: LifeEvent, now: datetime) -> bool:
        def change(state: dict[str, Any]) -> tuple[bool, bool]:
            item = state["items"].get(event.metadata["appointment_id"])
            if not _matches(item, event):
                return False, False
            item["last_delivery"] = {
                "occurrence_id": event.occurrence_id,
                "scheduled_for": event.timestamp,
                "confirmed_at": now.isoformat(),
                "target": item["target"],
                "status": "consumed",
            }
            item["pending_due_at"] = ""
            if item["recurrence"] == "once":
                item.update(status="completed", next_due_at="")
            else:
                zone = ZoneInfo(item["timezone"])
                day = datetime.fromisoformat(event.timestamp).astimezone(zone).date()
                clock = _daily_clock(item["daily_time"])
                item["next_due_at"] = _daily_at(
                    day + timedelta(days=1),
                    clock,
                    zone,
                ).isoformat()
            return True, True

        return await self._change(change)

    async def poll(
        self,
        *,
        publish: Callable[[LifeEvent], Awaitable[LifeEvent]],
        deliver: Callable[[LifeEvent], Awaitable[bool]],
        now: datetime | None = None,
    ) -> int:
        """Publish due facts and settle only after exact durable consumption."""
        current = _now(now)
        _, state = await self._load()
        due = sorted(
            (
                item
                for item in state["items"].values()
                if item["status"] == "scheduled"
                and (
                    item["pending_due_at"] or item["next_due_at"] <= current.isoformat()
                )
            ),
            key=lambda item: (
                item["pending_due_at"] or item["next_due_at"],
                item["id"],
            ),
        )
        settled = 0
        for item in due:
            event = await self._prepare(item["id"], current)
            if event is None or not await self.is_current(event):
                continue
            persisted = await publish(event)
            if await self.is_current(persisted) and await deliver(persisted):
                settled += await self._settle(persisted, current)
        return settled
