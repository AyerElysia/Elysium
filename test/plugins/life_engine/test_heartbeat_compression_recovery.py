"""Exercise ordinary heartbeat model requests with a synthetic kernel response."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import plugins.life_engine.service.core as service_module
from plugins.life_engine.service.heartbeat_rolling import (
    HEARTBEAT_ROLLING_FILENAME,
    copy_rolling_payloads,
    save_heartbeat_rolling,
    snapshot_dict,
)
from src.kernel.llm import ROLE, LLMPayload, Text
from test.plugins.life_engine.test_heartbeat_rolling import (
    _KernelLikeHeartbeatRequest,
    _KernelLikeHeartbeatResponse,
    _make_service,
    _patch_kernel_like_heartbeat,
)

_FEEDBACK = "<context_checkpoint_feedback"
_CONTINUITY = "synthetic model-authored continuity: 雨声原文可继续回取。"
_NARRATIVE = "synthetic ordinary narrative, not a checkpoint"
_FINAL = "synthetic terminal response after checkpoint install"
_WAKE = "synthetic new experience remains pending until maintenance completes"


class _ScriptedResponse(_KernelLikeHeartbeatResponse):
    def __init__(self, owner, payloads, message, calls):
        super().__init__(payloads, owner.context_manager)
        self.owner = owner
        self.message = message
        self.call_list = calls
        self.request_record_id = f"synthetic-response-{len(owner.sent_rounds)}"
        parts = ([Text(message)] if message else []) + calls
        self.add_payload(LLMPayload(ROLE.ASSISTANT, parts))

    def __await__(self):
        async def done():
            return self.message

        return done().__await__()

    def add_payload(self, payload):
        self.payloads = self.context_manager.add_payload(self.payloads, payload)

    async def send(self, *, stream=False):
        del stream
        return await self.owner.respond(self.payloads)


class _ScriptedRequest(_KernelLikeHeartbeatRequest):
    def __init__(self):
        super().__init__()
        self.sent_rounds: list[list[Any]] = []

    async def send(self, **_kwargs):
        return await self.respond(self.payloads)

    async def respond(self, payloads):
        self.context_manager.validate_for_send(payloads)
        self.sent_rounds.append(copy_rolling_payloads(payloads))
        return _ScriptedResponse(self, payloads, _NARRATIVE, [])


async def _prepared(tmp_path, monkeypatch, request):
    service = _make_service(tmp_path)
    service.plugin.service = service
    _patch_kernel_like_heartbeat(monkeypatch, service, request)

    async def synthetic_prompt():
        return "synthetic heartbeat subject prompt"

    monkeypatch.setattr(service, "_build_heartbeat_system_prompt", synthetic_prompt)
    monkeypatch.setattr(service, "_get_nucleus_tools", list)
    baseline = [
        LLMPayload(ROLE.USER, [Text("synthetic-old-first: 雨声\r\nexact bytes")]),
        LLMPayload(ROLE.ASSISTANT, [Text("synthetic old first response")]),
        LLMPayload(ROLE.USER, [Text("synthetic-old-second")]),
        LLMPayload(ROLE.ASSISTANT, [Text("synthetic old second response")]),
        LLMPayload(ROLE.USER, [Text("synthetic retained anchor")]),
    ]
    await save_heartbeat_rolling(
        baseline, service=service, workspace_path=str(tmp_path),
    )
    path = tmp_path / "runtime" / HEARTBEAT_ROLLING_FILENAME
    return service, baseline, path, path.read_bytes()


async def test_normal_quiet_turn_ends_after_one_request(
    tmp_path, monkeypatch,
):
    request = _ScriptedRequest()
    service, _baseline, path, before = await _prepared(
        tmp_path, monkeypatch, request,
    )
    result = await service._run_heartbeat_model(
        "", heartbeat_run_id="synthetic-normal-quiet",
    )

    assert len(request.sent_rounds) == 1
    assert result.compression_unresolved is False
    assert result.text == _NARRATIVE
    assert _NARRATIVE in str(snapshot_dict(result.rolling_payloads))
    assert path.read_bytes() == before


async def test_already_expired_deadline_raises_before_any_model_send(
    tmp_path, monkeypatch,
):
    request = _ScriptedRequest()
    service, _, path, before = await _prepared(tmp_path, monkeypatch, request)

    with pytest.raises(service_module.HeartbeatBudgetExhausted) as raised:
        await service._run_heartbeat_model(
            _WAKE, heartbeat_run_id="synthetic-initial-expired-maintenance",
            heartbeat_deadline=asyncio.get_running_loop().time() - 1.0,
        )

    assert raised.value.stage == "initial_request"
    assert request.sent_rounds == []
    assert path.read_bytes() == before
