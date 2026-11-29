"""The proactive delivery review uses one original Session and exact routes."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins.life_engine.core.chatter import (
    LifeChatter,
    LifeSendFileAction,
    LifeSendTextAction,
    _Phase,
    _WorkflowRuntime,
)
from plugins.life_engine.initiative import reachability
from src.core.components.base.chatter import Success, Wait
from src.core.models.message import Message
from src.core.utils.llm_tool_call import ToolCallExecutionResult
from src.kernel.llm import LLMPayload, ROLE, Text, ToolCall, ToolResult

_AUDIENCE = "person:review-fixture"
_SOURCE = "qq-origin"
_QUERY = "tool-nucleus_proactive_query"
_SEND_TO = "action-life_send_to"
_SEND = "action-life_send_text"


@pytest.fixture
def driver(monkeypatch):
    """Use the actual Chatter tool decision loop with no network or platform calls."""
    LifeChatter.reset_global_runtime()
    stream = SimpleNamespace(stream_id=_SOURCE, platform="qq")
    unread = Message(
        message_id="fixture-revisit",
        stream_id=_SOURCE,
        content="fixture replay marker",
        is_personal_opportunity_trigger=True,
        personal_opportunity_kind="appointment",
        personal_opportunity_occurrence_id="fixture-quiet",
    )

    class Response:
        payloads = []
        call_list = []
        message = ""

        def add_payload(self, payload):
            self.payloads.append(payload)

    response = Response()
    runtime = _WorkflowRuntime(
        response=response,
        phase=_Phase.TOOL_EXEC,
        history_merged=True,
        unreads=[unread],
        cross_round_seen_signatures=set(),
        unread_msgs_to_flush=[],
        active_stream_id=_SOURCE,
        seen_personal_opportunities={"fixture-quiet"},
    )
    LifeChatter._GLOBAL_RUNTIME = runtime
    LifeChatter._GLOBAL_USABLE_MAP = {}
    chatter = LifeChatter.__new__(LifeChatter)
    chatter.plugin = SimpleNamespace(config=None)
    chatter.stream_id = _SOURCE
    service = SimpleNamespace(personal_opportunity_current=AsyncMock(return_value=True))
    reach = AsyncMock(return_value=[
        SimpleNamespace(stream_id=_SOURCE, platform="qq", audience_ref=_AUDIENCE, surface_ref="surface:origin"),
        SimpleNamespace(stream_id="qq-other", platform="qq", audience_ref=_AUDIENCE, surface_ref="surface:another-qq"),
        SimpleNamespace(stream_id="feishu-private", platform="feishu", audience_ref=_AUDIENCE, surface_ref="surface:alternate"),
        SimpleNamespace(stream_id="feishu-other", platform="feishu", audience_ref="person:other", surface_ref="surface:unrelated"),
    ])
    monkeypatch.setattr(reachability, "load_reachable_surfaces", reach)
    monkeypatch.setattr(chatter, "fetch_unreads", AsyncMock(return_value=("", [])))
    monkeypatch.setattr(chatter, "_save_rolling_context_snapshot", AsyncMock())
    executions = []
    outputs = {}

    async def execute(call_or_calls, *_args):
        is_batch = isinstance(call_or_calls, list)
        calls = call_or_calls if is_batch else [call_or_calls]
        results = []
        for call in calls:
            executions.append(call.id)
            response.add_payload(
                LLMPayload(ROLE.TOOL_RESULT, ToolResult(value="fixture result", call_id=call.id, name=call.name))
            )
            results.append(outputs[call.id])
        return results if is_batch else results[0]

    monkeypatch.setattr(chatter, "run_tool_call", execute)

    async def drive(*calls: ToolCall):
        runtime.phase = _Phase.TOOL_EXEC
        response.call_list = list(calls)
        response.add_payload(LLMPayload(ROLE.ASSISTANT, list(calls) or [Text("fixture")]))
        return await chatter._drive_global_runtime_until_yield(stream, service)

    yield SimpleNamespace(
        drive=drive, executions=executions, outputs=outputs, response=response,
        stream=stream, runtime=runtime, reach=reach, chatter=chatter, service=service, unread=unread,
    )
    LifeChatter.reset_global_runtime()


def _notices(response):
    return [
        part.text for payload in response.payloads for part in payload.content
        if isinstance(part, Text) and part.text.startswith("<qq_delivery_review ")
    ]


def _speech(call_id):
    return ToolCall(call_id, _SEND, {"content": f"fixture {call_id}"})


@pytest.mark.parametrize(("status", "prose"), [
    ("delivery_unknown", "按未送达处理"),
    ("delivery_failed", "发送动作报告失败"),
])
async def test_proactive_qq_review_status_and_one_authorized_query_continuation(driver, status, prose):
    driver.outputs["first"] = ToolCallExecutionResult(True, False, technical_outcome=status)
    assert isinstance(await driver.drive(_speech("first"), _speech("initial-retry")), Success)
    assert driver.executions == ["first"]
    assert len(_notices(driver.response)) == 1 and prose in _notices(driver.response)[0]
    assert driver.runtime.qq_delivery_review.alternative_surfaces == {"surface:alternate"}
    driver.reach.assert_awaited_once()

    query = ToolCall("query", _QUERY, {"resource": "reachability", "audience_ref": _AUDIENCE})
    duplicate = ToolCall("query-duplicate", _QUERY, {**query.args, "max_bytes": 2_000})
    driver.outputs["query"] = ToolCallExecutionResult(True, True)
    assert isinstance(await driver.drive(_speech("qq-retry"), query, duplicate), Success)
    assert driver.executions == ["first", "query"]
    assert len(_notices(driver.response)) == 1
    assert driver.runtime.qq_delivery_review.queried

    def outreach(id_, surface, audience=_AUDIENCE):
        return ToolCall(id_, _SEND_TO, {
            "audience_ref": audience, "surface_ref": surface,
            "statement": "换用同一对象的其他已登记会话。",
            "content": "想跟你说一声。",
        })

    driver.outputs["chosen"] = ToolCallExecutionResult(True, True)
    assert isinstance(await driver.drive(
        outreach("other-qq", "surface:another-qq"),
        outreach("other-person", "surface:unrelated", "person:other"),
        outreach("chosen", "surface:alternate"),
        outreach("duplicate-outreach", "surface:alternate"),
    ), Wait)
    assert driver.executions == ["first", "query", "chosen"]
    assert driver.runtime.qq_delivery_review is None
    assert not _notices(driver.response)


@pytest.mark.parametrize(("platform", "proactive", "success", "status"), [
    ("qq", True, False, "suppressed"),
    ("qq", True, False, ""),  # Unstructured input validation failure.
    ("qq", True, True, "delivered"),
    ("qq", False, False, "delivery_unknown"),
    ("feishu", True, False, "delivery_unknown"),
])
async def test_review_ignores_non_proactive_or_non_transport_failure(
    driver, platform, proactive, success, status,
):
    driver.stream.platform = platform
    if not proactive:
        driver.runtime.unreads = []
    driver.outputs["first"] = ToolCallExecutionResult(True, success, technical_outcome=status)
    await driver.drive(_speech("first"))
    assert driver.executions == ["first"]
    assert driver.runtime.qq_delivery_review is None
    assert not _notices(driver.response)
    driver.reach.assert_not_awaited()


@pytest.mark.parametrize(("platform", "delivery_status", "technical"), [
    ("qq", "failed", "delivery_failed"),
    ("qq", "unknown", "delivery_unknown"),
    ("qq", "suppressed", "suppressed"),
    ("feishu", "failed", ""),
])
async def test_send_action_preserves_real_delivery_status(monkeypatch, platform, delivery_status, technical):
    action = LifeSendTextAction(SimpleNamespace(platform=platform, stream_id=_SOURCE), SimpleNamespace())

    async def fail(*_args, **_kwargs):
        action._last_delivery_status = delivery_status
        return False

    monkeypatch.setattr(action, "_send_one_segment", fail)
    success, detail = await action.execute("fixture message", thought="fixture thought")
    assert not success
    assert getattr(detail, "technical_outcome", "") == technical
    ok, invalid = await action.execute("fixture message")
    assert not ok
    assert getattr(invalid, "technical_outcome", "") == ""


async def test_true_unread_ends_old_review_and_can_reply(driver, monkeypatch):
    driver.outputs["first"] = ToolCallExecutionResult(True, False, technical_outcome="delivery_unknown")
    assert isinstance(await driver.drive(_speech("first")), Success)
    message = Message(message_id="fresh-input", stream_id=_SOURCE, content="new fixture input")
    driver.chatter.fetch_unreads.return_value = ("", [message])
    monkeypatch.setattr(driver.chatter, "_get_life_service", lambda: driver.service)
    assert await driver.chatter._inject_delta_unreads_if_any(driver.runtime, driver.stream) == [message]
    assert driver.runtime.qq_delivery_review is None
    assert driver.runtime.unreads == [message]
    assert not _notices(driver.response)
    driver.outputs["genuine-reply"] = ToolCallExecutionResult(True, True)
    await driver.drive(_speech("genuine-reply"))
    assert driver.executions == ["first", "genuine-reply"]


@pytest.mark.parametrize(("platform", "delivery_status", "technical"), [
    ("qq", "failed", "delivery_failed"),
    ("qq", "unknown", "delivery_unknown"),
    ("qq", "suppressed", ""),
    ("feishu", "failed", ""),
])
async def test_file_action_only_tags_concrete_qq_outcomes(
    monkeypatch, tmp_path, platform, delivery_status, technical,
):
    from src.core.managers import adapter_manager
    from src.core.transport import message_send

    file = tmp_path / "fixture.txt"
    file.write_text("fixture")
    stream = SimpleNamespace(stream_id=_SOURCE, platform=platform, chat_type="group", context=None)
    action = LifeSendFileAction(stream, SimpleNamespace())
    monkeypatch.setattr(action, "_get_context_message_for_target", lambda: None)
    monkeypatch.setattr(adapter_manager, "get_adapter_manager", lambda: SimpleNamespace(
        get_bot_info_by_platform=AsyncMock(return_value={}),
    ))

    async def fail(message):
        message.extra["delivery_status"] = delivery_status
        return False

    monkeypatch.setattr(message_send, "get_message_sender", lambda: SimpleNamespace(send_message=fail))
    success, detail = await action.execute(str(file))
    assert not success
    assert getattr(detail, "technical_outcome", "") == technical



def _enable_revisit(driver):
    driver.unread.extra["personal_opportunity_kind"] = "revisit"
    driver.service._revisit_store = SimpleNamespace(
        record_reflection=AsyncMock(return_value=True),
        record_missing_reflection=AsyncMock(return_value=True),
        decide=AsyncMock(return_value=True),
        default_delay_minutes=60,
    )
    return driver.service._revisit_store


async def test_revisit_records_note_and_reviews_failed_send_before_scheduling(driver):
    store = _enable_revisit(driver)
    close = ToolCall("close", "action-life_pass_and_wait", {
        "reason": "等她忙完",
        "revisit_monologue": "我还记得那扇亮着灯的窗。",
        "next_focus": "问问她看到的月亮",
        "delay": 15,
    })
    driver.outputs["first"] = ToolCallExecutionResult(
        True, False, technical_outcome="delivery_unknown",
    )
    assert isinstance(await driver.drive(close, _speech("first")), Success)
    store.record_reflection.assert_awaited_once_with(
        "fixture-quiet", stream_id=_SOURCE, action_id="close",
        monologue=close.args["revisit_monologue"], next_focus=close.args["next_focus"],
    )
    assert driver.executions == ["first"]
    assert len(_notices(driver.response)) == 1
    store.decide.assert_not_awaited()

    assert isinstance(await driver.drive(), Wait)
    store.decide.assert_awaited_once_with(
        "fixture-quiet", delay_minutes=15, action_id="close", reason="等她忙完",
    )
    store.record_missing_reflection.assert_not_awaited()


async def test_revisit_allows_one_correction_then_records_missing_without_sending(driver):
    store = _enable_revisit(driver)
    assert isinstance(await driver.drive(_speech("withheld-first")), Success)
    store.record_missing_reflection.assert_not_awaited()
    assert isinstance(await driver.drive(_speech("withheld-second")), Wait)
    assert not driver.executions
    store.record_reflection.assert_not_awaited()
    store.decide.assert_not_awaited()
    store.record_missing_reflection.assert_awaited_once_with(
        "fixture-quiet", stream_id=_SOURCE, reason="reflection_not_submitted",
    )
