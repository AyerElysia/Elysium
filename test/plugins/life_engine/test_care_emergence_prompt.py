"""Test editable care-emergence guidance without changing event identity."""

from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import plugins.life_engine.service.core as service_core
from plugins.life_engine.core.chatter import LifeChatter
from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.service.care_pool import (
    CARE_EMERGENCE_EVENT,
    CARE_EMERGENCE_SOURCE,
)
from plugins.life_engine.service.care_prompt import render_care_emergence_prompt
from plugins.life_engine.service.core import LifeEngineService
from plugins.life_engine.service.heartbeat_inbox import HeartbeatInbox
from plugins.life_engine.service.personal_opportunities import PersonalOpportunities
from src.core.config.core_config import CoreConfig
from src.core.models.message import Message
from src.kernel.llm import ROLE, LLMPayload, Text
from src.kernel.llm import request as kernel_request
from src.kernel.llm.context_delivery import (
    ContextDeliveryExpectation,
    build_effective_context_receipts,
)
from src.kernel.llm.model_client.registry import ModelClientRegistry
from test.plugins.life_engine.test_heartbeat_inbox import _event, _Ledger
from test.plugins.life_engine.test_heartbeat_native_session import _model_set


async def test_care_prompt_reads_edits_and_keeps_markdown_braces(tmp_path: Path) -> None:
    prompt = tmp_path / "CARE_EMERGENCE.md"
    prompt.write_text(
        '# 第一个版本\n`{occurrence_id}` → {receiver}\n```json\n{"keep": true}\n```\n',
        encoding="utf-8",
    )
    fields = {"occurrence_id": "care:1", "receiver": "主意识（私聊）"}
    rendered = await render_care_emergence_prompt(tmp_path, **fields)
    assert 'care:1` → 主意识（私聊）' in rendered
    assert '{"keep": true}' in rendered
    prompt.write_text("# 修改后的建议\n{receiver}\n", encoding="utf-8")
    assert (await render_care_emergence_prompt(tmp_path, **fields)).strip() == (
        "# 修改后的建议\n主意识（私聊）"
    )


async def test_care_prompt_uses_tracked_template_for_missing_file(tmp_path: Path) -> None:
    result = await render_care_emergence_prompt(
        tmp_path, occurrence_id="care:packaged-fallback", receiver="心跳",
    )
    assert "care:packaged-fallback" in result
    assert "心跳" in result
    assert "nucleus_care_pool" in result
    assert "action-life_send_to" in result
    assert "tool-nucleus_session_message" in result
    assert "nucleus_proactive_command" not in result
    assert not (tmp_path / "CARE_EMERGENCE.md").exists()


async def test_chatter_care_event_preserves_original_text_and_exact_receipt(
    tmp_path: Path,
) -> None:
    path = tmp_path / "CARE_EMERGENCE.md"
    path.write_text("编辑版建议 {occurrence_id} {receiver}", encoding="utf-8")
    raw = "当前在意点正文，保留原文。"
    care = Message(
        message_id="internal-care",
        stream_id="origin",
        chat_type="private",
        sender_id="life_engine_personal_opportunity",
        content=raw,
        is_personal_opportunity_trigger=True,
        personal_opportunity_kind="care_emergence",
        personal_opportunity_occurrence_id="care:known",
    )
    appointment = Message(
        message_id="internal-appointment",
        stream_id="origin",
        sender_id="life_engine_personal_opportunity",
        content="预约原文。",
        is_personal_opportunity_trigger=True,
        personal_opportunity_kind="appointment",
        personal_opportunity_occurrence_id="appointment:known",
    )
    parts = await LifeChatter._personal_opportunity_parts([care, appointment], tmp_path)
    assert len(parts) == 2
    care_text = parts[0].text
    assert f"\n{raw}\n" in care_text
    assert "编辑版建议 care:known 主意识（私聊）" in care_text
    assert care.content == raw
    assert parts[1].text == (
        '<personal_opportunity id="appointment:known">\n预约原文。\n</personal_opportunity>'
    )

    expectations = {}

    def record(delivery_id, expected_text, *, marker):
        expectations[delivery_id] = ContextDeliveryExpectation.create(
            delivery_id, expected_text, marker=marker,
        )

    payload = LLMPayload(ROLE.USER, [Text("这条普通输入应当继续留存。"), *parts])
    response = SimpleNamespace(payloads=[payload], register_context_delivery=record)
    LifeChatter._register_personal_opportunity_deliveries(response, {"care:known"})
    assert build_effective_context_receipts(expectations, response.payloads)[
        "care:known"
    ].exact_present
    rolled = LifeChatter._without_internal_wake_envelopes(response.payloads)
    assert [part.text for part in rolled[0].content] == ["这条普通输入应当继续留存。"]

    path.write_text("编辑后的建议 {occurrence_id}", encoding="utf-8")
    (new_part,) = await LifeChatter._personal_opportunity_parts([care], tmp_path)
    assert "编辑后的建议 care:known" in new_part.text
    assert "编辑版建议" not in new_part.text
    assert LifeChatter._personal_opportunity_part_id(new_part) == (
        LifeChatter._personal_opportunity_part_id(parts[0])
    )


async def test_heartbeat_care_guidance_is_transient_and_keeps_exact_raw_page(
    tmp_path: Path, monkeypatch,
) -> None:
    for name in ("SOUL.md", "USER.md", "MEMORY.md", "HEARTBEAT.md"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    (tmp_path / "CARE_EMERGENCE.md").write_text(
        "心跳本次浮现的建议 {occurrence_id} {receiver}", encoding="utf-8",
    )
    config = LifeEngineConfig()
    config.settings.enabled = True
    config.settings.workspace_path = str(tmp_path)
    service = LifeEngineService(SimpleNamespace(
        config=config,
        global_storage_config=CoreConfig(
            storage=CoreConfig.StorageSection(backend="local"),
        ),
    ))

    class RecordingProvider:
        def __init__(self) -> None:
            self.requests = []

        async def create(self, *, payloads, **_kwargs):
            self.requests.append(deepcopy(payloads))
            return "已经观察完毕。", None, None

    provider = RecordingProvider()
    registry = ModelClientRegistry(openai=provider)
    monkeypatch.setattr(kernel_request, "get_default_model_client_registry", lambda: registry)
    monkeypatch.setattr(kernel_request, "count_payload_tokens", lambda *_args, **_kwargs: 100)
    monkeypatch.setattr(
        kernel_request, "_trajectory_settings",
        lambda: (False, str(tmp_path / "lake"), 0.05, 500, 3, 0),
    )
    monkeypatch.setattr(service_core, "get_model_set_by_task", _model_set)

    care = replace(
        _event(1, CARE_EMERGENCE_EVENT, "进入心跳的在意点原文。"),
        channel="proactive",
        source=CARE_EMERGENCE_SOURCE,
        source_instance_id=CARE_EMERGENCE_SOURCE,
    )
    page = await HeartbeatInbox(
        _Ledger([care]), personal_candidate=AsyncMock(return_value=True),
    ).prepare()
    assert page.selected_event_ids == [care.occurrence_id]

    suffix = "<care-point-pool>测试状态</care-point-pool>"
    personal = SimpleNamespace(
        plans=None,
        mailbox=None,
        is_care_emergence=PersonalOpportunities.is_care_emergence,
        require_current_heartbeat=AsyncMock(),
        render_care_suffix=AsyncMock(return_value=suffix),
    )
    service._personal_opportunities = personal
    result = await service._run_heartbeat_model(
        page.content, heartbeat_run_id="test-care-heartbeat", personal_events=(care,),
    )

    advice = f"心跳本次浮现的建议 {care.occurrence_id} 心跳"
    first_texts = [
        part.text for payload in provider.requests[0] for part in payload.content
        if isinstance(part, Text)
    ]
    assert page.content in first_texts
    assert advice in first_texts[-1]
    assert suffix in first_texts[-1]
    assert result.raw_receipt is not None and result.raw_receipt.exact_present
    assert all(
        advice not in part.text
        for payload in result.rolling_payloads for part in payload.content
        if isinstance(part, Text)
    )
    personal.require_current_heartbeat.assert_awaited_once_with((care,))

    await service._run_heartbeat_model("普通心跳。", heartbeat_run_id="test-quiet-heartbeat")
    second_texts = [
        part.text for payload in provider.requests[1] for part in payload.content
        if isinstance(part, Text)
    ]
    assert suffix in second_texts
    assert all(advice not in text for text in second_texts)
