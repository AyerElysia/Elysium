from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from src.core.components.base.chatter import Success, Wait, WaitResumeEvent
from src.core.transport.distribution.loop import run_chat_stream
from src.core.transport.distribution.stream_loop_manager import StreamLoopManager


async def _two_ticks(*_args, **_kwargs):
    """产出两个 Tick 供 run_chat_stream 消费。"""
    yield SimpleNamespace(stream_id="stream-001", tick_count=1)
    yield SimpleNamespace(stream_id="stream-001", tick_count=2)


async def test_on_chatter_step_continue_false_skips_current_tick_then_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """continue=False 仅跳过当前 Tick，下一 Tick 允许继续执行。"""
    stream_id = "stream-001"

    message = SimpleNamespace(sender_id="u1")
    context = SimpleNamespace(
        unread_messages=[message],
        is_chatter_processing=False,
        triggering_user_id=None,
        stream_loop_task=None,
    )

    step_call_count = 0

    async def chatter_generator():
        nonlocal step_call_count
        while True:
            step_call_count += 1
            yield Success(message="ok")

    chatter = SimpleNamespace(execute=lambda: chatter_generator())
    chatter_manager = SimpleNamespace(
        get_chatter_by_stream=lambda _sid: chatter,
        get_or_create_chatter_for_stream=lambda *_args, **_kwargs: chatter,
    )

    publish_event_mock = AsyncMock(
        side_effect=[
            {
                "decision": "SUCCESS",
                "params": {
                    "stream_id": stream_id,
                    "context": context,
                    "tick": SimpleNamespace(stream_id=stream_id, tick_count=1),
                    "chatter_gene": None,
                    "continue": False,
                },
            },
            {
                "decision": "SUCCESS",
                "params": {
                    "stream_id": stream_id,
                    "context": context,
                    "tick": SimpleNamespace(stream_id=stream_id, tick_count=2),
                    "chatter_gene": None,
                    "continue": True,
                },
            },
            {"decision": "SUCCESS", "params": {}},
        ]
    )
    event_manager = SimpleNamespace(publish_event=publish_event_mock)

    monkeypatch.setattr("src.core.transport.distribution.loop.conversation_loop", _two_ticks)
    monkeypatch.setattr(
        "src.core.transport.distribution.loop.get_core_config",
        lambda: SimpleNamespace(bot=SimpleNamespace(stream_step_timeout=60.0)),
    )
    monkeypatch.setattr(
        "src.core.managers.get_chatter_manager",
        lambda: chatter_manager,
    )
    monkeypatch.setattr(
        "src.core.managers.get_event_manager",
        lambda: event_manager,
    )
    monkeypatch.setattr(
        "src.core.transport.distribution.loop.get_watchdog",
        lambda: SimpleNamespace(
            feed_dog=lambda stream_id: None,
            unregister_stream=lambda stream_id: None,
        ),
    )

    async def _get_context(_stream_id: str):
        if context.stream_loop_task is None:
            context.stream_loop_task = asyncio.current_task()
        return context

    manager = cast(
        StreamLoopManager,
        SimpleNamespace(
            is_running=True,
            _chatter_genes={},
            _wait_states={},
            _stats={"total_failures": 0, "total_process_cycles": 0},
            _get_stream_context=_get_context,
            _flush_cached_messages_to_unread=AsyncMock(return_value=[]),
            _wait_state_check=lambda _stream_id, _context: True,
            _message_buffer_check=lambda _stream_id, _context: True,
        ),
    )

    await run_chat_stream(stream_id=stream_id, manager=manager)

    assert publish_event_mock.await_count == 3
    assert step_call_count == 1
    assert manager._stats["total_process_cycles"] == 1
    assert manager._stats["total_failures"] == 0


async def test_run_chat_stream_times_out_stuck_chatter_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chatter 单步卡住时，应由步骤级超时打断并清理生成器状态。"""
    stream_id = "stream-timeout"

    async def _one_tick(*_args, **_kwargs):
        yield SimpleNamespace(stream_id=stream_id, tick_count=1)

    message = SimpleNamespace(sender_id="u1")
    context = SimpleNamespace(
        unread_messages=[message],
        is_chatter_processing=False,
        triggering_user_id=None,
        stream_loop_task=None,
    )

    async def chatter_generator():
        await asyncio.Future()
        yield Success(message="never")

    chatter = SimpleNamespace(execute=lambda: chatter_generator())
    chatter_manager = SimpleNamespace(
        get_chatter_by_stream=lambda _sid: chatter,
        get_or_create_chatter_for_stream=lambda *_args, **_kwargs: chatter,
    )
    event_manager = SimpleNamespace(
        publish_event=AsyncMock(
            return_value={
                "decision": "SUCCESS",
                "params": {
                    "stream_id": stream_id,
                    "context": context,
                    "tick": SimpleNamespace(stream_id=stream_id, tick_count=1),
                    "chatter_gene": None,
                    "continue": True,
                },
            }
        )
    )

    monkeypatch.setattr("src.core.transport.distribution.loop.conversation_loop", _one_tick)
    monkeypatch.setattr(
        "src.core.transport.distribution.loop.get_core_config",
        lambda: SimpleNamespace(bot=SimpleNamespace(stream_step_timeout=0.01)),
    )
    monkeypatch.setattr(
        "src.core.managers.get_chatter_manager",
        lambda: chatter_manager,
    )
    monkeypatch.setattr(
        "src.core.managers.get_event_manager",
        lambda: event_manager,
    )
    monkeypatch.setattr(
        "src.core.transport.distribution.loop.get_watchdog",
        lambda: SimpleNamespace(
            feed_dog=lambda stream_id: None,
            unregister_stream=lambda stream_id: None,
        ),
    )

    async def _get_context(_stream_id: str):
        if context.stream_loop_task is None:
            context.stream_loop_task = asyncio.current_task()
        return context

    manager = cast(
        StreamLoopManager,
        SimpleNamespace(
            is_running=True,
            _chatter_genes={},
            _wait_states={},
            _stats={"total_failures": 0, "total_process_cycles": 0},
            _get_stream_context=_get_context,
            _flush_cached_messages_to_unread=AsyncMock(return_value=[]),
            _wait_state_check=lambda _stream_id, _context: True,
            _message_buffer_check=lambda _stream_id, _context: True,
        ),
    )

    await asyncio.wait_for(run_chat_stream(stream_id=stream_id, manager=manager), timeout=0.2)

    assert manager._stats["total_failures"] == 1
    assert manager._stats["total_process_cycles"] == 0
    assert manager._chatter_genes == {}
    assert context.is_chatter_processing is False


async def test_run_chat_stream_sends_timer_resume_event_to_waiting_generator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wait(seconds) 到期后，驱动器应通过 asend 将 timer 恢复事件送回生成器。"""
    stream_id = "stream-wait-resume"
    received_events: list[WaitResumeEvent | None] = []

    async def _one_tick(*_args, **_kwargs):
        yield SimpleNamespace(stream_id=stream_id, tick_count=1)

    async def chatter_generator():
        resume_event = yield Wait(time=0.0)
        received_events.append(resume_event)
        yield Success(message="ok")

    chatter_gene = chatter_generator()
    first_wait = await anext(chatter_gene)
    assert isinstance(first_wait, Wait)

    context = SimpleNamespace(
        unread_messages=[],
        is_chatter_processing=False,
        triggering_user_id=None,
        stream_loop_task=None,
    )

    event_manager = SimpleNamespace(
        publish_event=AsyncMock(
            return_value={
                "decision": "SUCCESS",
                "params": {
                    "stream_id": stream_id,
                    "context": context,
                    "tick": SimpleNamespace(stream_id=stream_id, tick_count=1),
                    "chatter_gene": chatter_gene,
                    "continue": True,
                },
            }
        )
    )

    monkeypatch.setattr("src.core.transport.distribution.loop.conversation_loop", _one_tick)
    monkeypatch.setattr(
        "src.core.transport.distribution.loop.get_core_config",
        lambda: SimpleNamespace(bot=SimpleNamespace(stream_step_timeout=60.0)),
    )
    monkeypatch.setattr(
        "src.core.managers.get_chatter_manager",
        lambda: SimpleNamespace(),
    )
    monkeypatch.setattr(
        "src.core.managers.get_event_manager",
        lambda: event_manager,
    )
    monkeypatch.setattr(
        "src.core.transport.distribution.loop.get_watchdog",
        lambda: SimpleNamespace(
            feed_dog=lambda stream_id=None, **_kwargs: None,
            unregister_stream=lambda stream_id=None, **_kwargs: None,
        ),
    )

    manager = StreamLoopManager()
    manager.is_running = True
    manager._chatter_genes[stream_id] = chatter_gene
    manager._wait_states[stream_id] = (first_wait, 0.0, 0)

    async def _get_context(_stream_id: str):
        if context.stream_loop_task is None:
            context.stream_loop_task = asyncio.current_task()
        return context

    manager._get_stream_context = _get_context  # type: ignore[method-assign]
    manager._flush_cached_messages_to_unread = AsyncMock(return_value=[])  # type: ignore[method-assign]
    manager._message_buffer_check = lambda _stream_id, _context: True  # type: ignore[method-assign]

    await run_chat_stream(stream_id=stream_id, manager=manager)

    assert len(received_events) == 1
    assert received_events[0] is not None
    assert received_events[0].source == "timer"
    assert manager._stats["total_process_cycles"] == 1


async def test_run_chat_stream_keeps_timer_resume_event_across_message_buffer_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """timer 恢复事件不应在消息缓冲跳过当前 tick 时丢失。"""
    stream_id = "stream-wait-buffered-resume"
    received_events: list[WaitResumeEvent | None] = []

    async def _buffer_ticks(*_args, **_kwargs):
        yield SimpleNamespace(stream_id=stream_id, tick_count=1)
        yield SimpleNamespace(stream_id=stream_id, tick_count=2)

    async def chatter_generator():
        resume_event = yield Wait(time=0.0)
        received_events.append(resume_event)
        yield Success(message="ok")

    chatter_gene = chatter_generator()
    first_wait = await anext(chatter_gene)
    assert isinstance(first_wait, Wait)

    context = SimpleNamespace(
        unread_messages=[],
        is_chatter_processing=False,
        triggering_user_id=None,
        stream_loop_task=None,
    )

    event_manager = SimpleNamespace(
        publish_event=AsyncMock(
            return_value={
                "decision": "SUCCESS",
                "params": {
                    "stream_id": stream_id,
                    "context": context,
                    "tick": SimpleNamespace(stream_id=stream_id, tick_count=2),
                    "chatter_gene": chatter_gene,
                    "continue": True,
                },
            }
        )
    )

    monkeypatch.setattr("src.core.transport.distribution.loop.conversation_loop", _buffer_ticks)
    monkeypatch.setattr(
        "src.core.transport.distribution.loop.get_core_config",
        lambda: SimpleNamespace(bot=SimpleNamespace(stream_step_timeout=60.0)),
    )
    monkeypatch.setattr(
        "src.core.managers.get_chatter_manager",
        lambda: SimpleNamespace(),
    )
    monkeypatch.setattr(
        "src.core.managers.get_event_manager",
        lambda: event_manager,
    )
    monkeypatch.setattr(
        "src.core.transport.distribution.loop.get_watchdog",
        lambda: SimpleNamespace(
            feed_dog=lambda stream_id=None, **_kwargs: None,
            unregister_stream=lambda stream_id=None, **_kwargs: None,
        ),
    )

    manager = StreamLoopManager()
    manager.is_running = True
    manager._chatter_genes[stream_id] = chatter_gene
    manager._wait_states[stream_id] = (first_wait, 0.0, 0)

    async def _get_context(_stream_id: str):
        if context.stream_loop_task is None:
            context.stream_loop_task = asyncio.current_task()
        return context

    buffer_results = iter([False, True])

    manager._get_stream_context = _get_context  # type: ignore[method-assign]
    manager._flush_cached_messages_to_unread = AsyncMock(return_value=[])  # type: ignore[method-assign]
    manager._message_buffer_check = lambda _stream_id, _context: next(buffer_results)  # type: ignore[method-assign]

    await run_chat_stream(stream_id=stream_id, manager=manager)

    assert len(received_events) == 1
    assert received_events[0] is not None
    assert received_events[0].source == "timer"
    assert manager._stats["total_process_cycles"] == 1


async def test_run_chat_stream_primes_new_generator_before_resume_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """新建生成器遇到 pending resume_event 时应先预激，再发送恢复事件。"""
    stream_id = "stream-new-generator-resume"
    received_events: list[WaitResumeEvent | None] = []

    async def _one_tick(*_args, **_kwargs):
        yield SimpleNamespace(stream_id=stream_id, tick_count=1)

    async def chatter_generator():
        resume_event = yield Wait(time=0.0)
        received_events.append(resume_event)
        yield Success(message="ok")

    chatter = SimpleNamespace(execute=lambda: chatter_generator())
    context = SimpleNamespace(
        unread_messages=[SimpleNamespace(sender_id="user-1")],
        is_chatter_processing=False,
        triggering_user_id=None,
        stream_loop_task=None,
    )

    event_manager = SimpleNamespace(
        publish_event=AsyncMock(
            return_value={
                "decision": "SUCCESS",
                "params": {
                    "stream_id": stream_id,
                    "context": context,
                    "tick": SimpleNamespace(stream_id=stream_id, tick_count=1),
                    "chatter_gene": None,
                    "continue": True,
                },
            }
        )
    )

    monkeypatch.setattr("src.core.transport.distribution.loop.conversation_loop", _one_tick)
    monkeypatch.setattr(
        "src.core.transport.distribution.loop.get_core_config",
        lambda: SimpleNamespace(bot=SimpleNamespace(stream_step_timeout=60.0)),
    )
    monkeypatch.setattr(
        "src.core.managers.get_chatter_manager",
        lambda: SimpleNamespace(
            get_chatter_by_stream=lambda _stream_id: chatter,
            get_or_create_chatter_for_stream=lambda *_args, **_kwargs: chatter,
        ),
    )
    monkeypatch.setattr(
        "src.core.managers.get_event_manager",
        lambda: event_manager,
    )
    monkeypatch.setattr(
        "src.core.transport.distribution.loop.get_watchdog",
        lambda: SimpleNamespace(
            feed_dog=lambda stream_id=None, **_kwargs: None,
            unregister_stream=lambda stream_id=None, **_kwargs: None,
        ),
    )

    manager = StreamLoopManager()
    manager.is_running = True
    manager._pending_wait_resume_events[stream_id] = WaitResumeEvent(
        source="timer",
        wait_time=0.0,
    )

    async def _get_context(_stream_id: str):
        if context.stream_loop_task is None:
            context.stream_loop_task = asyncio.current_task()
        return context

    manager._get_stream_context = _get_context  # type: ignore[method-assign]
    manager._flush_cached_messages_to_unread = AsyncMock(return_value=[])  # type: ignore[method-assign]
    manager._wait_state_check = lambda _stream_id, _context: True  # type: ignore[method-assign]
    manager._message_buffer_check = lambda _stream_id, _context: True  # type: ignore[method-assign]

    await run_chat_stream(stream_id=stream_id, manager=manager)

    assert len(received_events) == 1
    assert received_events[0] is not None
    assert received_events[0].source == "timer"


async def test_run_chat_stream_replaces_waiting_generator_after_plugin_reload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream_id = "stream-after-plugin-reload"
    unread = SimpleNamespace(sender_id="unread-user")
    context = SimpleNamespace(
        unread_messages=[unread],
        is_chatter_processing=False,
        triggering_user_id=None,
        stream_loop_task=None,
    )
    calls = []

    async def old_generator():
        try:
            calls.append("old started")
            yield Wait(time=3600)
            pytest.fail("pre-reload generator resumed")
        finally:
            calls.append("old closed")

    async def new_generator():
        calls.append("new started")
        yield Success(message="handled existing unread")

    current = SimpleNamespace(execute=old_generator)

    async def ticks(*_args, **_kwargs):
        nonlocal current
        yield SimpleNamespace(stream_id=stream_id, tick_count=1)
        assert stream_id in manager._wait_states
        current = SimpleNamespace(execute=new_generator)
        yield SimpleNamespace(stream_id=stream_id, tick_count=2)

    async def get_context(_stream_id: str):
        if context.stream_loop_task is None:
            context.stream_loop_task = asyncio.current_task()
        return context

    manager = StreamLoopManager()
    manager.is_running = True
    manager._get_stream_context = get_context  # type: ignore[method-assign]
    manager._flush_cached_messages_to_unread = AsyncMock(return_value=[])  # type: ignore[method-assign]
    manager._message_buffer_check = lambda _sid, _context: True  # type: ignore[method-assign]

    monkeypatch.setattr("src.core.transport.distribution.loop.conversation_loop", ticks)
    monkeypatch.setattr(
        "src.core.transport.distribution.loop.get_core_config",
        lambda: SimpleNamespace(bot=SimpleNamespace(stream_step_timeout=60.0)),
    )
    monkeypatch.setattr(
        "src.core.managers.get_chatter_manager",
        lambda: SimpleNamespace(get_chatter_by_stream=lambda _sid: current),
    )
    monkeypatch.setattr(
        "src.core.managers.get_event_manager",
        lambda: SimpleNamespace(publish_event=AsyncMock(return_value={"params": {}})),
    )
    monkeypatch.setattr(
        "src.core.transport.distribution.loop.get_watchdog",
        lambda: SimpleNamespace(feed_dog=lambda **_kwargs: None, unregister_stream=lambda **_kwargs: None),
    )

    await run_chat_stream(stream_id, manager)

    assert calls == ["old started", "old closed", "new started"]
    assert context.unread_messages == [unread]
    assert stream_id not in manager._wait_states
    assert manager._stats["total_failures"] == 0
