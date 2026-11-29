"""Exercise actual main-Session admission around a local model-window rejection."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins.life_engine.core import chatter as chatter_core
from plugins.life_engine.core.chatter import LifeChatter, _Phase, _WorkflowRuntime
from plugins.life_engine.core.context_stewardship import install_context_budget_guard
from src.core.components.base.chatter import Wait
from src.kernel.llm import ROLE, LLMPayload, Text, ToolCall
from src.kernel.llm.context import LLMContextManager
from test.plugins.life_engine.test_chatter_router_disabled import (
    _chatter,
    _disabled_config,
    _message,
    _stream,
)

_PREFIX = "Fixture system prefix"
_PENDING = "待处理的原始消息\n保留这行"
_OLD = "Fixture completed predecessor " * 90
_SUFFIX = "Fixture fresh transient context"


def _exact_texts(payloads: list[LLMPayload]) -> list[str]:
    return [
        part.text
        for payload in payloads
        for part in payload.content
        if isinstance(part, Text)
    ]


@pytest.mark.parametrize("recovery", ["fits", "no-candidate", "still-overflow"])
async def test_initial_window_rejection_rebuilds_pending_input_at_most_once(
    monkeypatch, recovery,
) -> None:
    LifeChatter.reset_global_runtime()
    chatter = _chatter(_disabled_config())
    stream = _stream()
    unread = _message(_PENDING)
    pending = [unread]
    flushed = []
    settled = [
        LLMPayload(ROLE.SYSTEM, Text(_PREFIX)),
        LLMPayload(ROLE.USER, Text(_OLD)),
        LLMPayload(ROLE.ASSISTANT, Text("Fixture complete assistant reply")),
    ]
    compacted = [
        settled[0],
        LLMPayload(ROLE.USER, Text("Fixture checkpoint anchor")),
        LLMPayload(ROLE.ASSISTANT, Text(
            _OLD[:1650] if recovery == "still-overflow" else "Fixture saved continuity"
        )),
    ]

    class Request:
        def __init__(self):
            self.model_set = [{"model_identifier": "fixture", "max_context": 1600}]
            self.call_list = []
            self.message = ""
            self.payloads = deepcopy(settled)
            self.windows = []
            self.context_manager = LLMContextManager()
            install_context_budget_guard(self)

        def add_payload(self, payload):
            self.payloads.append(payload)

        async def send(self, *, stream=False):
            assert stream is False and not flushed
            self.windows.append(deepcopy(self.payloads))
            self.context_manager.maybe_trim(
                self.payloads,
                max_token_budget=1600,
                token_counter=lambda items: sum(map(len, _exact_texts(items))),
            )
            self.call_list = [ToolCall("fixture-pass", "action-life_pass_and_wait", {})]
            self.add_payload(LLMPayload(ROLE.ASSISTANT, self.call_list))
            return self

        def __await__(self):
            async def done():
                return self

            return done().__await__()

    request = Request()
    runtime = _WorkflowRuntime(
        response=request,
        phase=_Phase.WAIT_USER,
        history_merged=True,
        unreads=[],
        cross_round_seen_signatures=set(),
        unread_msgs_to_flush=[],
    )
    LifeChatter._GLOBAL_RUNTIME = runtime
    LifeChatter._GLOBAL_USABLE_MAP = {}

    async def fetch_unreads():
        return [], list(pending)

    async def flush_unreads(messages):
        flushed.extend(messages)
        pending.clear()

    async def author(history, *, following_user_turn, **_kwargs):
        assert following_user_turn is True
        assert history == settled
        assert _PENDING not in "".join(_exact_texts(history))
        assert _SUFFIX not in "".join(_exact_texts(history))
        if recovery == "no-candidate":
            return None
        return SimpleNamespace(
            payloads=deepcopy(compacted),
            checkpoint_id="fixture-checkpoint",
            revision=1,
            released_groups=[object()],
            before_utf8_bytes=2500,
            after_utf8_bytes=30,
        )

    committed_windows = []

    async def record_commit(snapshot):
        committed_windows.append(deepcopy(snapshot.payloads))

    authoring = AsyncMock(side_effect=author)
    save = AsyncMock(side_effect=record_commit)
    manager = SimpleNamespace(activate_stream=AsyncMock(return_value=stream))
    monkeypatch.setattr("src.core.managers.stream_manager.get_stream_manager", lambda: manager)
    monkeypatch.setattr(chatter_core, "projected_context_pressure", lambda *_a, **_k: False)
    monkeypatch.setattr(chatter_core, "managed_compaction_prefix_identity", lambda *_a, **_k: "settled")
    monkeypatch.setattr(chatter_core, "prepare_managed_context_compaction", authoring)
    monkeypatch.setattr(chatter, "fetch_unreads", fetch_unreads)
    monkeypatch.setattr(chatter, "flush_unreads", flush_unreads)
    monkeypatch.setattr(chatter, "_build_chat_system_prompt", AsyncMock(return_value=_PREFIX))
    monkeypatch.setattr(chatter, "_build_dynamic_context_text", AsyncMock(return_value=(_SUFFIX, 0)))
    monkeypatch.setattr(chatter, "_verify_checkpoint_archives", AsyncMock())
    monkeypatch.setattr(chatter, "_collect_completed_background_agent_results", AsyncMock())
    monkeypatch.setattr(chatter, "_save_rolling_context_snapshot", save)
    monkeypatch.setattr(
        "src.kernel.concurrency.get_watchdog",
        lambda: SimpleNamespace(feed_dog=lambda _stream_id: None),
    )

    execution = chatter.execute()
    try:
        result = await asyncio.wait_for(anext(execution), timeout=2.0)
        assert isinstance(result, Wait) and result.time is None
        assert runtime.phase == _Phase.WAIT_USER
        authoring.assert_awaited_once()
        assert unread.content == _PENDING
        expected_attempts = 1 if recovery == "no-candidate" else 2
        assert len(request.windows) == expected_attempts
        first_input = request.windows[0][-1]
        assert first_input.role == ROLE.USER
        assert _PENDING in "".join(_exact_texts([first_input]))
        assert sum(_SUFFIX in text for text in _exact_texts([first_input])) == 1
        if expected_attempts == 2:
            assert request.windows[1][-1] == first_input
            committed = committed_windows[0]
            assert committed == compacted
            assert _PENDING not in "".join(_exact_texts(committed))
        else:
            save.assert_not_awaited()
        if recovery == "fits":
            assert flushed == [unread] and not pending
        else:
            assert save.await_count == (1 if recovery == "still-overflow" else 0)
            assert not flushed and pending == [unread]
            assert runtime.unreads == [unread]
            assert request.payloads == (settled if recovery == "no-candidate" else compacted)
    finally:
        await execution.aclose()
        LifeChatter.reset_global_runtime()
