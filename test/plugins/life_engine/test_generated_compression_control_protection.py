"""Kernel overflow preserves settled history and exact pending delivery."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

import pytest

from plugins.life_engine.core.context_stewardship import install_context_budget_guard
from plugins.life_engine.service.heartbeat_rolling import copy_rolling_payloads
from src.kernel.llm import ROLE, LLMPayload, Text
from src.kernel.llm.context import LLMContextManager
from src.kernel.llm.exceptions import LLMContextError, LLMTimeoutError
from src.kernel.llm.policy import create_policy
from src.kernel.llm.request import LLMRequest
from src.kernel.llm.response import LLMResponse

WAKE = "[synthetic-exact-wake]\n" + "synthetic exact wake " * 17


def _cost(payloads):
    return sum(len(part.text) for payload in payloads for part in payload.content
               if isinstance(part, Text))


def _payloads():
    return [
        LLMPayload(ROLE.SYSTEM, Text("synthetic system")),
        LLMPayload(ROLE.USER, Text("archived eventually " * 50)),
        LLMPayload(ROLE.ASSISTANT, Text("synthetic reply")),
        LLMPayload(ROLE.USER, Text(WAKE)),
    ]


def _manager():
    request = SimpleNamespace(context_manager=LLMContextManager())
    install_context_budget_guard(request)
    return request.context_manager


class _Client:
    def __init__(self):
        self.sent = []
        self.outcomes = []

    async def create(self, *, payloads, **_kwargs):
        self.sent.append(copy_rolling_payloads(payloads))
        outcome = self.outcomes.pop(0) if self.outcomes else ("synthetic response", None, None)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.fixture
def local_kernel(monkeypatch):
    client = _Client()
    registry = SimpleNamespace(get_client_for_model=lambda _model: client)
    monkeypatch.setattr("src.kernel.llm.request.get_default_model_client_registry", lambda: registry)
    monkeypatch.setattr("src.kernel.llm.request.record_trajectory", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("src.kernel.llm.request.count_payload_tokens", lambda payloads, **_kwargs: _cost(payloads))
    monkeypatch.setattr(LLMResponse, "attach_to_inspector", lambda _self: None)
    return client


def _model(budget, identifier):
    return {
        "api_provider": "openai", "client_type": "openai",
        "model_identifier": identifier, "api_key": "synthetic-test-key",
        "base_url": "https://example.invalid", "max_context": 1000000,
        "max_tokens": 1, "context_tokens": budget, "max_retry": 0,
        "retry_interval": 0, "timeout": 2,
        "price_in": 0, "price_out": 0, "temperature": 0.7,
        "extra_params": {"context_reserve_ratio": 0, "context_reserve_tokens": 0},
    }


def _request(models):
    request = LLMRequest(
        models, "synthetic-generated-control", context_manager=_manager(),
        policy=create_policy("load_balanced"), enable_metrics=False,
    )
    request.payloads = _payloads()
    request.register_context_delivery(
        "synthetic-generated-delivery", WAKE, marker="[synthetic-exact-wake]",
    )
    return request


@pytest.mark.parametrize("budget_fits", [False, True])
async def test_provider_only_runs_when_exact_chain_fits(local_kernel, budget_fits):
    history = _payloads()
    request = _request([_model(_cost(history) + 20 if budget_fits else _cost(history) - 20, "main")])
    request.payloads = history
    original = deepcopy(history)
    if budget_fits:
        await request.send(stream=False)
        assert local_kernel.sent == [original]
    else:
        with pytest.raises(LLMContextError, match="model window"):
            await request.send(stream=False)
        assert local_kernel.sent == []
    assert request.payloads == original


async def test_retry_with_smaller_budget_cannot_drop_history(local_kernel):
    history = _payloads()
    request = _request([
        _model(_cost(history) + 100, "first"),
        _model(_cost(history) - 30, "fallback"),
    ])
    request.payloads = history
    original = deepcopy(history)
    local_kernel.outcomes = [LLMTimeoutError("synthetic provider timeout")]
    with pytest.raises(LLMContextError, match="model window"):
        await request.send(stream=False)
    assert local_kernel.sent == [original]
    assert request.payloads == original
