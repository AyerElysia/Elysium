"""旧定时任务登记册与运行兼容。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from src.app.plugin_system.api import log_api
from src.kernel.scheduler import TriggerType, get_unified_scheduler

from ..storage_utils import atomic_write_text
from ._utils import _get_workspace

logger = log_api.get_logger("life_engine.schedule_tools")

TriggerMode = Literal["at", "delay", "interval"]

_REGISTRY_FILE = "life_engine_schedules.json"
_REGISTRY_VERSION = 1
_REGISTRY_LOCK: asyncio.Lock | None = None


def _get_registry_lock() -> asyncio.Lock:
    global _REGISTRY_LOCK
    if _REGISTRY_LOCK is None:
        _REGISTRY_LOCK = asyncio.Lock()
    return _REGISTRY_LOCK


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


def _normalize_text(value: Any) -> str:
    return str(value or "").strip()


def _parse_trigger_at(value: str) -> datetime:
    text = _normalize_text(value)
    if not text:
        raise ValueError("trigger_at 不能为空")
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    trigger_at = datetime.fromisoformat(text)
    if trigger_at.tzinfo is not None:
        trigger_at = trigger_at.astimezone().replace(tzinfo=None)
    return trigger_at


def _serialize_trigger_config(config: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for key, value in config.items():
        if isinstance(value, datetime):
            payload[key] = value.isoformat()
        else:
            payload[key] = value
    return payload


def _deserialize_trigger_config(config: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for key, value in config.items():
        if key == "trigger_at" and isinstance(value, str) and value:
            payload[key] = _parse_trigger_at(value)
        else:
            payload[key] = value
    return payload


@dataclass
class ScheduleRecord:
    """生命中枢定时任务记录。"""

    record_id: str
    title: str
    kind: str
    task_name: str
    trigger_mode: TriggerMode
    trigger_config: dict[str, Any]
    recurring: bool
    message: str = ""
    notes: str = ""
    schedule_id: str | None = None
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["trigger_config"] = _serialize_trigger_config(self.trigger_config)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ScheduleRecord":
        trigger_config_raw = data.get("trigger_config") or {}
        trigger_config = (
            _deserialize_trigger_config(trigger_config_raw)
            if isinstance(trigger_config_raw, dict)
            else {}
        )
        return cls(
            record_id=str(data.get("record_id") or uuid4().hex),
            title=str(data.get("title") or "").strip(),
            kind=str(data.get("kind") or "message"),
            task_name=str(data.get("task_name") or "").strip(),
            trigger_mode=str(data.get("trigger_mode") or "delay"),
            trigger_config=trigger_config,
            recurring=bool(data.get("recurring")),
            message=str(data.get("message") or ""),
            notes=str(data.get("notes") or ""),
            schedule_id=(
                str(data.get("schedule_id") or "").strip() or None
            ),
            created_at=str(data.get("created_at") or _now_iso()),
            updated_at=str(data.get("updated_at") or _now_iso()),
        )


class ScheduleStore:
    """生命中枢定时任务登记册。"""

    def __init__(self, plugin: Any) -> None:
        self._plugin = plugin
        self._path = _get_workspace(plugin) / _REGISTRY_FILE

    def load(self) -> list[ScheduleRecord]:
        if not self._path.exists():
            return []
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"读取定时任务登记册失败: {exc}")
            return []

        if not isinstance(raw, dict):
            return []
        records_raw = raw.get("records")
        if not isinstance(records_raw, list):
            return []

        records: list[ScheduleRecord] = []
        for item in records_raw:
            if isinstance(item, dict):
                try:
                    records.append(ScheduleRecord.from_dict(item))
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"解析定时任务记录失败: {exc}")
        return records

    def save(self, records: list[ScheduleRecord]) -> None:
        payload = {
            "version": _REGISTRY_VERSION,
            "updated_at": _now_iso(),
            "records": [record.to_dict() for record in records],
        }
        atomic_write_text(
            self._path,
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def upsert(self, record: ScheduleRecord) -> None:
        records = self.load()
        replaced = False
        for index, item in enumerate(records):
            if item.record_id == record.record_id:
                records[index] = record
                replaced = True
                break
        if not replaced:
            records.append(record)
        self.save(records)

    def remove(self, record_id: str) -> bool:
        records = self.load()
        next_records = [item for item in records if item.record_id != record_id]
        if len(next_records) == len(records):
            return False
        self.save(next_records)
        return True

    def find_matches(self, task_ref: str) -> list[ScheduleRecord]:
        ref = _normalize_text(task_ref)
        if not ref:
            return []
        return _resolve_records(self.load(), ref)

    def list_records(self) -> list[ScheduleRecord]:
        return self.load()


def _get_store(plugin: Any) -> ScheduleStore:
    return ScheduleStore(plugin)


def _get_service(plugin: Any):
    service = getattr(plugin, "service", None)
    if service is None:
        raise RuntimeError("life_engine 服务不可用")
    return service


def _normalize_match_key(value: Any) -> str:
    return _normalize_text(value).lower()


def _resolve_records(records: list[ScheduleRecord], task_ref: str) -> list[ScheduleRecord]:
    ref = _normalize_text(task_ref)
    if not ref:
        return []

    ref_lower = ref.lower()
    exact_matches: list[ScheduleRecord] = []
    prefix_matches: list[ScheduleRecord] = []

    for record in records:
        record_id = _normalize_text(record.record_id)
        schedule_id = _normalize_text(record.schedule_id)
        task_name = _normalize_text(record.task_name)
        title = _normalize_match_key(record.title)

        if (
            record_id == ref
            or schedule_id == ref
            or task_name == ref
            or title == ref_lower
        ):
            exact_matches.append(record)
            continue

        if (
            record_id.startswith(ref)
            or schedule_id.startswith(ref)
            or task_name.startswith(ref)
        ):
            prefix_matches.append(record)

    return exact_matches if exact_matches else prefix_matches


def _build_callback(plugin: Any, record: ScheduleRecord):
    async def _callback() -> None:
        service = _get_service(plugin)
        if _opportunity_managed(plugin):
            raise RuntimeError("LegacyLifeScheduleRetired:use_nucleus_opportunity_command")
        kind = record.kind
        logger.info(
            f"执行定时任务: title={record.title} kind={kind} task_name={record.task_name}"
        )

        if kind == "heartbeat":
            await service.trigger_heartbeat_manually()
            return
        if kind == "dream":
            logger.warning(
                f"定时任务 {record.title} 使用已退役的 dream 模板；"
                "未执行任何记忆写入: error=LegacyDreamScheduleRetired"
            )
            return
        if kind == "message":
            message = _normalize_text(record.message)
            if not message:
                logger.warning(f"定时任务 {record.title} 缺少 message，跳过")
                return
            await service.enqueue_direct_message(
                message,
                sender_name="生命定时任务",
                sender_id="life_schedule",
            )
            return

        raise ValueError(f"不支持的定时任务 kind: {kind}")

    return _callback


def _opportunity_managed(plugin: Any) -> bool:
    service = getattr(plugin, "service", None)
    configured = bool(getattr(getattr(getattr(plugin, "config", None),
                                     "opportunity", None), "enabled", False))
    return bool(getattr(service, "opportunity_managed", configured))


async def _remove_scheduler_task_by_record(plugin: Any, record: ScheduleRecord) -> bool:
    scheduler = get_unified_scheduler()
    removed = False
    try:
        if record.schedule_id:
            removed = await scheduler.remove_schedule(record.schedule_id)
    except Exception:
        removed = False

    if removed:
        return True

    try:
        found_id = await scheduler.find_schedule_by_name(record.task_name)
        if found_id:
            return await scheduler.remove_schedule(found_id)
    except Exception:
        pass

    return False


async def _schedule_record(plugin: Any, record: ScheduleRecord) -> str:
    scheduler = get_unified_scheduler()
    callback = _build_callback(plugin, record)
    schedule_id = await scheduler.create_schedule(
        callback=callback,
        trigger_type=TriggerType.TIME,
        trigger_config=record.trigger_config,
        is_recurring=record.recurring,
        task_name=record.task_name,
        force_overwrite=True,
    )
    record.schedule_id = schedule_id
    record.updated_at = _now_iso()
    return schedule_id


async def _resolve_live_task_info(record: ScheduleRecord) -> dict[str, Any] | None:
    scheduler = get_unified_scheduler()
    if record.schedule_id:
        try:
            info = await scheduler.get_task_info(record.schedule_id)
            if info:
                return info
        except Exception:
            pass

    try:
        found_id = await scheduler.find_schedule_by_name(record.task_name)
        if found_id:
            info = await scheduler.get_task_info(found_id)
            if info:
                return info
    except Exception:
        pass

    return None


async def restore_life_schedules_when_ready(plugin: Any) -> dict[str, str]:
    """等待调度器就绪后，仅恢复当前受支持的登记任务。

    历史 ``dream`` 或未知 kind 继续留在登记册中供审计，但绝不重新
    注册 callback。这样旧的关系改写机制不会因为一次进程重启重新
    进入活跃运行面。
    """
    if _opportunity_managed(plugin):
        # Preserve the registry bytes for explicit migration; no old callbacks.
        return {}
    if not getattr(getattr(plugin, "config", None), "settings", None):
        return {}

    store = _get_store(plugin)
    records = store.list_records()
    if not records:
        return {}

    scheduler = get_unified_scheduler()
    for _ in range(600):
        try:
            await scheduler.list_tasks()
            break
        except RuntimeError:
            await asyncio.sleep(0.5)
    else:
        logger.warning("等待调度器就绪超时，未恢复生命定时任务")
        return {}

    restored: dict[str, str] = {}
    async with _get_registry_lock():
        current_records = store.list_records()
        for record in current_records:
            if record.kind not in {"heartbeat", "message"}:
                logger.warning(
                    "跳过已退役或未知的生命定时任务恢复: "
                    f"task_name={record.task_name} kind={record.kind} "
                    "error=LegacyScheduleKindNotRestored"
                )
                continue

            live_info = await _resolve_live_task_info(record)
            if live_info:
                record.schedule_id = str(live_info.get("schedule_id") or record.schedule_id or "")
                if record.schedule_id:
                    record.updated_at = _now_iso()
                    store.upsert(record)
                continue

            try:
                schedule_id = await _schedule_record(plugin, record)
                store.upsert(record)
                restored[record.record_id] = schedule_id
                logger.info(
                    f"已恢复生命定时任务: title={record.title} task_name={record.task_name} schedule_id={schedule_id}"
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    f"恢复生命定时任务失败: title={record.title} task_name={record.task_name} error={exc}"
                )

    return restored


async def cleanup_life_schedules(plugin: Any) -> int:
    """移除当前运行中的生命定时任务，但保留登记册。"""
    store = _get_store(plugin)
    records = store.list_records()
    if not records:
        return 0

    removed = 0
    for record in records:
        try:
            if await _remove_scheduler_task_by_record(plugin, record):
                removed += 1
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                f"清理生命定时任务失败: title={record.title} task_name={record.task_name} error={exc}"
            )
    return removed


async def remove_legacy_todo_schedule(
    plugin: Any,
    task_ref: str,
) -> tuple[bool, str | dict[str, Any]]:
    """Remove one retired TODO reminder from the legacy scheduler and registry."""
    if _opportunity_managed(plugin):
        return False, {
            "error": "LegacyLifeScheduleRetired",
            "replacement": "nucleus_opportunity_command",
            "history_preserved": True,
        }

    ref = _normalize_text(task_ref)
    if not ref:
        return False, "task_ref 不能为空"

    store = _get_store(plugin)
    async with _get_registry_lock():
        matches = store.find_matches(ref)
        if not matches:
            return False, "没有找到对应的定时任务"
        if len(matches) > 1:
            return False, "task_ref 对应多个任务，请改用更精确的 record_id 或 schedule_id"
        record = matches[0]
        await _remove_scheduler_task_by_record(plugin, record)
        if not store.remove(record.record_id):
            return False, "任务已从登记册中不存在"

    return True, {
        "deleted": True,
        "record_id": record.record_id,
        "schedule_id": record.schedule_id,
        "task_name": record.task_name,
        "title": record.title,
        "kind": record.kind,
    }


__all__ = [
    "ScheduleRecord",
    "ScheduleStore",
    "restore_life_schedules_when_ready",
    "cleanup_life_schedules",
]
