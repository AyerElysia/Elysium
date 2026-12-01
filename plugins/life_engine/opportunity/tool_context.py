"""Bind live actor and immutable turn provenance for dedicated Session tools."""

from __future__ import annotations

import hashlib
from typing import Any

from src.app.plugin_system.base import BaseTool


def _service_actor(tool: BaseTool) -> tuple[Any, str]:
    from ..service.registry import get_life_engine_service

    service = get_life_engine_service()
    if service is None:
        raise RuntimeError("LifeEngineServiceUnavailable")
    stream_id = str(tool.get_current_stream_id() or "").strip()
    registry = service.consciousness_registry
    instance = registry.get_for_stream(stream_id) if stream_id else None
    if (
        instance is None
        and stream_id == "chat_global"
        and str(getattr(tool, "_runtime_task_name", "") or "").strip() == "core"
    ):
        instance = registry.get("chat_global")
    if instance is None or not instance.is_active:
        raise PermissionError("OpportunityActorIsNotActive")
    return service, str(instance.instance_id)


def _source_occurrence(tool: BaseTool) -> str:
    bound = str(getattr(tool, "_life_source_occurrence_id", "") or "").strip()
    if bound:
        return bound
    message_id = str(getattr(tool.trigger_message, "message_id", "") or "").strip()
    if message_id:
        return f"message:{message_id}"
    tool_call_id = str(getattr(tool, "_tool_call_id", "") or "").strip()
    if tool_call_id:
        return f"tool-call:{tool_call_id}"
    raise RuntimeError("OpportunitySourceOccurrenceRequired")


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


def _source_instance(tool: BaseTool, actor: str) -> str:
    bound = str(getattr(tool, "_life_source_instance_id", "") or "").strip()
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
    raise RuntimeError("OpportunitySourceInstanceRequired")


def _decision_occurrence(tool: BaseTool) -> str:
    tool_call_id = str(getattr(tool, "_tool_call_id", "") or "").strip()
    if not tool_call_id:
        raise RuntimeError("OpportunityToolCallIdentityRequired")
    source = _source_occurrence(tool)
    digest = hashlib.sha256(
        f"{tool_call_id}\0{tool.get_current_stream_id()}\0{source}".encode()
    ).hexdigest()
    return f"opportunity:decision:{digest}"

