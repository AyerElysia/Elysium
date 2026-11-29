"""Read-only legacy history queries and stable attribution used by directed sending."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from plugins.life_engine.attention_threads import AttentionThreadCommand
from plugins.life_engine.proactive.runtime import open_local_proactive_runtime
from plugins.life_engine.proactive.tools import (
    PROACTIVE_TOOLS,
    LifeEngineProactiveQueryTool,
    _decision_occurrence,
    _service_actor,
    _source_instance,
)
from src.core.models.message import Message


class _Registry:
    def __init__(self, *, active: bool = True) -> None:
        self._active = active

    def get_for_stream(self, stream_id: str) -> object | None:
        if stream_id not in {"stream:proactive", "chat_global"}:
            return None
        return SimpleNamespace(instance_id="chat_global", is_active=self._active)

    def get(self, instance_id: str) -> object | None:
        if instance_id != "chat_global":
            return None
        return SimpleNamespace(instance_id=instance_id, is_active=self._active)


async def _active(instance_id: str) -> bool:
    return instance_id == "chat_global"


def _config() -> SimpleNamespace:
    return SimpleNamespace(
        local_database_path="runtime/proactive/proactive.sqlite3",
        local_authority_state_path="runtime/proactive/authority.json",
        authority_lease_seconds=30,
        authority_renew_interval_seconds=5,
    )


def _bind(tool: object, *, tool_call_id: str) -> None:
    tool._bind_runtime_context(  # type: ignore[attr-defined]
        stream_id="stream:proactive",
        message=Message(
            message_id="message:proactive:1",
            time=1785960000.0,
            stream_id="stream:proactive",
        ),
        tool_call_id=tool_call_id,
    )
    tool._life_source_occurrence_id = "life:event:proactive:1"
    tool._life_source_occurred_at = "2026-08-23T12:00:00+00:00"
    tool._life_source_instance_id = "chat_global"


@pytest.mark.asyncio
async def test_query_reads_legacy_attention_without_writing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = await open_local_proactive_runtime(
        workspace_path=tmp_path,
        config=_config(),
        validate_active_actor=_active,
    )
    service = SimpleNamespace(
        consciousness_registry=_Registry(),
        proactive_authority=runtime.authority,
        page_attention_threads=runtime.authority.page_attention,
        list_initiative_seeds=runtime.authority.list_initiatives,
        get_initiative_seed=runtime.authority.get_initiative,
    )
    monkeypatch.setattr(
        "plugins.life_engine.service.registry.get_life_engine_service",
        lambda: service,
    )
    query = LifeEngineProactiveQueryTool(SimpleNamespace())
    _bind(query, tool_call_id="call:proactive:query")

    try:
        old = await runtime.authority.decide_attention(AttentionThreadCommand(
            occurrence_id="proactive:legacy-attention",
            thread_id="attention:thread:legacy",
            action="open",
            actor_consciousness_instance_id="chat_global",
            source_instance_id="chat_global",
            source_occurrence_ids=("life:event:legacy",),
            causation_occurrence_id="life:event:legacy",
            expected_revision=0,
            public_statement="历史状态。",
            occurred_at="2026-08-23T12:00:00+00:00",
        ))
        ok, projection = await query.execute(resource="attention")

        assert ok and isinstance(projection, dict)
        assert projection["resource"] == "attention"
        assert old.thread_id in str(projection["content"])
        events = await runtime.authority.attention_event_page(old.thread_id)
        assert len(events.items) == 1
    finally:
        await runtime.close()


def test_proactive_tool_exposes_history_and_reachability_only() -> None:
    assert PROACTIVE_TOOLS == [LifeEngineProactiveQueryTool]
    schema = LifeEngineProactiveQueryTool.to_schema()["function"]["parameters"]
    assert set(schema["properties"]["resource"]["enum"]) == {
        "attention", "initiative", "reachability",
    }


def test_decision_identity_is_content_independent_and_source_bound() -> None:
    tool = SimpleNamespace(
        _tool_call_id="call:stable",
        _life_source_occurrence_id="life:event:stable",
        get_current_stream_id=lambda: "stream:proactive",
    )
    first = _decision_occurrence(tool)  # type: ignore[arg-type]
    tool.unrelated_mutable_content = "这不会改变 occurrence"
    assert _decision_occurrence(tool) == first  # type: ignore[arg-type]

    tool._life_source_occurrence_id = "life:event:other"
    assert _decision_occurrence(tool) != first  # type: ignore[arg-type]


def test_unknown_surface_cannot_borrow_chat_global_actor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SimpleNamespace(consciousness_registry=_Registry())
    monkeypatch.setattr(
        "plugins.life_engine.service.registry.get_life_engine_service",
        lambda: service,
    )
    tool = SimpleNamespace(
        get_current_stream_id=lambda: "unknown:surface",
        _runtime_task_name="life_chatter",
    )
    with pytest.raises(PermissionError, match="ProactiveActorIsNotActive"):
        _service_actor(tool)  # type: ignore[arg-type]


def test_source_instance_never_defaults_to_actor_outside_core_heartbeat() -> None:
    tool = SimpleNamespace(
        _life_source_instance_id="",
        trigger_message=SimpleNamespace(extra={}),
        _runtime_task_name="life_chatter",
        get_current_stream_id=lambda: "stream:proactive",
    )
    with pytest.raises(RuntimeError, match="ProactiveSourceInstanceRequired"):
        _source_instance(tool, "chat_global")  # type: ignore[arg-type]


def test_source_instance_reads_nested_life_turn_scope() -> None:
    tool = SimpleNamespace(
        _life_source_instance_id="",
        trigger_message=SimpleNamespace(
            extra={
                "life_turn_scope": {
                    "consciousness_instance_id": "chat_global",
                    "stream_id": "kook-stream",
                }
            }
        ),
        _runtime_task_name="life_chatter",
        get_current_stream_id=lambda: "kook-stream",
    )
    assert _source_instance(tool, "chat_global") == "chat_global"  # type: ignore[arg-type]


def test_heartbeat_source_time_prefers_timestamp_over_missing_occurred_at() -> None:
    from plugins.life_engine.service.core import LifeEngineService

    event = SimpleNamespace(timestamp="2026-09-03T01:00:00+08:00")
    assert (
        LifeEngineService._heartbeat_source_occurred_at(event)
        == "2026-09-03T01:00:00+08:00"
    )
    assert LifeEngineService._heartbeat_source_occurred_at(
        SimpleNamespace(occurred_at="2026-09-03T02:00:00+00:00")
    ) == "2026-09-03T02:00:00+00:00"
    fallback = LifeEngineService._heartbeat_source_occurred_at(SimpleNamespace())
    assert fallback.endswith("+00:00") or fallback.endswith("+08:00") or "+" in fallback
