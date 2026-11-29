"""Validate exact Plan and mail routing through the existing Session transport."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins.life_engine.service.heartbeat_inbox import HEARTBEAT_RAW_CONSUMER_ID
from plugins.life_engine.service.heartbeat_rolling import load_heartbeat_rolling
from plugins.life_engine.service.perception_gateway import PerceptionDeliveryUnverified
from plugins.life_engine.service.personal_opportunities import PersonalOpportunities
from plugins.life_engine.service.session_mailbox import (
    SESSION_MAIL_CHATTER_STREAM_ID,
    SESSION_MAIL_PLATFORM,
    SESSION_MAIL_RECEIPT_NAMESPACE,
)
from plugins.life_engine.storage.event_factory import open_life_event_store
from src.kernel.llm import ROLE, LLMPayload, Text, ToolRegistry
from src.kernel.llm.context_delivery import EffectiveContextReceipt
from test.plugins.life_engine.test_runtime_state_storage_contract import _local_store
from test.plugins.life_engine.test_service import _append_session_message, _make_service


def _attach(service, monkeypatch, ledger, state, *, plans=False):
    config = service._cfg().opportunity
    config.enabled = True
    config.session_mail_enabled = True
    config.plans_enabled = plans
    monkeypatch.setattr(service, "runtime_state_store", lambda: state)
    monkeypatch.setattr(service, "_get_life_event_store", lambda: ledger)
    service._personal_opportunities = PersonalOpportunities(service)
    return service._personal_opportunities


def _receipt(page):
    return EffectiveContextReceipt(
        delivery_id=page.delivery_id,
        exact_present=True,
        expected_utf8_bytes=page.delivery_bytes,
        effective_utf8_bytes=page.delivery_bytes,
        expected_sha256=page.delivery_sha256,
        effective_sha256=page.delivery_sha256,
    )


async def test_old_mail_gets_exact_receipt_without_rewinding_raw_cursor(tmp_path, monkeypatch):
    async with _local_store(tmp_path) as (runtime, state):
        service = _make_service(tmp_path)
        ledger = await open_life_event_store(runtime, initialize_schema=True)
        personal = _attach(service, monkeypatch, ledger, state)
        mail = await personal.mailbox.send(
            operation_id="fixture-old-mail",
            sender="chatter",
            recipient="heartbeat",
            content="内部原文  \n\n",
            source_occurrence_id="fixture-source",
        )
        later = await _append_session_message(service, "fixture-later", "later raw chat")
        selected = await ledger.commit_consumer_cursor(
            HEARTBEAT_RAW_CONSUMER_ID,
            expected_position=0,
            expected_revision=0,
            through_position=later.sequence,
        )
        assert selected.position > mail.sequence
        # Recreate the service-side receiver rather than relying on the wake callback.
        personal = _attach(service, monkeypatch, ledger, state)
        assert await service._heartbeat_inbox().has_pending()
        page = await service._heartbeat_inbox().prepare()
        assert page.events == (mail,)
        assert page.through_position == selected.position
        assert mail.content in page.content
        assert '"sender_session":"chatter"' in page.content
        assert "later raw chat" not in page.content

        await load_heartbeat_rolling(service=service, workspace_path=str(tmp_path))
        monkeypatch.setattr(service, "_save_runtime_context", AsyncMock())
        monkeypatch.setattr(service, "_append_history", AsyncMock())
        proof = _receipt(page)
        kwargs = {
            "final_request_id": "fixture-request",
            "final_attempt_id": "fixture-attempt",
            "session_payloads": (LLMPayload(ROLE.USER, Text(page.content)),),
        }
        with pytest.raises(PerceptionDeliveryUnverified):
            await service._commit_heartbeat_context(
                page, "", "fixture-heartbeat", replace(proof, exact_present=False), **kwargs,
            )
        assert await personal.mailbox.pending("heartbeat") == (mail,)
        assert not page.committed
        await service._commit_heartbeat_context(
            page, "", "fixture-heartbeat", proof, **kwargs,
        )
        assert page.committed
        assert await ledger.consumer_cursor(HEARTBEAT_RAW_CONSUMER_ID) == selected
        assert await personal.mailbox.pending("heartbeat") == ()
        assert not await service._heartbeat_inbox().has_pending()
        record = await state.get_state(SESSION_MAIL_RECEIPT_NAMESPACE, mail.occurrence_id)
        assert record is not None
        assert record.payload["delivery_sha256"] == page.delivery_sha256
        assert record.payload["final_attempt_id"] == "fixture-attempt"


async def test_chatter_mail_wakes_only_the_internal_virtual_stream(tmp_path, monkeypatch):
    async with _local_store(tmp_path) as (runtime, state):
        service = _make_service(tmp_path)
        ledger = await open_life_event_store(runtime, initialize_schema=True)
        personal = _attach(service, monkeypatch, ledger, state)
        monkeypatch.setattr(service, "_expression_instance_id_for_stream", lambda _sid: "chat_global")
        manager = SimpleNamespace(_streams={}, get_stream_info=AsyncMock(return_value=None))
        loops = SimpleNamespace(_wait_states={SESSION_MAIL_CHATTER_STREAM_ID: True})
        chatters = {}
        monkeypatch.setattr("src.core.managers.get_stream_manager", lambda: manager)
        monkeypatch.setattr(
            "src.core.managers.get_chatter_manager",
            lambda: SimpleNamespace(
                get_chatter_by_stream=chatters.get,
                register_active_chatter=chatters.__setitem__,
            ),
        )
        monkeypatch.setattr(
            "src.core.transport.distribution.stream_loop_manager.get_stream_loop_manager",
            lambda: loops,
        )
        start = AsyncMock()
        monkeypatch.setattr(service, "_ensure_expression_stream_loop", start)
        message = await personal.mailbox.send(
            operation_id="fixture-internal",
            sender="heartbeat",
            recipient="chatter",
            content="private internal mail",
            source_occurrence_id="fixture-goal",
        )

        assert list(manager._streams) == [SESSION_MAIL_CHATTER_STREAM_ID]
        chatter = chatters[SESSION_MAIL_CHATTER_STREAM_ID]
        assert chatter.chatter_name == "life_chatter" and chatter.instance_id == "chat_global"
        assert chatter.plugin is service.plugin
        stream = manager._streams[SESSION_MAIL_CHATTER_STREAM_ID]
        assert (stream.platform, stream.chat_type) == (SESSION_MAIL_PLATFORM, "internal")
        [wake] = stream.context.unread_messages
        assert wake.extra["is_personal_opportunity_trigger"] is True
        assert wake.extra["personal_opportunity_kind"] == "session_mail"
        assert wake.extra["personal_opportunity_occurrence_id"] == message.occurrence_id
        assert wake.extra["bypass_message_buffer"] is True
        assert wake.sender_role == "system"
        assert not wake.reply_to
        assert message.reply_target is None and not message.stream_id
        assert await ledger.latest_chat_global_inbound() is None
        start.assert_awaited_once_with(SESSION_MAIL_CHATTER_STREAM_ID)
        manager.get_stream_info.assert_not_awaited()
        assert SESSION_MAIL_CHATTER_STREAM_ID not in loops._wait_states
        assert not await service._wake_stream_for_personal_opportunity(
            message, kind="session_mail", stream_id="fixture-physical-chat",
        )

        wait = object()
        loops._wait_states[SESSION_MAIL_CHATTER_STREAM_ID] = wait
        assert await service._wake_stream_for_personal_opportunity(
            message, kind="session_mail", stream_id=SESSION_MAIL_CHATTER_STREAM_ID,
        )
        assert stream.context.unread_messages == [wake]
        assert loops._wait_states[SESSION_MAIL_CHATTER_STREAM_ID] is wait
        assert await personal.mailbox.pending("chatter") == (message,)

        next_message = await personal.mailbox.send(
            operation_id="fixture-internal-next",
            sender="heartbeat",
            recipient="chatter",
            content="another internal mail",
            source_occurrence_id="fixture-next-goal",
        )
        assert SESSION_MAIL_CHATTER_STREAM_ID not in loops._wait_states
        assert [queued.extra["personal_opportunity_occurrence_id"]
                for queued in stream.context.unread_messages] == [
            message.occurrence_id, next_message.occurrence_id,
        ]

        manager._streams.clear()
        chatters.clear()
        restarted = _attach(service, monkeypatch, ledger, state)
        await restarted._poll_session_mail()
        assert await restarted.mailbox.pending("chatter") == (message, next_message)
        recovered = manager._streams[SESSION_MAIL_CHATTER_STREAM_ID]
        assert [queued.message_id for queued in recovered.context.unread_messages] == [
            queued.message_id for queued in stream.context.unread_messages
        ]


async def test_goal_scope_is_bound_by_heartbeat_tool_execution(tmp_path, monkeypatch):
    service = _make_service(tmp_path)
    observed = []

    class FixtureGoal:
        tool_name = "nucleus_goal"

        async def execute(self):
            observed.append(getattr(self, "_life_plan_goal_occurrence_id", ""))
            return True, {"accepted": True}

    monkeypatch.setattr(service, "_instantiate_heartbeat_usable", lambda *_a, **_kw: FixtureGoal())
    monkeypatch.setattr(service, "_resolve_heartbeat_tool_class", lambda *_a: FixtureGoal)
    registry = ToolRegistry()
    for scope in ("", "plan:due:fixture"):
        assert await service._run_heartbeat_tool_call_execution(
            "tool-nucleus_goal", {}, registry, plan_goal_occurrence_id=scope,
        ) == ({"accepted": True}, True)
    assert observed == ["", "plan:due:fixture"]



async def test_active_plan_due_recovers_behind_cursor_without_duplicate_work(tmp_path, monkeypatch):
    async with _local_store(tmp_path) as (runtime, state):
        service = _make_service(tmp_path)
        ledger = await open_life_event_store(runtime, initialize_schema=True)
        personal = _attach(service, monkeypatch, ledger, state, plans=True)
        plan = await personal.plans.command(
            action="create",
            operation_id="fixture-plan-create",
            actor="chat_global",
            source_instance_id="chat_global",
            source_occurrence_id="fixture-plan-source",
            surface="chatter",
            title="Fixture plan",
            content="Inspect the exact source",
            next_action="Read the requested page",
            done_when="Have a verified result",
            reason="Explicit fixture choice",
        )
        assert not service._opportunity_wake_event.is_set()
        await personal.plans.poll()
        assert service._opportunity_wake_event.is_set()
        goal = await personal.plans.pending_goal()
        assert goal is not None and goal.metadata["plan_id"] == plan["plan_id"]
        await ledger.commit_consumer_cursor(
            HEARTBEAT_RAW_CONSUMER_ID,
            expected_position=0,
            expected_revision=0,
            through_position=goal.sequence,
        )
        restored = _attach(service, monkeypatch, ledger, state, plans=True)
        page = await service._heartbeat_inbox().prepare()
        assert page.events == (goal,)
        assert page.through_position == goal.sequence
        assert goal.content in page.content
        await load_heartbeat_rolling(service=service, workspace_path=str(tmp_path))
        monkeypatch.setattr(service, "_save_runtime_context", AsyncMock())
        monkeypatch.setattr(service, "_append_history", AsyncMock())
        await service._commit_heartbeat_context(
            page,
            "",
            "fixture-plan-heartbeat",
            _receipt(page),
            final_request_id="fixture-plan-request",
            final_attempt_id="fixture-plan-attempt",
            session_payloads=(LLMPayload(ROLE.USER, Text(page.content)),),
        )
        assert await restored.plans.pending_goal() is None
        assert not await service._heartbeat_inbox().has_pending()
        await restored.plans.poll()
        assert (await restored.plans.get(plan["plan_id"]))["goal_occurrence_id"] == goal.occurrence_id



@pytest.mark.parametrize("followup_overflow", [True, False])
async def test_heartbeat_mail_acknowledged_before_tool_followup(
    tmp_path, monkeypatch, followup_overflow,
):
    import hashlib

    from src.kernel.llm import LLMContextManager, ToolCall, ToolResult
    from src.kernel.llm.exceptions import LLMContextError

    async with _local_store(tmp_path) as (runtime, state):
        service = _make_service(tmp_path)
        ledger = await open_life_event_store(runtime, initialize_schema=True)
        personal = _attach(service, monkeypatch, ledger, state)
        mail = await personal.mailbox.send(
            operation_id="fixture-mail-before-tool",
            sender="chatter",
            recipient="heartbeat",
            content="原始内部邮件  \n",
            source_occurrence_id="fixture-source",
        )
        ordinary = await _append_session_message(service, "fixture-ordinary", "独立原始聊天")
        assert await personal.mailbox.pending("heartbeat") == (mail,)
        old_cursor = await ledger.consumer_cursor(HEARTBEAT_RAW_CONSUMER_ID)
        tool = ToolCall(id="tool-fixture", name="tool-nucleus_read_file", args={})

        class FixtureResponse:
            def __init__(self, request, *, first):
                self.call_list = [tool] if first else []
                self.message = ""
                self.context_manager = request.context_manager
                self.payloads = list(request.payloads)
                self.proof = request.proof
                self.final_request_id = "first-request" if first else "followup-request"
                self.final_attempt_id = "first-attempt" if first else "followup-attempt"
                if first:
                    self.add_payload(LLMPayload(ROLE.ASSISTANT, [tool]))

            def __await__(self):
                async def completed():
                    return self.message

                return completed().__await__()

            def add_payload(self, payload):
                self.payloads = self.context_manager.add_payload(self.payloads, payload)

            def effective_context_receipt(self, delivery_id):
                return self.proof if delivery_id == self.proof.delivery_id else None

            def register_context_delivery(self, *_args, **_kwargs):
                pass

            async def send(self, **_kwargs):
                if followup_overflow:
                    raise LLMContextError("context_length_exceeded")
                return FixtureResponse(self, first=False)

        class FixtureRequest:
            def __init__(self):
                self.context_manager = LLMContextManager()
                self.payloads = []
                self.proof = None

            def add_payload(self, payload):
                self.payloads.append(payload)

            def register_context_delivery(self, delivery_id, text, **_kwargs):
                data = text.encode()
                self.proof = EffectiveContextReceipt(
                    delivery_id=delivery_id,
                    exact_present=True,
                    expected_utf8_bytes=len(data),
                    effective_utf8_bytes=len(data),
                    expected_sha256=hashlib.sha256(data).hexdigest(),
                    effective_sha256=hashlib.sha256(data).hexdigest(),
                )

            async def send(self, **_kwargs):
                return FixtureResponse(self, first=True)

        async def execute_tool(call, response, *_args, **_kwargs):
            assert not await personal.mailbox.pending("heartbeat")
            assert await ledger.consumer_cursor(HEARTBEAT_RAW_CONSUMER_ID) == old_cursor
            response.add_payload(
                LLMPayload(
                    ROLE.TOOL_RESULT,
                    ToolResult(call_id=call.id, name=call.name, value="fixture result"),
                )
            )

        from plugins.life_engine.service import core

        monkeypatch.setattr(core, "create_llm_request", lambda **_: FixtureRequest())
        monkeypatch.setattr(
            core, "get_model_set_by_task",
            lambda _task: [{"model_identifier": "test-model", "timeout": 1, "max_context": 8000}],
        )
        monkeypatch.setattr(service, "_build_heartbeat_system_prompt", AsyncMock(return_value="fixture"))
        monkeypatch.setattr(service, "_save_runtime_context", AsyncMock())
        monkeypatch.setattr(service, "_append_history", AsyncMock())
        monkeypatch.setattr(service, "_print_heartbeat_decision_panel", lambda *_a, **_k: None)
        monkeypatch.setattr(
            service, "_record_heartbeat_model_turn_activity",
            AsyncMock(return_value=(SimpleNamespace(event_id="fixture-turn"), {})),
        )
        monkeypatch.setattr(service, "_execute_heartbeat_tool_call", execute_tool)

        _, page = await service._run_heartbeat_round(collect_background_missions=False)

        assert page.committed is not followup_overflow
        assert page.acknowledged_mail_ids == {mail.occurrence_id}
        receipt = await state.get_state(SESSION_MAIL_RECEIPT_NAMESPACE, mail.occurrence_id)
        assert receipt.payload["final_request_id"] == "first-request"
        assert receipt.payload["final_attempt_id"] == "first-attempt"
        cursor = await ledger.consumer_cursor(HEARTBEAT_RAW_CONSUMER_ID)
        retry = await service._heartbeat_inbox().prepare()
        if followup_overflow:
            assert cursor == old_cursor
            assert retry.events == (ordinary,)
        else:
            assert cursor.position == ordinary.sequence
            assert not retry.events
        assert not await personal.mailbox.pending("heartbeat")
