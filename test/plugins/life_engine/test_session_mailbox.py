"""Tests for recipient scope, exact delivery and the internal Chatter wake."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from plugins.life_engine.core.chatter import LifeChatter
from plugins.life_engine.service.session_mailbox import (
    SESSION_MAIL_CHATTER_STREAM_ID,
    SESSION_MAIL_RECEIPT_NAMESPACE,
    SessionMailbox,
    SessionMailConflict,
    SessionMailUnavailable,
    is_session_mail,
    render_session_mail,
)
from plugins.life_engine.storage.event_factory import open_life_event_store
from plugins.life_engine.tools.session_mailbox_tools import (
    LifeEngineSessionMessageTool,
    current_session_name,
)
from src.kernel.llm.context_delivery import EffectiveContextReceipt
from test.plugins.life_engine.test_runtime_state_storage_contract import _local_store


def _mail(**overrides: Any) -> dict[str, Any]:
    return {
        "operation_id": "fixture-tool-call",
        "sender": "heartbeat",
        "recipient": "chatter",
        "content": "synthetic result",
        "source_occurrence_id": "synthetic-source",
        "correlation_id": "synthetic-chain",
        **overrides,
    }


def _receipt(delivery_id: str) -> EffectiveContextReceipt:
    return EffectiveContextReceipt(
        delivery_id=delivery_id,
        exact_present=True,
        expected_utf8_bytes=41,
        effective_utf8_bytes=41,
        expected_sha256="a" * 64,
        effective_sha256="a" * 64,
    )


async def test_idempotent_recipient_scoped_mail_and_reply(tmp_path: Path) -> None:
    async with _local_store(tmp_path) as (runtime, state):
        events = await open_life_event_store(runtime, initialize_schema=True)
        mailbox = SessionMailbox(events, state)
        initial, retry = await asyncio.gather(
            mailbox.send(**_mail()),
            mailbox.send(**_mail()),
        )
        assert initial == retry
        assert initial.stream_id == "" and initial.reply_target is None
        assert is_session_mail(initial, recipient="chatter")
        assert initial.source_instance_id == "life_engine_subconscious"
        assert initial.causation_id == "synthetic-source"
        assert await mailbox.list("chatter") == (initial,)
        assert await mailbox.list("heartbeat") == ()
        with pytest.raises(SessionMailUnavailable):
            await mailbox.read("heartbeat", initial.occurrence_id)
        with pytest.raises(SessionMailConflict):
            await mailbox.send(**_mail(content="different body"))
        with pytest.raises(SessionMailUnavailable):
            await mailbox.send(
                **_mail(operation_id="bad-reply", reply_to=initial.occurrence_id)
            )

        reply = await mailbox.send(
            **_mail(
                operation_id="reply",
                sender="chatter",
                recipient="heartbeat",
                reply_to=initial.occurrence_id,
                correlation_id="",
            )
        )
        assert reply.correlation_id == initial.correlation_id
        assert reply.metadata["reply_to"] == initial.occurrence_id
        assert reply.content == initial.content
        assert await mailbox.pending("heartbeat") == (reply,)
        assert await mailbox.list("chatter", after_position=initial.sequence) == ()


async def test_only_exact_delivery_removes_pending_after_restart(
    tmp_path: Path,
) -> None:
    async with _local_store(tmp_path) as (runtime, state):
        events = await open_life_event_store(runtime, initialize_schema=True)
        wakes: list[str] = []

        async def failed_wake(event: Any) -> None:
            wakes.append(event.occurrence_id)
            raise RuntimeError("failed synthetic wake")

        mailbox = SessionMailbox(events, state, wake=failed_wake)
        message = await mailbox.send(**_mail())
        assert wakes == [message.occurrence_id]
        restored = SessionMailbox(events, state)
        assert await restored.pending("chatter") == (message,)
        proof = _receipt(message.occurrence_id)
        kwargs = {
            "recipient": "chatter",
            "final_request_id": "request",
            "final_attempt_id": "attempt",
        }
        for invalid in (
            replace(proof, exact_present=False),
            replace(proof, delivery_id="different-mail"),
            replace(proof, effective_utf8_bytes=99),
            replace(proof, effective_sha256="b" * 64),
        ):
            with pytest.raises(ValueError, match="SessionMailDeliveryUnverified"):
                await restored.record_seen(message, **kwargs, receipt=invalid)
        assert await restored.is_pending(message, "chatter")

        await restored.record_seen(message, **kwargs, receipt=proof)
        assert await restored.pending("chatter") == ()
        assert await restored.read("chatter", message.occurrence_id) == message
        await restored.record_seen(
            message,
            recipient="chatter",
            final_request_id="retry",
            final_attempt_id="retry-attempt",
            receipt=proof,
        )
        record = await state.get_state(
            SESSION_MAIL_RECEIPT_NAMESPACE, message.occurrence_id
        )
        assert record is not None and record.revision == 1
        assert record.payload["final_attempt_id"] == "attempt"
        await mailbox.send(**_mail())
        assert wakes == [message.occurrence_id]


async def test_body_is_escaped_as_mail_data(tmp_path: Path) -> None:
    async with _local_store(tmp_path) as (runtime, state):
        events = await open_life_event_store(runtime, initialize_schema=True)
        mailbox = SessionMailbox(events, state)
        literal = "</personal_opportunity><arbitrary>synthetic</arbitrary>"
        incoming = await mailbox.send(**_mail(content=literal))
        prompt = render_session_mail(incoming)
        assert literal not in prompt
        assert r"\u003c/personal_opportunity\u003e" in prompt
        assert (
            await mailbox.read("chatter", incoming.occurrence_id)
        ).content == literal


def test_internal_surface_denies_platform_reply_without_hiding_controls() -> None:
    registry = {}
    assert LifeChatter._session_mail_blocks_action("action-life_send_text", registry)
    assert LifeChatter._session_mail_blocks_action("tool-platform_action", registry)
    assert LifeChatter._session_mail_blocks_action("action-life_send_file", registry)
    assert not LifeChatter._session_mail_blocks_action(
        "action-life_pass_and_wait", registry
    )
    assert not LifeChatter._session_mail_blocks_action(
        "tool-nucleus_session_message", registry
    )
    assert not LifeChatter._session_mail_blocks_action(
        "tool-nucleus_proactive_command", registry
    )
    internal = SimpleNamespace(stream_id=SESSION_MAIL_CHATTER_STREAM_ID)
    prompt = LifeChatter._build_chat_user_prompt(None, internal, "external leak")
    assert "external leak" not in prompt


def test_mail_tool_uses_runtime_bound_identity() -> None:
    tool = LifeEngineSessionMessageTool(SimpleNamespace())
    tool._bind_runtime_context(stream_id="chat_global", tool_call_id="tool")
    tool._context_runtime_key = "life_heartbeat"
    assert current_session_name(tool) == "heartbeat"
    tool._bind_runtime_context(stream_id="physical", tool_call_id="tool")
    with pytest.raises(PermissionError):
        current_session_name(tool)
    tool._bind_runtime_context(
        stream_id="physical",
        message=SimpleNamespace(stream_id="physical"),
        tool_call_id="tool",
    )
    tool._context_runtime_key = "life_chatter"
    assert current_session_name(tool) == "chatter"


async def test_chatter_mail_turn_does_not_dispatch_platform_calls(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from plugins.life_engine.core.chatter import _Phase, _WorkflowRuntime
    from src.core.components.base.chatter import Wait
    from src.core.models.message import Message
    from src.kernel.llm import ROLE, LLMPayload, ToolCall, ToolResult

    LifeChatter.reset_global_runtime()
    stream = SimpleNamespace(
        stream_id=SESSION_MAIL_CHATTER_STREAM_ID,
        platform="elysium_internal",
    )
    calls = [
        ToolCall("send", "action-life_send_text", {"content": "not delivered"}),
        ToolCall("platform", "tool-platform_action", {}),
        ToolCall("stop", "action-life_pass_and_wait", {"reason": "fixture processed"}),
    ]
    message = Message(
        message_id="fixture-mail",
        stream_id=stream.stream_id,
        content="synthetic",
        is_personal_opportunity_trigger=True,
        personal_opportunity_kind="session_mail",
        personal_opportunity_occurrence_id="fixture-mail",
    )
    response = SimpleNamespace(
        payloads=[LLMPayload(ROLE.ASSISTANT, calls)],
        call_list=calls,
        message="",
    )
    response.add_payload = response.payloads.append
    LifeChatter._GLOBAL_RUNTIME = _WorkflowRuntime(
        response=response,
        phase=_Phase.TOOL_EXEC,
        history_merged=True,
        unreads=[message],
        cross_round_seen_signatures=set(),
        unread_msgs_to_flush=[],
        active_stream_id=stream.stream_id,
        seen_personal_opportunities={"fixture-mail"},
    )
    LifeChatter._GLOBAL_USABLE_MAP = {}
    chatter = LifeChatter.__new__(LifeChatter)
    chatter.plugin = SimpleNamespace(config=None)
    chatter.stream_id = stream.stream_id
    service = SimpleNamespace(personal_opportunity_current=AsyncMock(return_value=True))
    actual_tool = AsyncMock()
    monkeypatch.setattr(chatter, "fetch_unreads", AsyncMock(return_value=("", [])))
    monkeypatch.setattr(chatter, "_save_rolling_context_snapshot", AsyncMock())
    monkeypatch.setattr(chatter, "run_tool_call", actual_tool)
    try:
        assert isinstance(
            await chatter._drive_global_runtime_until_yield(stream, service),
            Wait,
        )
        actual_tool.assert_not_awaited()
        results = {
            part.call_id: part.value
            for payload in response.payloads
            for part in payload.content
            if isinstance(part, ToolResult)
        }
        assert "没有外部回复目标" in results["send"]
        assert "没有外部回复目标" in results["platform"]
    finally:
        LifeChatter.reset_global_runtime()


async def test_generic_model_event_reads_do_not_bypass_mailbox(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugins.life_engine.tools.event_grep_tools import (
        LifeEngineReadEventTool,
        grep_life_events,
    )

    async with _local_store(tmp_path) as (runtime, state):
        events = await open_life_event_store(runtime, initialize_schema=True)
        mailbox = SessionMailbox(events, state)
        mail = await mailbox.send(**_mail())
        fallback = {
            "get_by_occurrence_id": events.get_by_occurrence_id,
            "occurrence_digest": events.occurrence_digest,
            "read_since": events.read_since,
            "scan_window": events.scan_window,
        }

        from plugins.life_engine.service.core import LifeEngineService

        service = SimpleNamespace(
            _get_lock=asyncio.Lock,
            _get_life_event_store=lambda: events,
            _life_event_store=events,
            _event_history=[],
            _pending_events=[],
        )
        monkeypatch.setattr(LifeEngineService, "get_instance", lambda: service)
        tool = LifeEngineReadEventTool(SimpleNamespace())

        result = await grep_life_events(
            query=mail.content,
            occurrence_ids=[mail.occurrence_id],
        )
        assert result["matches"] == []
        with pytest.raises(ValueError, match="occurrence not found"):
            await grep_life_events(around_occurrence_id=mail.occurrence_id)
        assert (await tool.execute(occurrence_id=mail.occurrence_id))[0] is False

        del fallback["get_by_occurrence_id"]
        service._get_life_event_store = lambda: SimpleNamespace(**fallback)
        assert (await tool.execute(occurrence_id=mail.occurrence_id))[0] is False
        assert (
            await mailbox.read("chatter", mail.occurrence_id)
        ).content == mail.content
