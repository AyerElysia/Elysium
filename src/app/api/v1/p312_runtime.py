"""P3-12 生产 Provider：只包装现有领域 owner，不创建平行状态。"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from plugins.life_engine.service.registry import get_life_engine_service
from plugins.life_engine.tools.schedule_tools import ScheduleStore
from src.core.managers import get_plugin_manager
from src.kernel.scheduler import get_unified_scheduler

from .auth_store import SessionRecord
from .p312 import P312Providers
from .runtime import APIError


def _dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if is_dataclass(value):
        return asdict(value)
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return dict(to_dict())
    return {"value": value}


_HEALTH_SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "content",
        "credentials",
        "database",
        "database_path",
        "detail",
        "dsn",
        "error",
        "host",
        "message",
        "password",
        "path",
        "paths",
        "payload",
        "query",
        "secret",
        "text",
        "token",
        "url",
        "user",
        "username",
        "workspace_path",
    }
)


def _content_free_health(value: Any) -> Any:
    """Recursively remove content, locations and connection material from health."""

    if isinstance(value, dict):
        projected: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            normalized = name.lower()
            if (
                normalized in _HEALTH_SENSITIVE_KEYS
                or normalized.endswith("_path")
                or normalized.endswith("_paths")
                or any(
                    marker in normalized
                    for marker in (
                        "password",
                        "credential",
                        "api_key",
                        "secret",
                        "authority_token",
                        "claim_token",
                    )
                )
            ):
                continue
            projected[name] = _content_free_health(item)
        return projected
    if isinstance(value, (list, tuple)):
        return [_content_free_health(item) for item in value]
    return value


def _life_service() -> Any:
    service = get_life_engine_service()
    if service is None:
        raise RuntimeError("life_engine capability is unavailable")
    return service


def _life_plugin() -> Any:
    plugin = get_plugin_manager().get_plugin("life_engine")
    if plugin is None:
        raise RuntimeError("life_engine capability is unavailable")
    return plugin


class RuntimeConsciousnessProvider:
    @staticmethod
    def _registry() -> Any:
        return _life_service().consciousness_registry

    async def _refresh(self) -> Any:
        registry = self._registry()
        refresh = getattr(registry, "refresh", None)
        if callable(refresh):
            value = refresh()
            if asyncio.iscoroutine(value):
                await value
        return registry

    @staticmethod
    def _public(instance: Any) -> dict[str, Any]:
        raw = _dict(instance)
        raw.pop("process_epoch", None)
        metadata = raw.get("metadata")
        raw["metadata"] = {
            key: value
            for key, value in dict(metadata or {}).items()
            if key in {"episode_id", "session_id", "provider", "scene", "owner"}
        }
        raw["presence_only"] = True
        return raw

    async def list_instances(self) -> list[dict[str, Any]]:
        registry = await self._refresh()
        return [self._public(item) for item in registry.get_all()]

    async def get_instance(self, instance_id: str) -> dict[str, Any]:
        registry = await self._refresh()
        item = registry.get(instance_id)
        if item is None:
            raise KeyError(instance_id)
        return self._public(item)

    async def get_stream_owner(self, stream_id: str) -> dict[str, Any]:
        registry = await self._refresh()
        owners = [
            item
            for item in registry.get_all()
            if item.is_active and stream_id in item.stream_ids
        ]
        if not owners:
            raise KeyError(stream_id)
        if len(owners) != 1:
            raise RuntimeError("multiple active stream owners")
        return self._public(owners[0])

    async def health(self) -> dict[str, Any]:
        registry = await self._refresh()
        raw = dict(registry.health_snapshot())
        raw.pop("database_path", None)
        raw.pop("process_epoch", None)
        raw["presence_only"] = True
        return raw

    async def _action(
        self,
        action: str,
        instance_id: str,
        *,
        expected_revision: int | None,
        reason: str,
    ) -> dict[str, Any]:
        registry = await self._refresh()
        item = registry.get(instance_id)
        if item is None:
            raise KeyError(instance_id)
        if expected_revision is not None and int(item.revision) != expected_revision:
            raise ValueError("presence revision conflict")
        function = getattr(registry, action)
        value = function(instance_id, reason=reason)
        if asyncio.iscoroutine(value):
            value = await value
        if not value:
            raise ValueError(
                f"consciousness instance cannot {action} from current status"
            )
        save = getattr(_life_service(), "save_consciousness_registry_async", None)
        if callable(save):
            await save()
        return await self.get_instance(instance_id)

    async def suspend(self, instance_id: str, **kwargs: Any) -> dict[str, Any]:
        return await self._action("suspend", instance_id, **kwargs)

    async def resume(self, instance_id: str, **kwargs: Any) -> dict[str, Any]:
        return await self._action("resume", instance_id, **kwargs)

    async def drain(
        self,
        instance_id: str,
        *,
        expected_revision: int | None,
        reason: str,
    ) -> dict[str, Any]:
        # 当前 Registry 尚无独立 draining 状态；安全 drain 等价为先停止新工作
        # 的 suspend，不冒充实例已终止或任务已全部消费。
        result = await self._action(
            "suspend",
            instance_id,
            expected_revision=expected_revision,
            reason=f"drain:{reason}",
        )
        result["drain_state"] = "new_work_stopped"
        return result


class RuntimeWorldProvider:
    @staticmethod
    def _projection() -> Any:
        return _life_service().world_projection

    async def list_assertions(self, *, session: SessionRecord) -> list[dict[str, Any]]:
        del session
        projection = self._projection()
        result = projection.list_assertions(include_retracted=True)
        if asyncio.iscoroutine(result):
            result = await result
        return [_dict(item) for item in result]

    async def changes_since(
        self, after: int, *, session: SessionRecord
    ) -> list[dict[str, Any]]:
        del session
        result = self._projection().changes_since(after)
        if asyncio.iscoroutine(result):
            result = await result
        return [_dict(item) for item in result]

    async def health(self) -> dict[str, Any]:
        value = self._projection().health_snapshot()
        if asyncio.iscoroutine(value):
            value = await value
        result = dict(value)
        result.pop("database_path", None)
        return result

    async def report_observation(self, **payload: Any) -> dict[str, Any]:
        return dict(await _life_service().report_world_observation(**payload))

    async def rebuild(self, *, batch_size: int = 500) -> dict[str, Any]:
        del batch_size
        frontier = await _life_service().rebuild_world_projection()
        return {"projection": "world", "as_of_ingest_position": frontier}


class RuntimeMemoryProvider:
    @staticmethod
    def _service() -> Any:
        memory = _life_service().memory_service
        if memory is None:
            raise RuntimeError("memory capability is unavailable")
        return memory

    async def search(
        self,
        query: str,
        *,
        top_k: int,
        session: SessionRecord,
        enable_association: bool = False,
    ) -> list[dict[str, Any]]:
        """Return direct evidence unless canonical extra reads are opted into."""
        if type(enable_association) is not bool:
            raise TypeError("enable_association must be a bool")
        service = self._service()
        direct_results = await service.search_memory(
            query,
            top_k=top_k,
            # API v1 is a formal consumer.  Legacy weighted-edge activation is
            # migration-only and must never be selected by an implicit default.
            enable_association=False,
            return_bundles=False,
        )
        if not enable_association:
            values = []
            for item in direct_results:
                value = _dict(item)
                document_id, version_id = value.get("document_id"), value.get("version_id")
                if document_id and version_id:
                    value.setdefault("file_ref", f"subject-file:{document_id}@{version_id}")
                values.append(value)
            return values

        expand = getattr(service, "expand_living_document_associations", None)
        build_bundles = getattr(service, "build_memory_bundles", None)
        if not callable(expand) or not callable(build_bundles):
            raise APIError(
                "component_unavailable",
                "规范记忆关联能力当前不可用。",
                status_code=503,
                retryable=True,
            )

        context_key = f"api-v1/admin/memory:{session.actor_id}"
        random_seed = int.from_bytes(
            hashlib.sha256(f"{context_key}\0{query}".encode("utf-8")).digest()[:8],
            "big",
        )
        living_results = await expand(
            direct_results,
            context_key=context_key,
            random_seed=random_seed,
            limit=top_k,
        )
        values = await build_bundles(
            query=query,
            results=living_results,
            top_k=top_k,
        )
        return [_dict(item) for item in values]

    async def get_experience(
        self, experience_id: str, *, session: SessionRecord
    ) -> dict[str, Any]:
        del session
        # Experience has no independent point-lookup port. Scan one immutable
        # occurrence frontier through the coherent composite cursor instead of
        # advancing by sequence alone: many occurrences may share one ingest
        # position, so an integer cursor can silently skip the tail of a page.
        memory = self._service()
        after = None
        frontier = None
        for _ in range(10000):
            page = await memory.list_experience_occurrence_page(
                after=after,
                through=frontier,
                limit=500,
            )
            if frontier is None:
                frontier = page.frontier
            for occurrence in page.items:
                raw = _dict(occurrence.experience)
                aliases = {
                    str(occurrence.occurrence_id),
                    str(occurrence.source_event_id),
                    str(occurrence.canonical_event_id),
                    str(raw.get("experience_id") or ""),
                    str(raw.get("event_id") or ""),
                }
                if experience_id in aliases:
                    return raw
            if not page.has_more:
                break
            next_cursor = page.next_cursor
            if next_cursor is None or next_cursor == after:
                raise RuntimeError("ExperienceOccurrencePaginationDidNotAdvance")
            after = next_cursor
        raise KeyError(experience_id)

    async def artifact_versions(
        self, artifact_id: str, *, session: SessionRecord
    ) -> list[dict[str, Any]]:
        del session
        return [
            _dict(item)
            for item in await self._service().get_memory_artifact_history(artifact_id)
        ]

    async def artifact_version(
        self, artifact_id: str, version: int, *, session: SessionRecord
    ) -> dict[str, Any]:
        values = await self.artifact_versions(artifact_id, session=session)
        if version < 1 or version > len(values):
            raise KeyError(f"{artifact_id}:{version}")
        return values[version - 1]

    async def graph(self, *, session: SessionRecord) -> list[dict[str, Any]]:
        del session
        stats = await self._service().get_stats()
        return [{"projection": "memory_graph", "stats": stats}]

    async def stats(self, *, session: SessionRecord) -> dict[str, Any]:
        del session
        return dict(await self._service().get_stats())

    async def health(self, *, session: SessionRecord) -> dict[str, Any]:
        del session
        result = _content_free_health(dict(await self._service().health_snapshot()))
        if not isinstance(result, dict):
            raise RuntimeError("memory health projection is invalid")
        return result

    async def rebuild_projection(
        self, projection: str, *, session: SessionRecord
    ) -> dict[str, Any]:
        del session
        if projection != "associations":
            raise ValueError("only the associations memory projection is rebuildable")
        count = await self._service().rebuild_memory_association_projection()
        return {"projection": projection, "rebuilt_count": count}


_ARCHIVED_TODO_STATUSES = frozenset({"pending", "in_progress", "completed", "cancelled"})
_ARCHIVED_TODO_STATUS_ALIASES = {
    "enjoying": "in_progress",
    "archived": "cancelled",
    "released": "cancelled",
    "cherished": "completed",
    "done": "completed",
}


def _archived_todo_record(item: dict[str, Any], todo_id: str) -> dict[str, Any]:
    """Keep the old public shape while projecting older stored fields."""
    content = str(item.get("content") or "").strip()
    if not content:
        title = str(item.get("title") or "").strip()
        next_action = str(item.get("next_action") or "").strip()
        if title and next_action and next_action not in title:
            content = f"{title} — {next_action}"
        else:
            content = title or next_action or str(item.get("description") or "").strip()

    status = str(item.get("status") or "").strip().lower()
    status = _ARCHIVED_TODO_STATUS_ALIASES.get(status, status)
    visibility = str(item.get("visibility") or "").strip().lower()
    created_at = str(item.get("created_at") or "")
    deadline = str(item.get("due_at") or item.get("deadline") or "").strip()
    try:
        due_at = datetime.fromisoformat(deadline).astimezone().isoformat()
    except (ValueError, OverflowError):
        due_at = None

    history = []
    stored_history = item.get("history")
    if isinstance(stored_history, list):
        history.extend(entry for entry in stored_history if isinstance(entry, dict))
    for field, kind in (("progress_log", "progress"), ("completion_log", "complete")):
        entries = item.get(field)
        if not isinstance(entries, list):
            continue
        history.extend(
            {
                "at": str(entry.get("at") or ""),
                "kind": str(entry.get("kind") or kind) if kind == "progress" else kind,
                "note": str(entry.get("note") or "").strip(),
            }
            for entry in entries
            if isinstance(entry, dict)
        )

    return {
        "id": todo_id,
        "content": content.encode("utf-8")[:400].decode("utf-8", errors="ignore"),
        "status": status if status in _ARCHIVED_TODO_STATUSES else "pending",
        "due_at": due_at,
        "source": str(item.get("source") or "").strip() or "life_engine",
        "visibility": visibility if visibility in {"private", "shared"} else "private",
        "created_at": created_at,
        "updated_at": str(item.get("updated_at") or created_at),
        "history": history,
    }


def _read_todo_archive(path: Path) -> list[dict[str, Any]]:
    """Read the former board without creating, migrating or scheduling anything."""
    try:
        board = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError, ValueError) as error:
        raise APIError(
            "component_unavailable", "历史待办文件无法读取。", status_code=503
        ) from error

    tasks = board.get("tasks") if isinstance(board, dict) else board
    if not isinstance(tasks, list):
        raise APIError("component_unavailable", "历史待办文件格式无效。", status_code=503)

    records = []
    for item in tasks:
        if isinstance(item, dict):
            todo_id = str(item.get("id") or "").strip()
            if todo_id:
                records.append(_archived_todo_record(item, todo_id))
    return records


class RuntimeCommitmentsProvider:

    def _schedule_store(self) -> ScheduleStore:
        return ScheduleStore(_life_plugin())

    async def list_todos(self, *, session: SessionRecord) -> list[dict[str, Any]]:
        del session
        path = _life_service()._workspace_dir() / "todos.json"
        return await asyncio.to_thread(_read_todo_archive, path)

    async def get_todo(self, todo_id: str, *, session: SessionRecord) -> dict[str, Any]:
        reference = todo_id.strip()
        if not reference:
            raise KeyError(todo_id)

        prefix_matches = []
        for item in await self.list_todos(session=session):
            if item["id"] == reference:
                return item
            if item["id"].startswith(reference):
                prefix_matches.append(item)
        if len(prefix_matches) == 1:
            return prefix_matches[0]
        raise KeyError(todo_id)

    async def todo_events(
        self, todo_id: str, *, session: SessionRecord
    ) -> list[dict[str, Any]]:
        todo = await self.get_todo(todo_id, session=session)
        events = [dict(item) for item in todo.get("history", [])]
        return sorted(events, key=lambda item: str(item.get("at") or ""))

    async def _schedule_summary(self, record: Any) -> dict[str, Any]:
        result = record.to_dict()
        info = None
        if record.schedule_id:
            info = await get_unified_scheduler().get_task_info(record.schedule_id)
        result["runtime"] = info or {"status": "missing"}
        return result

    async def list_schedules(self, *, session: SessionRecord) -> list[dict[str, Any]]:
        del session
        records = await asyncio.to_thread(self._schedule_store().list_records)
        return [await self._schedule_summary(item) for item in records]

    async def get_schedule(
        self, record_id: str, *, session: SessionRecord
    ) -> dict[str, Any]:
        del session
        matches = await asyncio.to_thread(
            self._schedule_store().find_matches, record_id
        )
        if len(matches) != 1:
            raise KeyError(record_id)
        return await self._schedule_summary(matches[0])

    async def suggest(
        self,
        *,
        suggestion: str,
        source: str,
        target_hint: str,
        notes: str,
        occurrence_id: str,
        actor_id: str,
    ) -> dict[str, Any]:
        service = _life_service()
        stable = occurrence_id.strip() or f"commitment_suggestion_{uuid4().hex}"
        occurred_at = datetime.now(UTC).isoformat()
        payload = {
            "suggestion_id": stable,
            "suggestion": suggestion,
            "source": source,
            "target_hint": target_hint,
            "notes": notes,
            "actor_id": actor_id,
            "status": "external_suggestion",
            "occurred_at": occurred_at,
        }
        from plugins.life_engine.service.event_bus import LifeEvent

        event = LifeEvent(
            event_id=stable,
            sequence=0,
            timestamp=occurred_at,
            source="app_api_v1.commitment_suggestion",
            channel="system",
            event_type="commitment.suggestion.reported",
            content=json.dumps(payload, ensure_ascii=False, sort_keys=True),
            priority=5,
            salience=0.0,
            metadata={"external_suggestion": True},
            occurrence_id=stable,
            source_instance_id="external_administrator",
        )
        store = service._get_life_event_store()
        persisted = await store.append(event)
        return {
            "suggestion_id": stable,
            "event_id": persisted.event_id,
            "ingest_position": persisted.sequence,
            "status": "external_suggestion",
        }

    async def _operate_schedule(
        self,
        record_id: str,
        *,
        action: str,
        expected_revision: int | None,
        reason: str,
    ) -> dict[str, Any]:
        del reason
        matches = await asyncio.to_thread(
            self._schedule_store().find_matches, record_id
        )
        if len(matches) != 1:
            raise KeyError(record_id)
        record = matches[0]
        revision = (
            int(datetime.fromisoformat(record.updated_at).timestamp())
            if record.updated_at
            else 0
        )
        if expected_revision is not None and expected_revision != revision:
            raise ValueError("schedule revision conflict")
        if not record.schedule_id:
            raise ValueError("schedule runtime is missing")
        scheduler = get_unified_scheduler()
        changed = (
            await scheduler.pause_schedule(record.schedule_id)
            if action == "pause"
            else await scheduler.resume_schedule(record.schedule_id)
        )
        if not changed:
            raise ValueError(f"schedule cannot {action} from current status")
        result = await self._schedule_summary(record)
        result["revision"] = revision
        result["technical_control_only"] = True
        return result

    async def pause(self, record_id: str, **kwargs: Any) -> dict[str, Any]:
        return await self._operate_schedule(record_id, action="pause", **kwargs)

    async def resume(self, record_id: str, **kwargs: Any) -> dict[str, Any]:
        return await self._operate_schedule(record_id, action="resume", **kwargs)


class RuntimeAutonomyProvider:
    @staticmethod
    def _store() -> Any:
        return _life_service()._autonomy_store()

    async def list_intents(self, *, session: SessionRecord) -> list[dict[str, Any]]:
        del session
        return [item.to_dict() for item in await self._store().load()]

    async def get_intent(
        self, intent_id: str, *, session: SessionRecord
    ) -> dict[str, Any]:
        del session
        item = await self._store().get(intent_id)
        if item is None:
            raise KeyError(intent_id)
        return item.to_dict()

    async def occurrences(
        self, intent_id: str, *, session: SessionRecord
    ) -> list[dict[str, Any]]:
        intent = await self.get_intent(intent_id, session=session)
        result: list[dict[str, Any]] = []
        if intent.get("last_occurrence_id"):
            result.append(
                {
                    "occurrence_id": intent["last_occurrence_id"],
                    "status": intent.get("last_outcome") or "completed",
                    "active": False,
                }
            )
        if intent.get("active_occurrence_id"):
            result.append(
                {
                    "occurrence_id": intent["active_occurrence_id"],
                    "status": intent.get("active_occurrence_status") or "in_flight",
                    "started_at": intent.get("active_occurrence_started_at") or "",
                    "active": True,
                }
            )
        return result

    async def cancel_occurrence(
        self,
        occurrence_id: str,
        *,
        reason: str,
        actor_id: str,
    ) -> dict[str, Any]:
        del actor_id
        intents = await self._store().load()
        target = next(
            (item for item in intents if item.active_occurrence_id == occurrence_id),
            None,
        )
        if target is None:
            raise KeyError(occurrence_id)
        result = await _life_service().manage_autonomy_intent(
            action="cancel",
            intent_id=target.intent_id,
        )
        result["occurrence_id"] = occurrence_id
        result["reason"] = reason
        result["technical_control_only"] = True
        return result


class RuntimeAbilitiesProvider:
    _ABILITIES = (
        {
            "ability_id": "chat.messaging",
            "name": "聊天与消息",
            "description": "读取会话并通过受管消息合同发送文本或媒体。",
            "module": "chat",
            "required_scopes": ("chat:read", "chat:write"),
        },
        {
            "ability_id": "memory.observation",
            "name": "记忆观察",
            "description": "读取正式记忆投影、来源和版本，不修改主体语义。",
            "module": "memory",
            "required_scopes": ("memory:read",),
        },
        {
            "ability_id": "world.observation",
            "name": "世界观察",
            "description": "查看来源保留的世界断言，或追加明确外部观察。",
            "module": "world",
            "required_scopes": ("world:read", "world:observe"),
        },
    )

    async def list_abilities(self, *, session: SessionRecord) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for item in self._ABILITIES:
            required = tuple(item["required_scopes"])
            result.append(
                {
                    **item,
                    "state": "available"
                    if set(required) & set(session.scopes)
                    else "unauthorized",
                }
            )
        return result

    async def get_ability(
        self, ability_id: str, *, session: SessionRecord
    ) -> dict[str, Any]:
        for item in await self.list_abilities(session=session):
            if item["ability_id"] == ability_id:
                return item
        raise KeyError(ability_id)


def create_runtime_p312_providers() -> P312Providers:
    """创建只持有无状态 wrapper 的 P3-12 生产依赖。"""

    return P312Providers(
        consciousness=RuntimeConsciousnessProvider(),
        world=RuntimeWorldProvider(),
        memory=RuntimeMemoryProvider(),
        commitments=RuntimeCommitmentsProvider(),
        autonomy=RuntimeAutonomyProvider(),
        abilities=RuntimeAbilitiesProvider(),
    )


__all__ = ["create_runtime_p312_providers"]
