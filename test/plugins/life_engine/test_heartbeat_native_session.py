"""The heartbeat carries its native session into later requests."""

from __future__ import annotations

from collections.abc import Sequence
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import plugins.life_engine.service.core as service_core
from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.service.core import LifeEngineService
from plugins.life_engine.service.event_bus import LifeEvent
from plugins.life_engine.service.heartbeat_rolling import (
    load_heartbeat_rolling,
    save_heartbeat_rolling,
    serialize_rolling_payloads,
)
from src.core.config.core_config import CoreConfig
from src.kernel.llm import ROLE, LLMPayload, Text, ToolCall, ToolResult
from src.kernel.llm import request as kernel_request
from src.kernel.llm.model_client.registry import ModelClientRegistry


class _Provider:
    def __init__(self) -> None:
        self.requests: list[list[LLMPayload]] = []
        self._replies = iter(
            [
                (
                    "先读取文件。",
                    [
                        {
                            "id": "read-native-session",
                            "name": "tool-nucleus_read_file",
                            "args": {"path": "source.txt"},
                        },
                    ],
                    None,
                ),
                ("第一拍已经读完。\r\n", None, None),
                ("第二拍看到新记录。", None, None),
                ("安静拍的想法。", None, None),
            ],
        )

    async def create(self, *, payloads: list[LLMPayload], **_kwargs: Any):
        self.requests.append(deepcopy(payloads))
        return next(self._replies)


def _model_set(_task: str) -> list[dict[str, Any]]:
    return [
        {
            "api_provider": "openai",
            "base_url": "https://example.invalid/v1",
            "model_identifier": "heartbeat-session-test",
            "api_key": "synthetic-test-key",
            "client_type": "openai",
            "timeout": 5.0,
            "max_retry": 0,
            "retry_interval": 0.5,
            "price_in": 0.0,
            "price_out": 0.0,
            "temperature": 0.0,
            "max_tokens": 1_000,
            "max_context": 1_000_000,
            "context_tokens": 800_000,
            "tool_call_compat": False,
            "extra_params": {},
        },
    ]


def _typed_parts(payloads: Sequence[LLMPayload], role: ROLE):
    return [
        part for payload in payloads if payload.role is role for part in payload.content
    ]


async def _append_inbound(
    service: LifeEngineService,
    event_id: str,
    body: str,
) -> None:
    await service._get_life_event_store().append(
        LifeEvent(
            event_id=event_id,
            occurrence_id=event_id,
            sequence=0,
            timestamp="2026-11-22T00:00:00+08:00",
            event_type="chat.message.received",
            source="test-adapter",
            channel="chat",
            source_instance_id="chat_global",
            stream_id="test-stream",
            content=body,
        ),
    )


@pytest.mark.asyncio
async def test_native_heartbeat_session_recarries_exact_input_and_tool_turns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("SOUL.md", "USER.md", "MEMORY.md", "HEARTBEAT.md"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    (tmp_path / "source.txt").write_text("独立工具的真实文件正文。", encoding="utf-8")

    config = LifeEngineConfig()
    config.settings.enabled = True
    config.settings.workspace_path = str(tmp_path)
    config.settings.max_rounds_per_heartbeat = 4
    service = LifeEngineService(
        SimpleNamespace(
            config=config,
            global_storage_config=CoreConfig(
                storage=CoreConfig.StorageSection(backend="local"),
            ),
        ),
    )
    suffix_versions = iter(("pool first", "pool after tool", "pool next", "pool quiet"))

    async def render_care_suffix(_emergence):
        return f"<care-point-pool>{next(suffix_versions)}</care-point-pool>"

    monkeypatch.setattr(service, "render_care_suffix", render_care_suffix)
    provider = _Provider()
    registry = ModelClientRegistry(openai=provider)
    monkeypatch.setattr(
        kernel_request, "get_default_model_client_registry", lambda: registry
    )
    monkeypatch.setattr(
        kernel_request, "count_payload_tokens", lambda *_args, **_kwargs: 100
    )
    monkeypatch.setattr(
        kernel_request,
        "_trajectory_settings",
        lambda: (False, str(tmp_path / "lake"), 0.05, 500, 3, 0),
    )
    monkeypatch.setattr(service_core, "get_model_set_by_task", _model_set)

    historic_payloads = [
        payload
        for index in range(18)
        for payload in (
            LLMPayload(ROLE.USER, Text(f"历史输入 {index}\n" + "甲" * 2_000)),
            LLMPayload(ROLE.ASSISTANT, Text(f"历史回答 {index}\n")),
        )
    ]
    await save_heartbeat_rolling(
        historic_payloads,
        service=service,
        workspace_path=str(tmp_path),
    )

    await _append_inbound(service, "native-inbound-a", "第一条事件，保留换行。\r\n")
    first_text, first = await service._run_heartbeat_round(
        collect_background_missions=False
    )
    assert first is not None and first.committed
    assert first.content
    assert first_text == "第一拍已经读完。"
    assert len(provider.requests) == 2
    tool_calls = _typed_parts(provider.requests[1], ROLE.ASSISTANT)
    assert any(
        isinstance(part, ToolCall)
        and part.id == "read-native-session"
        and part.args == {"path": "source.txt"}
        for part in tool_calls
    )
    (tool_result,) = _typed_parts(provider.requests[1], ROLE.TOOL_RESULT)
    assert isinstance(tool_result, ToolResult)
    assert tool_result.call_id == "read-native-session"
    assert isinstance(tool_result.value, dict)
    assert "独立工具的真实文件正文。" in tool_result.value["content"]

    await _append_inbound(service, "native-inbound-b", "第二条新事件。")
    second_text, second = await service._run_heartbeat_round(
        collect_background_missions=False
    )
    assert second is not None and second.committed
    assert second.content and second.delivery_id != first.delivery_id
    assert second_text == "第二拍看到新记录。"
    assert len(provider.requests) == 3

    second_input = provider.requests[2]
    previous_texts = [
        part.text
        for part in _typed_parts(second_input, ROLE.USER)
        if isinstance(part, Text)
    ]
    assert previous_texts.count(first.content) == 1
    assert previous_texts.count(second.content) == 1
    historic = serialize_rolling_payloads(historic_payloads)
    assert serialize_rolling_payloads(second_input)[: len(historic)] == historic
    assert _typed_parts(second_input, ROLE.TOOL_RESULT) == [tool_result]
    assert any(
        isinstance(part, Text) and part.text == "第一拍已经读完。\r\n"
        for part in _typed_parts(second_input, ROLE.ASSISTANT)
    )

    quiet_text, quiet = await service._run_heartbeat_round(
        collect_background_missions=False
    )
    assert quiet is not None and quiet.committed and not quiet.content
    assert quiet_text == "安静拍的想法。"
    assert len(provider.requests) == 4

    stored = await load_heartbeat_rolling(service=service, workspace_path=str(tmp_path))
    assert serialize_rolling_payloads(stored)[: len(historic)] == historic
    assert _typed_parts(stored, ROLE.TOOL_RESULT) == [tool_result]
    assert any(
        isinstance(part, Text) and part.text == quiet_text
        for part in _typed_parts(stored, ROLE.ASSISTANT)
    )

    for request_payloads, snapshot_value in zip(
        provider.requests, ("pool first", "pool after tool", "pool next", "pool quiet"), strict=True,
    ):
        suffix_parts = [
            part.text
            for part in _typed_parts(request_payloads, ROLE.USER)
            if isinstance(part, Text) and "<care-point-pool>" in part.text
        ]
        assert len(suffix_parts) == 1
        assert snapshot_value in suffix_parts[0]
        assert request_payloads[-1].role is ROLE.USER
        assert request_payloads[-1].content == [Text(suffix_parts[0])]
    assert "<care-point-pool>" not in str(serialize_rolling_payloads(stored))
