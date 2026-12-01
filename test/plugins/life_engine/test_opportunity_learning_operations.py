"""Managed Learning retirement and unmanaged cognitive stages."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import AsyncMock

import pytest

from plugins.life_engine.learning.opportunity_capability import (
    LearningCapabilityReadOnly,
    LearningCapabilityUnavailable,
)
from plugins.life_engine.learning.tools import (
    LifeDistillSkillCandidateTool,
    LifeListInsightsTool,
    LifeProposeKnowledgeCandidateTool,
    LifeReflectNowTool,
    LifeRunIndependentAuditTool,
    LifeRunNextReflectionTool,
)
from plugins.life_engine.service import registry as service_registry


class _ReadStore:
    def list_all(self) -> list[Any]:
        return []

    def list_by_status(self, _status: str) -> list[Any]:
        return []

    def get_stats(self) -> dict[str, int]:
        return {"total": 0}


class _SharedState:
    def __init__(
        self,
        *,
        store: Any,
        skill_store: Any,
        writable: bool = True,
    ) -> None:
        self.initialized = True
        self.closed = False
        self.writable = writable
        self.store = store
        self.skill_store = skill_store
        self.decision_ledger = SimpleNamespace()
        self.contexts: list[Any] = []

    def require_writable(self) -> None:
        if not self.writable:
            raise RuntimeError("SharedLearningProjectionRuntimeReadOnly")

    @contextmanager
    def mutation_context(self, context: Any) -> Iterator[None]:
        self.require_writable()
        self.contexts.append(context)
        yield


def _tool(tool_cls: type[Any], tmp_path: Any) -> Any:
    tool = tool_cls(
        plugin=SimpleNamespace(
            config=SimpleNamespace(
                settings=SimpleNamespace(workspace_path=str(tmp_path))
            )
        )
    )
    tool._bind_runtime_context(
        stream_id="chat_global",
        message=SimpleNamespace(message_id="message:1"),
        tool_call_id="tool:1",
    )
    tool._runtime_task_name = "core"
    tool._life_source_occurrence_id = "source:1"
    tool._life_source_instance_id = "chat_global"
    return tool


def _service(*, writable: bool = True) -> tuple[Any, Any, _SharedState]:
    store = _ReadStore()
    scheduler = SimpleNamespace(
        store=store,
        skill_store=SimpleNamespace(),
        current_subject_revision=AsyncMock(return_value="a" * 64),
        submit_reflection=AsyncMock(return_value=[]),
        flush=AsyncMock(),
        run_next_reflection_once=AsyncMock(return_value=None),
        run_independent_audit_once=AsyncMock(return_value=[]),
        propose_knowledge_candidate_once=AsyncMock(return_value=False),
        distill_skill_candidate_once=AsyncMock(return_value=False),
        _projector_quiesced=False,
    )
    shared = _SharedState(
        store=store,
        skill_store=scheduler.skill_store,
        writable=writable,
    )
    instance = SimpleNamespace(instance_id="chat_global", is_active=True)
    service = SimpleNamespace(
        opportunity_managed=False,
        _opportunity_runtime=None,
        _learning_scheduler=scheduler,
        _shared_learning_state=shared,
        resolve_consciousness_instance=lambda _stream: "chat_global",
        consciousness_registry=SimpleNamespace(get=lambda _actor: instance),
    )
    return service, scheduler, shared


@pytest.mark.parametrize(
    ("runtime_ready", "error"),
    [(False, "OpportunityRuntimeNotReady"), (True, "ManagedLearningOperationsRetired")],
)
async def test_managed_runtime_rejects_legacy_learning_tools(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    runtime_ready: bool,
    error: str,
) -> None:
    service, scheduler, _shared = _service()
    service.opportunity_managed = True
    service._opportunity_runtime = object() if runtime_ready else None
    monkeypatch.setattr(service_registry, "get_life_engine_service", lambda: service)

    with pytest.raises(LearningCapabilityUnavailable, match=error):
        await _tool(LifeListInsightsTool, tmp_path).execute()
    scheduler.submit_reflection.assert_not_awaited()


async def test_reflect_now_completes_inside_the_tracked_call(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, scheduler, _shared = _service()
    scheduler.submit_reflection.return_value = [
        SimpleNamespace(insight_id="insight:1", claim="candidate", category="open")
    ]
    monkeypatch.setattr(service_registry, "get_life_engine_service", lambda: service)

    ok, result = await _tool(LifeReflectNowTool, tmp_path).execute(
        reflection_text="我现在选择认真看这段经历。",
    )

    assert ok is True
    assert "queued" not in result
    assert result["insights_count"] == 1
    scheduler.submit_reflection.assert_awaited_once()
    scheduler.flush.assert_awaited_once_with()
    scheduler.run_next_reflection_once.assert_not_awaited()


async def test_reflect_now_reports_queue_without_claiming_completion(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, scheduler, _shared = _service()
    service._shared_learning_state = None
    scheduler.submit_reflection.return_value = None
    monkeypatch.setattr(service_registry, "get_life_engine_service", lambda: service)

    ok, result = await _tool(LifeReflectNowTool, tmp_path).execute(
        reflection_text="先保留这段经历，冷却后再处理。",
    )

    assert ok is True
    assert result["queued"] is True
    assert result["insights_count"] == 0
    assert "不会自动继续" in result["note"]
    assert "run_next_reflection" in result["note"]
    scheduler.submit_reflection.assert_awaited_once()
    scheduler.flush.assert_awaited_once_with()
    scheduler.run_next_reflection_once.assert_not_awaited()


@pytest.mark.parametrize(
    ("tool_cls", "method_name", "arguments", "expected_action"),
    [
        (
            LifeRunNextReflectionTool,
            "run_next_reflection_once",
            {},
            "run_next_reflection",
        ),
        (
            LifeRunIndependentAuditTool,
            "run_independent_audit_once",
            {"reason": "现在想核对候选"},
            "audit_once",
        ),
        (
            LifeProposeKnowledgeCandidateTool,
            "propose_knowledge_candidate_once",
            {"reason": "现在想整理观察"},
            "propose_knowledge_candidate",
        ),
        (
            LifeDistillSkillCandidateTool,
            "distill_skill_candidate_once",
            {"reason": "现在想整理方法"},
            "distill_skill_candidate",
        ),
    ],
)
async def test_atomic_learning_operation_runs_only_selected_stage(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool_cls: type[Any],
    method_name: str,
    arguments: dict[str, Any],
    expected_action: str,
) -> None:
    service, scheduler, shared = _service()
    scheduler.run_independent_audit_once.return_value = []
    scheduler.propose_knowledge_candidate_once.return_value = True
    scheduler.distill_skill_candidate_once.return_value = True
    monkeypatch.setattr(service_registry, "get_life_engine_service", lambda: service)
    tool = _tool(tool_cls, tmp_path)

    ok, result = await tool.execute(**arguments)

    assert ok is True
    assert result["action"] == expected_action
    getattr(scheduler, method_name).assert_awaited_once_with()
    for other in (
        "run_next_reflection_once",
        "run_independent_audit_once",
        "propose_knowledge_candidate_once",
        "distill_skill_candidate_once",
    ):
        if other != method_name:
            getattr(scheduler, other).assert_not_awaited()
    assert len(shared.contexts) == 1
    assert shared.contexts[0].actor_consciousness_instance_id == "chat_global"
    assert shared.contexts[0].source.endswith(expected_action)


async def test_read_only_projection_allows_observation_but_refuses_cognition(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, scheduler, _shared = _service(writable=False)
    monkeypatch.setattr(service_registry, "get_life_engine_service", lambda: service)

    ok, _result = await _tool(LifeListInsightsTool, tmp_path).execute()
    write_ok, write_result = await _tool(
        LifeRunIndependentAuditTool,
        tmp_path,
    ).execute(reason="不能越过失去的写者租约")
    assert ok is True
    assert write_ok is False
    assert LearningCapabilityReadOnly.__name__ in str(write_result)
    scheduler.run_independent_audit_once.assert_not_awaited()
    assert not (tmp_path / ".life_learning").exists()


async def test_event_only_recorder_does_not_hide_shared_read_projection(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, scheduler, shared = _service(writable=False)
    event_only = SimpleNamespace(projector_owner=False)
    service._learning_scheduler = event_only
    monkeypatch.setattr(service_registry, "get_life_engine_service", lambda: service)

    ok, result = await _tool(LifeListInsightsTool, tmp_path).execute()
    write_ok, write_result = await _tool(
        LifeRunIndependentAuditTool,
        tmp_path,
    ).execute(reason="没有 projector claim 时不能运行认知写入。")

    assert ok is True
    assert result["count"] == 0
    assert write_ok is False
    assert LearningCapabilityReadOnly.__name__ in str(write_result)
    assert shared.store is scheduler.store
