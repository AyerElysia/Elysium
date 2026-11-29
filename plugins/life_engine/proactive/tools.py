"""Read-only proactive history, reachable destinations, and delivery attribution."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Annotated, ClassVar, Literal

from src.app.plugin_system.base import BaseAction, BaseTool

from ..attention_threads import AttentionThreadPageQuery
from ..attention_threads.contracts import (
    ATTENTION_THREAD_MAX_PAGE_BYTES,
    ATTENTION_THREAD_MIN_PAGE_BYTES,
)
from ..initiative.projection import (
    initiative_seed_summary,
    project_initiative_seed_content,
)
from ..initiative.reachability import load_reachable_surfaces
from ..tools.bounded_projection import (
    project_bounded_items,
    sha256_json,
)

ProactiveQueryResource = Literal[
    "attention",
    "initiative",
    "reachability",
]
def _service_actor(tool: BaseTool | BaseAction):
    from ..service.registry import get_life_engine_service

    service = get_life_engine_service()
    if service is None:
        raise RuntimeError("LifeEngineServiceUnavailable")
    stream_id = str(tool.get_current_stream_id() or "").strip()
    registry = service.consciousness_registry
    instance = registry.get_for_stream(stream_id) if stream_id else None
    if instance is None and str(
        getattr(tool, "_runtime_task_name", "") or ""
    ).strip() == "core":
        instance = registry.get("chat_global")
    if instance is None or not instance.is_active:
        raise PermissionError("ProactiveActorIsNotActive")
    return service, str(instance.instance_id)


def _source_occurrence(tool: BaseTool | BaseAction, *, personal_opportunity: bool = False) -> str:
    bound = str(
        getattr(tool, "_life_source_occurrence_id", "") or ""
    ).strip()
    if bound:
        return bound
    if personal_opportunity:
        extra = getattr(tool.trigger_message, "extra", None)
        if isinstance(extra, dict):
            occurrence = str(extra.get("personal_opportunity_occurrence_id") or "").strip()
            if occurrence:
                return occurrence
    message_id = str(getattr(tool.trigger_message, "message_id", "") or "").strip()
    if message_id:
        return f"message:{message_id}"
    tool_call_id = str(getattr(tool, "_tool_call_id", "") or "").strip()
    if tool_call_id:
        return f"tool-call:{tool_call_id}"
    raise RuntimeError("ProactiveSourceOccurrenceRequired")


def _turn_scope_source_instance_id(extra: object) -> str:
    """Read instance attribution already written onto this turn's trigger extra."""

    if not isinstance(extra, dict):
        return ""
    turn_scope = extra.get("life_turn_scope")
    if not isinstance(turn_scope, dict):
        turn_scope = {}
    return str(
        extra.get("source_instance_id")
        or extra.get("consciousness_instance_id")
        or turn_scope.get("source_instance_id")
        or turn_scope.get("consciousness_instance_id")
        or ""
    ).strip()


def _source_instance(tool: BaseTool | BaseAction, actor: str) -> str:
    bound = str(
        getattr(tool, "_life_source_instance_id", "") or ""
    ).strip()
    if bound:
        return bound
    trigger = tool.trigger_message
    extra = getattr(trigger, "extra", {}) or {}
    explicit = str(
        getattr(trigger, "source_instance_id", "")
        or _turn_scope_source_instance_id(extra)
        or ""
    ).strip()
    if explicit:
        return explicit
    task_name = str(getattr(tool, "_runtime_task_name", "") or "").strip()
    stream_id = str(tool.get_current_stream_id() or "").strip()
    if task_name == "core" and stream_id == "chat_global" and actor == "chat_global":
        return actor
    raise RuntimeError("ProactiveSourceInstanceRequired")


def _decision_occurrence(tool: BaseTool | BaseAction, source: str | None = None) -> str:
    tool_call_id = str(getattr(tool, "_tool_call_id", "") or "").strip()
    if not tool_call_id:
        raise RuntimeError("ProactiveToolCallIdentityRequired")
    if source is None:
        source = _source_occurrence(tool)
    digest = hashlib.sha256(
        f"{tool_call_id}\0{tool.get_current_stream_id()}\0{source}".encode()
    ).hexdigest()
    return f"proactive:decision:{digest}"


def _occurred_at(tool: BaseTool | BaseAction) -> str:
    bound = str(getattr(tool, "_life_source_occurred_at", "") or "").strip()
    if bound:
        parsed = datetime.fromisoformat(bound)
        if parsed.tzinfo is None:
            raise RuntimeError("ProactiveSourceTimeMustIncludeTimezone")
        return parsed.astimezone(UTC).isoformat()
    value = getattr(tool.trigger_message, "time", None)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, UTC).isoformat()
    if isinstance(value, datetime):
        parsed = value if value.tzinfo else value.replace(tzinfo=UTC)
        return parsed.astimezone(UTC).isoformat()
    raise RuntimeError("ProactiveSourceTimeRequired")


class LifeEngineProactiveQueryTool(BaseTool):
    """Read one bounded projection without making a subject decision."""

    tool_name = "nucleus_proactive_query"
    tool_description = (
        "reachability 查已登记联系人和会话，可作为定向发送的目标。"
        "attention 和 initiative 可只读回查旧的持续关注与意向。"
        "读取、未读取、忽略都不会改变任何状态，也不代表重要性。"
        "record_id 留空时列出有界索引；填写后读取该记录。"
    )
    chatter_allow: ClassVar[list[str]] = ["life_engine_internal", "life_chatter"]

    async def execute(
        self,
        resource: Annotated[
            ProactiveQueryResource,
            "attention / initiative / reachability",
        ],
        record_id: Annotated[
            str,
            "可选完整 thread_id/seed_id；留空返回列表",
        ] = "",
        include_inactive: Annotated[
            bool,
            "是否包含 closed/released 历史记录",
        ] = False,
        audience_ref: Annotated[
            str,
            "reachability 可选对象引用；不得填写昵称猜测",
        ] = "",
        continuation: Annotated[str, "上一页 continuation"] = "",
        offset_bytes: Annotated[
            int,
            "attention 精确正文读取的 UTF-8 字节偏移",
        ] = 0,
        max_bytes: Annotated[int | None, "本次投影字节预算"] = None,
    ) -> tuple[bool, str | dict[str, object]]:
        try:
            service, actor = _service_actor(self)
            if resource not in {
                "attention",
                "initiative",
                "reachability",
            }:
                raise ValueError("unsupported proactive query resource")
            identity = str(record_id or "").strip()
            budget = int(max_bytes or 16 * 1024)
            if resource == "attention":
                if not identity:
                    budget = max(
                        ATTENTION_THREAD_MIN_PAGE_BYTES,
                        min(budget, ATTENTION_THREAD_MAX_PAGE_BYTES),
                    )
                    statuses = (
                        ("open", "paused", "closed")
                        if include_inactive
                        else ("open", "paused")
                    )
                    page = await service.page_attention_threads(
                        AttentionThreadPageQuery(
                            statuses=statuses,
                            continuation=continuation,
                            limit=32,
                            max_bytes=budget,
                            projection_kind="proactive_query",
                            focus_instance_id=actor,
                        )
                    )
                    return True, {
                        "resource": "attention",
                        "content": page.content,
                        "source_frontier": page.source_frontier,
                        "projection_sha256": page.projection_sha256,
                        "delivered_bytes": page.delivered_bytes,
                        "omitted_count": page.omitted_count,
                        "continuation": page.continuation,
                    }
                view = await service.proactive_authority.get_attention(identity)
                if view is None:
                    raise ValueError("attention thread does not exist")
                chunk = await service.proactive_authority.read_attention_statement(
                    view.statement_event_id,
                    offset_bytes=max(0, int(offset_bytes)),
                    max_bytes=max(256, min(budget, 256 * 1024)),
                )
                return True, {
                    "resource": "attention",
                    "thread_id": view.thread_id,
                    "status": view.status,
                    "revision": view.revision,
                    "statement_event_id": view.statement_event_id,
                    "statement_sha256": chunk.statement_sha256,
                    "offset_bytes": chunk.offset_bytes,
                    "next_offset_bytes": chunk.next_offset_bytes,
                    "total_bytes": chunk.total_bytes,
                    "content": chunk.content,
                    "complete": chunk.complete,
                }

            if resource == "initiative":
                if identity:
                    view = await service.get_initiative_seed(identity)
                    if view is None:
                        raise ValueError("initiative seed does not exist")
                    return True, project_initiative_seed_content(
                        view,
                        continuation=continuation,
                        max_bytes=max_bytes,
                    )
                views = await service.list_initiative_seeds(
                    include_released=include_inactive
                )
                items = [initiative_seed_summary(view) for view in views]
                return True, project_bounded_items(
                    projection_name="proactive-initiative-list",
                    task_name=getattr(self, "_runtime_task_name", ""),
                    requested_max_bytes=max_bytes,
                    binding={"include_released": include_inactive},
                    frontier={"count": len(items), "sha256": sha256_json(items)},
                    base_payload={"resource": "initiative"},
                    items_key="seeds",
                    items=items,
                    item_refs=[
                        f"{item['seed_id']}:revision:{item['revision']}"
                        for item in items
                    ],
                    continuation=continuation,
                )

            surfaces = await load_reachable_surfaces()
            audience = str(audience_ref or "").strip()
            if audience:
                surfaces = tuple(
                    item for item in surfaces if item.audience_ref == audience
                )
            items = [item.public_projection() for item in surfaces]
            return True, project_bounded_items(
                projection_name="proactive-reachability",
                task_name=getattr(self, "_runtime_task_name", ""),
                requested_max_bytes=max_bytes,
                binding={"audience_ref": audience},
                frontier={"count": len(items), "sha256": sha256_json(items)},
                base_payload={
                    "resource": "reachability",
                    "ordering": "stable_identity_not_salience",
                    "decision_made": False,
                },
                items_key="surfaces",
                items=items,
                item_refs=[item["surface_ref"] for item in items],
                continuation=continuation,
            )
        except (
            KeyError,
            OSError,
            PermissionError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as exc:
            return False, {
                "error": type(exc).__name__,
                "error_message": str(exc),
                "operation": "proactive_query",
                "mutated": False,
            }


PROACTIVE_TOOLS = [LifeEngineProactiveQueryTool]

__all__ = [
    "PROACTIVE_TOOLS",
    "LifeEngineProactiveQueryTool",
    "ProactiveQueryResource",
]
