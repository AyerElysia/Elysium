"""Verify internal wake provenance and individually selected outbound targets."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins.life_engine.core.chatter import LifeChatter, LifeSendTextAction, LifeSendToAction, _Phase
from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.initiative import reachability
from plugins.life_engine.initiative.contracts import (
    InitiativeOutreachCommand,
    InitiativeOutreachDeliveryReceipt,
    InitiativeSurfaceUnavailable,
)
from plugins.life_engine.proactive.runtime import open_local_proactive_runtime
from plugins.life_engine.service.core import LifeEngineService
from plugins.life_engine.service.silence_revisit import RevisitStore
from src.core.components.base.chatter import Success, Wait
from src.core.models.message import Message
from src.core.models.stream import StreamContext
from src.core.utils.llm_tool_call import (
    ToolCallExecutionResult,
    create_llm_usable_execution,
    run_llm_usable_executions,
)
from src.kernel.llm import ROLE, LLMPayload, Text, ToolCall
from test.plugins.life_engine.test_chatter_qq_delivery_review import (
    driver as chatter_driver,  # noqa: F401
)
from test.plugins.life_engine.test_life_event_storage_contract import (
    _local_store,
    _revisit_chat,
)
from test.plugins.life_engine.test_proactive_runtime import _active_actor, _config

_PROACTIVE_DESTINATIONS_OPEN = "<proactive_destinations>\n"
_PROACTIVE_DESTINATIONS_CLOSE = "\n</proactive_destinations>"


def _roster(text: str) -> dict:
    assert text.startswith(_PROACTIVE_DESTINATIONS_OPEN)
    assert text.endswith(_PROACTIVE_DESTINATIONS_CLOSE)
    return json.loads(text[len(_PROACTIVE_DESTINATIONS_OPEN):-len(_PROACTIVE_DESTINATIONS_CLOSE)])


async def test_proactive_roster_reflects_current_registered_surfaces(monkeypatch) -> None:
    first = reachability.ReachabilityRow(
        stream_id="internal-private-a",
        platform="qq",
        chat_type="private",
        canonical_person_key="fixture-person",
        person_id="raw-person-id",
        user_label="称呼 </proactive_destinations>",
    )
    second = reachability.ReachabilityRow(
        stream_id="internal-group-b",
        platform="feishu",
        chat_type="group",
        group_id="raw-group-id",
        group_name="日常交流",
    )
    load = AsyncMock(side_effect=[
        reachability.project_reachable_surfaces([first]),
        reachability.project_reachable_surfaces([second]),
    ])
    monkeypatch.setattr(reachability, "load_reachable_surfaces", load)

    first_text = await reachability.render_global_proactive_destinations()
    assert _roster(first_text)["surfaces"] == [
        surface.public_projection() for surface in reachability.project_reachable_surfaces([first])
    ]
    assert first_text.count("</proactive_destinations>") == 1
    assert "internal-private-a" not in first_text
    assert "raw-person-id" not in first_text

    assert _roster(await reachability.render_global_proactive_destinations())["surfaces"] == [
        surface.public_projection() for surface in reachability.project_reachable_surfaces([second])
    ]
    assert load.await_count == 2


@pytest.mark.parametrize("label", ["群与私聊名单" * 30, "<>" * 160], ids=["utf8", "markup"])
async def test_proactive_roster_projects_a_bounded_subset(monkeypatch, label) -> None:
    other_accounts = [
        reachability.ReachabilityRow(
            stream_id=f"internal-stream-{number}",
            platform="qq",
            chat_type="private",
            person_id=f"raw-account-{number}",
            user_label=label,
        )
        for number in range(40)
    ]
    canonical_accounts = [
        reachability.ReachabilityRow(
            stream_id=f"fixture-owner-{platform}",
            platform=platform,
            chat_type="private",
            person_id=f"fixture-owner-account-{platform}",
            canonical_person_key="fixture-owner",
            user_label=platform,
        )
        for platform in ("feishu", "qq")
    ]
    surfaces = reachability.project_reachable_surfaces(other_accounts + canonical_accounts)
    monkeypatch.setattr(reachability, "load_reachable_surfaces", AsyncMock(return_value=surfaces))

    text = await reachability.render_global_proactive_destinations()
    roster = _roster(text)
    assert len(text.encode("utf-8")) <= 4096 + len(
        (_PROACTIVE_DESTINATIONS_OPEN + _PROACTIVE_DESTINATIONS_CLOSE).encode("utf-8")
    )
    assert 0 < len(roster["surfaces"]) < len(surfaces)
    assert roster["omitted_items"] == len(surfaces) - len(roster["surfaces"])
    assert all("stream_id" not in item for item in roster["surfaces"])
    assert {
        item["platform"]
        for item in roster["surfaces"]
        if item["audience_ref"] == "person:fixture-owner"
    } == {"feishu", "qq"}


async def test_revisit_local_time_keeps_latest_inbound_as_provenance(tmp_path: Path) -> None:
    now = datetime.fromisoformat("2026-11-25T17:30:00+08:00")
    async with _local_store(tmp_path) as (_, ledger, _, _):
        inbound = _revisit_chat("fixture-revisit-ingress", now - timedelta(minutes=30), stream_id="ingress-group")
        await ledger.append(inbound)

        revisit = RevisitStore(
            ledger,
            silence_minutes=30,
            default_delay_minutes=60,
            timezone="Asia/Shanghai",
            now=lambda: now,
        )
        wake = await revisit.poll()
        assert wake is not None
        assert wake.causation_id == inbound.occurrence_id
        assert wake.stream_id == inbound.stream_id
        assert wake.reply_target is None
        assert now.isoformat(timespec="seconds") in wake.content
        assert f"life-event-occurrence:{inbound.occurrence_id}" in wake.content
        assert datetime.fromisoformat(wake.timestamp) == now

        now += timedelta(minutes=1)
        assert await revisit.poll() == wake


async def test_committed_legacy_outreach_recovers_its_original_selected_conversation(
    monkeypatch,
) -> None:
    origin = reachability.ReachabilityRow(
        stream_id="provenance-group",
        platform="qq",
        chat_type="group",
        group_id="fixture-group",
    )
    selected = reachability.ReachabilityRow(
        stream_id="selected-private",
        platform="feishu",
        chat_type="private",
        person_id="fixture-registered-person",
    )
    surfaces = reachability.project_reachable_surfaces([origin, selected])
    route = next(surface for surface in surfaces if surface.stream_id == selected.stream_id)
    old_route = next(surface for surface in surfaces if surface.stream_id == origin.stream_id)
    monkeypatch.setattr(reachability, "load_reachable_surfaces", AsyncMock(return_value=surfaces))

    old_context = StreamContext(stream_id=origin.stream_id)
    destination_context = StreamContext(stream_id=selected.stream_id)
    destination_lookup = AsyncMock(return_value=SimpleNamespace(
        stream_id=selected.stream_id,
        platform=selected.platform,
        context=destination_context,
    ))
    monkeypatch.setattr(
        "src.core.managers.get_stream_manager",
        lambda: SimpleNamespace(get_or_create_stream=destination_lookup),
    )
    start_loop = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "src.core.transport.distribution.stream_loop_manager.get_stream_loop_manager",
        lambda: SimpleNamespace(_wait_states={}, start_stream_loop=start_loop),
    )

    command = InitiativeOutreachCommand(
        occurrence_id="outreach:fixture-care",
        actor_consciousness_instance_id="chat_global",
        source_instance_id="chat_global",
        source_occurrence_ids=("care-emergence:fixture",),
        causation_occurrence_id="care-emergence:fixture",
        audience_ref=route.audience_ref,
        surface_ref=route.surface_ref,
        public_intention="去问候我选中的这个人。",
        occurred_at="2026-11-25T09:30:00+00:00",
    )
    service = LifeEngineService.__new__(LifeEngineService)
    inbox = AsyncMock(return_value=InitiativeOutreachDeliveryReceipt(
        event_id="outreach:delivery:fixture",
        occurrence_id="outreach:inbox:fixture",
        outreach_occurrence_id=command.occurrence_id,
        stream_id=selected.stream_id,
        trigger_message_id=service._initiative_outreach_trigger_message_id(command.occurrence_id),
        turn_id="outreach:turn:fixture",
        inbox_payload_sha256="a" * 64,
        idempotent_replay=False,
    ))
    service._proactive_authority = SimpleNamespace(record_outreach_delivery=inbox)

    with pytest.raises(InitiativeSurfaceUnavailable):
        await service._deliver_pending_initiative_outreach(
            replace(command, surface_ref=old_route.surface_ref),
        )
    inbox.assert_not_awaited()
    destination_lookup.assert_not_awaited()

    await service._deliver_pending_initiative_outreach(command)
    assert inbox.await_args.kwargs["stream_id"] == selected.stream_id
    assert inbox.await_args.kwargs["platform"] == selected.platform
    destination_lookup.assert_awaited_once_with(stream_id=selected.stream_id)
    start_loop.assert_awaited_once_with(selected.stream_id)
    assert old_context.unread_messages == []
    (trigger,) = destination_context.unread_messages
    assert trigger.stream_id == selected.stream_id
    assert trigger.extra["initiative_audience_ref"] == route.audience_ref
    assert trigger.extra["initiative_surface_ref"] == route.surface_ref


async def test_reactive_quoted_reply_uses_the_original_group_stream(monkeypatch) -> None:
    inbound = Message(
        message_id="incoming-platform-quote",
        platform="qq",
        chat_type="group",
        stream_id="original-group",
        sender_id="group-participant",
        content="在群里回答我这条消息。",
        group_id="original-group-platform-id",
    )
    context = StreamContext(
        stream_id=inbound.stream_id,
        chat_type=inbound.chat_type,
        unread_messages=[inbound],
    )
    stream = SimpleNamespace(
        stream_id=inbound.stream_id, platform=inbound.platform,
        chat_type=inbound.chat_type, context=context,
    )
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "src.core.transport.message_send.get_message_sender",
        lambda: SimpleNamespace(send_message=send),
    )
    monkeypatch.setattr(
        "src.core.managers.adapter_manager.get_adapter_manager",
        lambda: SimpleNamespace(get_bot_info_by_platform=AsyncMock(return_value={"bot_id": "fixture-bot"})),
    )

    action = LifeSendTextAction(stream, SimpleNamespace())
    action._trigger_message = inbound
    success, _ = await action.execute(
        "这就是原来的会话。",
        thought="我想回答这条消息。",
        reply_to=inbound.message_id,
    )

    assert success
    send.assert_awaited_once()
    sent = send.await_args.args[0]
    assert (sent.stream_id, sent.platform, sent.chat_type) == ("original-group", "qq", "group")
    assert sent.reply_to == "incoming-platform-quote"
    assert sent.extra["target_group_id"] == "original-group-platform-id"


@pytest.mark.parametrize(
    ("transport_case", "outcome"),
    [
        ("confirmed", "spoke"),
        ("timeout", "delivery_unknown"),
        ("missing-proof", "delivery_unknown"),
        ("failed", "failed"),
    ],
)
async def test_outreach_send_delivers_to_explicit_surface_once(
    tmp_path: Path, monkeypatch, transport_case: str, outcome: str,
) -> None:
    from plugins.life_engine.initiative import direct_delivery

    origin = reachability.ReachabilityRow(
        stream_id="source-group-stream",
        platform="qq",
        chat_type="group",
        group_id="source-group",
    )
    destination = reachability.ReachabilityRow(
        stream_id="chosen-private-stream",
        platform="feishu",
        chat_type="private",
        person_id="chosen-account",
        canonical_person_key="chosen-person",
    )
    surfaces = reachability.project_reachable_surfaces([origin, destination])
    chosen = next(surface for surface in surfaces if surface.stream_id == destination.stream_id)
    monkeypatch.setattr(reachability, "load_reachable_surfaces", AsyncMock(return_value=surfaces))
    recipient = direct_delivery.DirectRecipient(surface=chosen, target_id="registered-account-id")
    resolve = AsyncMock(return_value=recipient)
    monkeypatch.setattr(direct_delivery, "resolve_direct_recipient", resolve)

    source = "care-emergence:new-item"
    content = "想把这个好消息告诉你。"
    source_metadata = {
        "origin_tool_call_id": "fixture-provider-call",
        "origin_stream_id": origin.stream_id,
        "origin_turn_key": "fixture-turn",
        "origin_conscious_activity_id": "fixture-activity",
    }
    decision_digest = hashlib.sha256(
        f"{source_metadata['origin_tool_call_id']}\0{origin.stream_id}\0{source}".encode()
    ).hexdigest()
    command = InitiativeOutreachCommand(
        occurrence_id=f"proactive:decision:{decision_digest}",
        actor_consciousness_instance_id="chat_global",
        source_instance_id="chat_global",
        source_occurrence_ids=(source,),
        causation_occurrence_id=source,
        audience_ref=chosen.audience_ref,
        surface_ref=chosen.surface_ref,
        public_intention="分享一个好消息。",
        occurred_at="2026-11-25T09:30:00+00:00",
    )

    owned = await open_local_proactive_runtime(
        workspace_path=tmp_path,
        config=_config(),
        validate_active_actor=_active_actor,
    )
    try:
        service = LifeEngineService.__new__(LifeEngineService)
        service.plugin = SimpleNamespace(config=LifeEngineConfig())
        service._proactive_authority = owned.authority
        service._proactive_claim_owner = "boot:direct-care-fixture"
        service._consciousness_registry = SimpleNamespace(
            get_for_stream=lambda stream_id: (
                SimpleNamespace(instance_id="chat_global", is_active=True)
                if stream_id == origin.stream_id else None
            ),
        )
        from plugins.life_engine.service import registry
        monkeypatch.setattr(registry, "get_life_engine_service", lambda: service)
        action = LifeSendToAction(
            chat_stream=SimpleNamespace(stream_id=origin.stream_id),
            plugin=service.plugin,
        )
        action._tool_call_id = source_metadata["origin_tool_call_id"]
        action._trigger_message = SimpleNamespace(
            time=datetime.fromisoformat(command.occurred_at).timestamp(),
            extra={
                "personal_opportunity_occurrence_id": source,
                "source_instance_id": "chat_global",
                "life_turn_scope": {
                    "turn_key": source_metadata["origin_turn_key"],
                    "stream_id": origin.stream_id,
                    "conscious_activity_ids": {
                        action._tool_call_id: source_metadata["origin_conscious_activity_id"],
                    },
                },
            },
        )
        wake = AsyncMock()
        monkeypatch.setattr(service, "_wake_stream_for_initiative", wake)

        async def deliver(message: Message) -> bool:
            assert message.content == content
            assert message.processed_plain_text == content
            assert message.stream_id == chosen.stream_id
            assert message.platform == chosen.platform
            assert message.chat_type == chosen.chat_type
            assert message.extra["target_user_id"] == recipient.target_id
            assert "target_group_id" not in message.extra
            assert message.extra["initiative_outreach_occurrences"] == [command.occurrence_id]
            assert message.extra["tool_call_id"] == source_metadata["origin_tool_call_id"]
            assert message.extra["origin_stream_id"] == origin.stream_id
            assert message.extra["origin_turn_key"] == source_metadata["origin_turn_key"]
            assert (
                message.extra["conscious_activity_id"]
                == source_metadata["origin_conscious_activity_id"]
            )
            action_id = message.extra["initiative_outreach_action_id"]
            assert action_id != message.extra["tool_call_id"]
            pending, = await owned.authority.pending_expression_outreach()
            bound = pending.command
            assert bound.direct_delivery.content == content
            assert bound.direct_delivery.stream_id == destination.stream_id
            assert bound.direct_delivery.platform == destination.platform
            assert bound.direct_delivery.recipient_sha256 == recipient.recipient_sha256
            assert {
                key: getattr(bound.direct_delivery, key) for key in source_metadata
            } == source_metadata
            assert bound.source_occurrence_ids == (source,)
            assert bound.causation_occurrence_id == source
            assert pending.stream_id == destination.stream_id
            assert pending.platform == destination.platform
            assert pending.status == "processing"
            assert pending.claimed_action_id == action_id
            if transport_case == "timeout":
                message.extra["delivery_status"] = "unknown"
                return False
            if transport_case == "failed":
                message.extra["delivery_status"] = "failed"
                return False
            message.extra["delivery_status"] = "delivered"
            if transport_case == "missing-proof":
                return True

            proof = await owned.authority.record_outreach_delivery_proof(
                outreach_occurrence_id=command.occurrence_id,
                action_id=action_id,
                delivery_receipt={
                    "schema_version": 1,
                    "receipt_kind": "adapter_ack",
                    "message_id": message.message_id,
                    "platform": destination.platform,
                    "adapter_signature": "fixture:adapter:feishu",
                    "provider_receipt": {"status": "ok"},
                },
                occurred_at=datetime.now().astimezone().isoformat(),
            )
            message.extra["delivery_receipt_sha256"] = proof.delivery_receipt_sha256
            message.extra["delivery_message_id"] = proof.delivery_message_id
            message.extra["delivery_proof_status"] = "durable"
            return True

        send = AsyncMock(side_effect=deliver)
        monkeypatch.setattr(
            direct_delivery, "get_message_sender", lambda: SimpleNamespace(send_message=send),
        )
        stale_choice = replace(command, audience_ref="person:different")
        with pytest.raises(InitiativeSurfaceUnavailable):
            await service.send_initiative_outreach(stale_choice, content=content)
        resolve.assert_not_awaited()
        send.assert_not_awaited()

        arguments = {
            "audience_ref": chosen.audience_ref,
            "surface_ref": chosen.surface_ref,
            "content": content,
            "statement": command.public_intention,
        }
        action._runtime_task_name = "core"
        assert (await action.execute(**arguments))[0] is False
        send.assert_not_awaited()
        resolve.assert_not_awaited()

        monkeypatch.setattr(
            "src.core.utils.llm_tool_call._get_action_chat_stream",
            AsyncMock(return_value=action.chat_stream),
        )
        outcomes = []
        for _ in range(2):
            execution = await create_llm_usable_execution(
                LifeSendToAction,
                plugin=service.plugin,
                stream_id=origin.stream_id,
                message=action.trigger_message,
                kwargs={**arguments, "reason": "给模型工具选择用的理由"},
                tool_call_id=action._tool_call_id,
            )
            await run_llm_usable_executions([execution])
            outcomes.append(execution.result)
        result, replay = outcomes

        technical_outcome = {
            "spoke": "delivered",
            "delivery_unknown": "delivery_unknown",
            "failed": "delivery_failed",
        }[outcome]
        assert result[0] is replay[0] is (outcome == "spoke")
        assert result[1].technical_outcome == replay[1].technical_outcome == technical_outcome
        if outcome == "spoke":
            assert result[1].delivery_proof_status == replay[1].delivery_proof_status == "durable"
            assert result[1].delivery_message_id == replay[1].delivery_message_id
            assert result[1].delivery_receipt_sha256 == replay[1].delivery_receipt_sha256
        assert await owned.authority.pending_outreach() == ()
        assert await owned.authority.pending_expression_outreach() == ()
        send.assert_awaited_once()
        wake.assert_not_awaited()
    finally:
        await owned.close()


@pytest.mark.parametrize("platform_ack", ["delivered", "unknown"])
async def test_generated_image_uses_durable_outreach_without_duplicate_send(
    tmp_path: Path, monkeypatch, platform_ack: str,
) -> None:
    import base64
    import io

    from PIL import Image

    from plugins.life_engine.initiative import direct_delivery
    from plugins.life_engine.service import registry
    from plugins.life_engine.tools import image_delivery
    from plugins.life_engine.tools.image_generation import GenerateImageTool
    from src.core.models.message import MessageType

    destination, = reachability.project_reachable_surfaces([
        reachability.ReachabilityRow(
            stream_id="image-feishu-private", platform="feishu", chat_type="private",
            person_id="image-account", canonical_person_key="image-person",
        ),
    ])
    monkeypatch.setattr(reachability, "load_reachable_surfaces", AsyncMock(return_value=[destination]))
    recipient = direct_delivery.DirectRecipient(surface=destination, target_id="registered-image-account")
    resolve = AsyncMock(return_value=recipient)
    monkeypatch.setattr(direct_delivery, "resolve_direct_recipient", resolve)
    monkeypatch.setattr(image_delivery, "resolve_direct_recipient", resolve)

    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buffer, format="PNG")
    data = buffer.getvalue()
    artifact = tmp_path / "runtime" / "generated_images" / ("a" * 32 + ".png")
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(data)

    owned = await open_local_proactive_runtime(
        workspace_path=tmp_path, config=_config(), validate_active_actor=_active_actor,
    )
    try:
        service = LifeEngineService.__new__(LifeEngineService)
        service.plugin = SimpleNamespace(config=LifeEngineConfig(settings={"workspace_path": str(tmp_path)}))
        service._proactive_authority = owned.authority
        service._proactive_claim_owner = "boot:image-outreach-fixture"
        origin = "main-internal-inbox"
        service._consciousness_registry = SimpleNamespace(
            get_for_stream=lambda stream_id: (
                SimpleNamespace(instance_id="chat_global", is_active=True) if stream_id == origin else None
            ),
        )
        monkeypatch.setattr(registry, "get_life_engine_service", lambda: service)
        tool = GenerateImageTool(plugin=service.plugin)
        tool._bind_runtime_context(
            stream_id=origin, tool_call_id="image-call",
            message=Message(
                message_id="internal-request", stream_id=origin,
                time=datetime.fromisoformat("2026-12-02T15:10:00+00:00"),
                extra={
                    "life_turn_scope": {
                        "stream_id": origin, "consciousness_instance_id": "chat_global",
                        "turn_key": "image-turn",
                        "conscious_activity_ids": {"image-call": "image-activity"},
                    },
                },
            ),
        )
        with pytest.raises(image_delivery.ImageDeliveryUnavailable):
            await image_delivery.prepare_image_delivery(
                tool, audience_ref="person:other", surface_ref=destination.surface_ref,
            )
        resolve.assert_not_awaited()
        prepared = await image_delivery.prepare_image_delivery(
            tool, audience_ref=destination.audience_ref, surface_ref=destination.surface_ref,
        )

        async def deliver(message: Message) -> bool:
            assert message.message_type == MessageType.IMAGE
            assert base64.b64decode(message.content) == data
            assert message.stream_id == destination.stream_id
            assert message.platform == "feishu"
            assert message.extra["target_user_id"] == recipient.target_id
            assert message.extra["origin_stream_id"] == origin
            assert message.extra["conscious_activity_id"] == "image-activity"
            record, = await owned.authority.pending_expression_outreach()
            assert record.command.direct_delivery.image_path == artifact.relative_to(tmp_path).as_posix()
            assert record.command.direct_delivery.image_sha256 == hashlib.sha256(data).hexdigest()
            assert record.status == "processing"
            message.extra["delivery_status"] = platform_ack
            if platform_ack == "unknown":
                return False
            proof = await owned.authority.record_outreach_delivery_proof(
                outreach_occurrence_id=record.command.occurrence_id,
                action_id=message.extra["initiative_outreach_action_id"],
                delivery_receipt={
                    "schema_version": 1, "receipt_kind": "adapter_ack",
                    "message_id": message.message_id, "platform": "feishu",
                    "adapter_signature": "test:adapter:feishu", "provider_receipt": {"status": "ok"},
                },
                occurred_at=datetime.now().astimezone().isoformat(),
            )
            message.extra.update(
                delivery_proof_status="durable",
                delivery_receipt_sha256=proof.delivery_receipt_sha256,
                delivery_message_id=proof.delivery_message_id,
            )
            return True

        send = AsyncMock(side_effect=deliver)
        monkeypatch.setattr(direct_delivery, "get_message_sender", lambda: SimpleNamespace(send_message=send))

        resolve.return_value = direct_delivery.DirectRecipient(surface=destination, target_id="changed-account")
        assert await image_delivery.send_generated_image(prepared, path=artifact) == {
            "status": "failed", "error": "ImageDeliveryDestinationChanged",
        }
        send.assert_not_awaited()
        resolve.return_value = recipient
        result = await image_delivery.send_generated_image(prepared, path=artifact)
        assert result["status"] == platform_ack
        assert result == await image_delivery.send_generated_image(prepared, path=artifact)
        if platform_ack == "delivered":
            assert len(result["receipt_sha256"]) == 64
            assert result["message_id"]
        send.assert_awaited_once()
    finally:
        await owned.close()


@pytest.mark.parametrize(
    ("delivery", "technical", "proof"),
    [
        ({"status": "not_requested"}, "", ""),
        ({"status": "delivered", "message_id": "platform-id", "receipt_sha256": "a" * 64},
         "delivered", "durable"),
        ({"status": "unknown"}, "delivery_unknown", ""),
    ],
)
def test_generated_image_result_retains_structured_delivery_metadata(delivery, technical, proof):
    from plugins.life_engine.tools.image_delivery import ImageGenerationResult

    raw = {"path": "/generated.png", "delivery": delivery}
    result = ImageGenerationResult(raw)
    assert json.loads(json.dumps(result)) == raw
    assert result.technical_outcome == technical
    assert result.delivery_proof_status == proof


async def test_generated_image_outreach_obeys_stale_opportunity_check(chatter_driver):  # noqa: F811
    driver = chatter_driver
    driver.service.personal_opportunity_current.return_value = False
    call = ToolCall("directed-image", "generate_image", {
        "prompt": "sample", "audience_ref": "person:review-fixture", "surface_ref": "surface:alternate",
    })
    await driver.drive(call)
    assert call.id not in driver.executions


async def test_unknown_generated_image_delivery_blocks_more_sends(chatter_driver):  # noqa: F811
    driver = chatter_driver
    destination = {"audience_ref": "person:review-fixture", "surface_ref": "surface:alternate"}
    first = ToolCall("directed-image", "generate_image", {"prompt": "sample", **destination})
    second = ToolCall("second-image", "generate_image", {"prompt": "other sample", **destination})
    driver.outputs[first.id] = ToolCallExecutionResult(True, True, technical_outcome="delivery_unknown")

    await driver.drive(first, second)

    assert driver.executions == [first.id]
    assert not driver.runtime.sent_visible_reply


def test_generated_image_is_outbound_only_with_explicit_pair():
    source = {"prompt": "sample"}
    assert not LifeChatter._is_outbound_action(ToolCall("plain", "generate_image", source))
    assert not LifeChatter._is_outbound_action(ToolCall(
        "half", "generate_image", {**source, "audience_ref": "person:sample"},
    ))
    assert LifeChatter._is_outbound_action(ToolCall(
        "directed", "generate_image",
        {**source, "audience_ref": "person:sample", "surface_ref": "surface:sample"},
    ))


async def test_revisit_can_lookup_then_send_to_an_explicit_surface_before_wait(monkeypatch, chatter_driver):  # noqa: F811
    driver = chatter_driver
    driver.unread.extra["personal_opportunity_kind"] = "revisit"
    store = SimpleNamespace(
        record_reflection=AsyncMock(return_value=True),
        record_missing_reflection=AsyncMock(return_value=True),
        decide=AsyncMock(return_value=True),
        default_delay_minutes=60,
    )
    driver.service._revisit_store = store

    lookup = ToolCall("lookup", "tool-nucleus_proactive_query", {"resource": "reachability"})
    driver.outputs[lookup.id] = ToolCallExecutionResult(True, True)
    candidate = reachability.ReachabilityRow(
        stream_id="fixture-feishu-dm",
        platform="feishu",
        chat_type="private",
        person_id="fixture-person",
        canonical_person_key="fixture-person",
        user_label="Fixture contact",
    )
    driver.reach.return_value = reachability.project_reachable_surfaces([candidate])
    driver.stream.chat_type = "group"
    driver.stream.context = SimpleNamespace(chat_type="group", group_id="origin-group")
    driver.runtime.phase = _Phase.FOLLOW_UP
    driver.service.render_care_suffix = AsyncMock(return_value="<care_pool />")
    monkeypatch.setattr(driver.chatter, "_refresh_subject_system_prompt", AsyncMock())
    monkeypatch.setattr(driver.chatter, "_compact_at_boundary", AsyncMock())
    monkeypatch.setattr(driver.chatter, "_inject_delta_unreads_if_any", AsyncMock())

    class ModelOutput(type(driver.response)):
        def __await__(self):
            async def collect():
                return self

            return collect().__await__()

    model_output = ModelOutput()
    model_output.call_list = [lookup]
    model_output.payloads = [LLMPayload(ROLE.ASSISTANT, lookup)]
    driver.response.send = AsyncMock(return_value=model_output)
    assert isinstance(
        await driver.chatter._drive_global_runtime_until_yield(driver.stream, driver.service),
        Success,
    )
    request = driver.response.send.await_args.kwargs["tail_user_text"]
    destinations, care = request.split("\n\n")
    roster = _roster(destinations)["surfaces"]
    assert len(roster) == 1 and roster[0]["surface_ref"] == driver.reach.return_value[0].surface_ref
    assert care == "<care_pool />"
    assert all(
        _PROACTIVE_DESTINATIONS_OPEN not in part.text
        for payload in model_output.payloads
        for part in payload.content
        if isinstance(part, Text)
    )
    # Use the fixture's installed executor response for the following external action.
    driver.runtime.response = driver.response
    assert driver.executions == [lookup.id]
    store.record_reflection.assert_not_awaited()
    store.decide.assert_not_awaited()

    outreach = ToolCall(
        "explicit-outreach",
        "action-life_send_to",
        {
            "audience_ref": roster[0]["audience_ref"],
            "surface_ref": roster[0]["surface_ref"],
            "statement": "分享一个好消息。",
            "content": "想把这个好消息告诉你。",
        },
    )
    close = ToolCall(
        "close",
        "action-life_pass_and_wait",
        {
            "reason": "再等等她。",
            "revisit_monologue": "我想起那扇亮着灯的窗。",
            "next_focus": "下次记得问问她。",
            "delay": 15,
        },
    )
    driver.outputs[outreach.id] = ToolCallExecutionResult(True, True)
    assert isinstance(await driver.drive(close, outreach), Wait)
    assert driver.executions == [lookup.id, outreach.id]
    store.record_reflection.assert_awaited_once_with(
        "fixture-quiet",
        stream_id=driver.stream.stream_id,
        action_id=close.id,
        monologue=close.args["revisit_monologue"],
        next_focus=close.args["next_focus"],
    )
    store.decide.assert_awaited_once_with(
        "fixture-quiet", delay_minutes=15, action_id=close.id, reason=close.args["reason"],
    )
    store.record_missing_reflection.assert_not_awaited()


async def test_unknown_direct_qq_delivery_offers_selected_persons_alternate(chatter_driver):  # noqa: F811
    driver = chatter_driver
    destination = SimpleNamespace(
        stream_id="selected-qq-private",
        platform="qq",
        audience_ref="person:selected-person",
        surface_ref="surface:selected-qq",
    )
    alternate = SimpleNamespace(
        stream_id="selected-feishu-private",
        platform="feishu",
        audience_ref=destination.audience_ref,
        surface_ref="surface:selected-feishu",
    )
    driver.reach.return_value.extend((destination, alternate))

    outreach = ToolCall(
        "selected-qq-outreach",
        "action-life_send_to",
        {
            "audience_ref": destination.audience_ref,
            "surface_ref": destination.surface_ref,
            "statement": "分享一个好消息。",
            "content": "想把这个好消息告诉你。",
        },
    )
    driver.outputs[outreach.id] = ToolCallExecutionResult(
        True, False, technical_outcome="delivery_unknown",
    )
    assert isinstance(await driver.drive(outreach), Success)
    assert driver.executions == [outreach.id]
    review = driver.runtime.qq_delivery_review
    assert review.audience_ref == destination.audience_ref
    assert review.alternative_surfaces == {alternate.surface_ref}



def test_internal_session_mail_allows_explicit_send_to_only() -> None:
    assert not LifeChatter._session_mail_blocks_action(
        "action-life_send_to", {"action-life_send_to": LifeSendToAction},
    )
    assert LifeChatter._session_mail_blocks_action(
        "action-life_send_text", {"action-life_send_text": LifeSendTextAction},
    )
