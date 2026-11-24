"""Exercise real text action routing without making platform calls."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins.life_engine.core.chatter import LifeSendTextAction
from src.core.models.message import Message

_STREAM = "fixture-care-private"
_PERSON = "fixture-person-record"
_REGISTERED_TARGET = "registered-account"
_CONTEXT_TARGET = "context-account"


@pytest.fixture
def transport(monkeypatch):
    stream_lookup = AsyncMock(return_value={
        "stream_id": _STREAM,
        "chat_type": "private",
        "platform": "qq",
        "person_id": _PERSON,
    })
    person_lookup = AsyncMock(return_value=SimpleNamespace(
        user_id=_REGISTERED_TARGET,
        nickname="Registered contact",
        platform="qq",
    ))
    send = AsyncMock(return_value=True)

    monkeypatch.setattr(
        "src.core.managers.stream_manager.get_stream_manager",
        lambda: SimpleNamespace(get_stream_info=stream_lookup),
    )
    monkeypatch.setattr(
        "src.core.utils.user_query_helper.get_user_query_helper",
        lambda: SimpleNamespace(person_crud=SimpleNamespace(get_by=person_lookup)),
    )
    monkeypatch.setattr(
        "src.core.managers.adapter_manager.get_adapter_manager",
        lambda: SimpleNamespace(get_bot_info_by_platform=AsyncMock(return_value={
            "bot_id": "fixture-bot",
            "bot_name": "爱莉",
        })),
    )
    monkeypatch.setattr(
        "src.core.transport.message_send.get_message_sender",
        lambda: SimpleNamespace(send_message=send),
    )

    def new_action(*, care_only=True):
        trigger = Message(
            message_id="fixture-care-wake",
            stream_id=_STREAM,
            platform="qq",
            chat_type="private",
            sender_id="life_engine_personal_opportunity",
            content="fixture wake",
            target_user_id=_CONTEXT_TARGET,
            is_personal_opportunity_trigger=True,
            life_turn_scope={
                "stream_id": _STREAM,
                "turn_key": "care-text-fixture",
                "consciousness_instance_id": "chat_global",
                "care_only": care_only,
            },
        )
        stream = SimpleNamespace(
            stream_id=_STREAM,
            platform="qq",
            chat_type="private",
            context=SimpleNamespace(
                unread_messages=[trigger],
                history_messages=[],
                current_message=trigger,
                triggering_user_id=_CONTEXT_TARGET,
            ),
        )
        action = LifeSendTextAction(stream, SimpleNamespace())
        action._trigger_message = trigger
        action._tool_call_id = "care-text-fixture-tool"
        return action

    return SimpleNamespace(
        action=new_action,
        stream_lookup=stream_lookup,
        person_lookup=person_lookup,
        send=send,
    )


async def test_care_text_uses_registered_private_account(transport):
    success, _ = await transport.action().execute("早上好", thought="想打个招呼")

    assert success
    transport.stream_lookup.assert_awaited_once_with(_STREAM)
    transport.person_lookup.assert_awaited_once_with(person_id=_PERSON)
    transport.send.assert_awaited_once()
    sent = transport.send.await_args.args[0]
    assert (sent.stream_id, sent.platform, sent.chat_type) == (_STREAM, "qq", "private")
    assert sent.extra["target_user_id"] == _REGISTERED_TARGET
    assert sent.content == "早上好"


@pytest.mark.parametrize(("stream_update", "person_update"), [
    pytest.param(None, {}, id="missing-stream"),
    pytest.param({}, None, id="missing-person"),
    pytest.param({"platform": "feishu"}, {}, id="stream-platform"),
    pytest.param({}, {"platform": "feishu"}, id="person-platform"),
    pytest.param({"chat_type": "group"}, {}, id="group-stream"),
])
async def test_care_text_with_no_matching_private_route_does_not_send(
    transport, stream_update, person_update,
):
    if stream_update is None:
        transport.stream_lookup.return_value = None
    else:
        transport.stream_lookup.return_value.update(stream_update)
    if person_update is None:
        transport.person_lookup.return_value = None
    else:
        vars(transport.person_lookup.return_value).update(person_update)

    success, _ = await transport.action().execute("早上好", thought="想打个招呼")

    assert not success
    transport.send.assert_not_awaited()


async def test_care_text_cannot_send_with_reply_to(transport):
    success, _ = await transport.action().execute(
        "早上好",
        thought="想打个招呼",
        reply_to="fixture-unrelated-reply",
    )

    assert not success
    transport.send.assert_not_awaited()


async def test_regular_text_can_still_use_its_context_target(transport):
    transport.stream_lookup.return_value = None

    success, _ = await transport.action(care_only=False).execute(
        "早上好",
        thought="正常回话",
    )

    assert success
    transport.send.assert_awaited_once()
    assert transport.send.await_args.args[0].extra["target_user_id"] == _CONTEXT_TARGET
