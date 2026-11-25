"""Tests for request.py."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from src.kernel.llm.exceptions import (
    LLMConfigurationError,
    LLMRateLimitError,
    LLMTimeoutError,
    UnsupportedModalityError,
)
from src.kernel.llm.model_client.base import StreamEvent
from src.kernel.llm.model_client.openai_client import OpenAIChatClient
from src.kernel.llm.model_client.registry import ModelClientRegistry
from src.kernel.llm.monitor import MetricsCollector
from src.kernel.llm.payload import (
    Image,
    LLMPayload,
    LLMUsable,
    Text,
    ToolCall,
    ToolResult,
)
from src.kernel.llm.policy import (
    RoundRobinPolicy,
    create_default_policy,
    create_policy,
    set_default_policy_factory,
)
from src.kernel.llm.policy.failover import FailoverPolicy
from src.kernel.llm.request import LLMRequest
from src.kernel.llm.roles import ROLE

# ============================================================================
# Mock Client for Testing
# ============================================================================


class MockChatClient:
    """Mock ChatModelClient for testing."""

    def __init__(
        self,
        responses: list[Any] | None = None,
    ) -> None:
        """Initialize with predefined responses."""
        self.responses = responses or []
        self.call_count = 0

    async def create(
        self,
        *,
        model_name: str,
        payloads: list[LLMPayload],
        tools: list[LLMUsable],
        request_name: str,
        model_set: Any,
        stream: bool,
    ) -> tuple[
        str | None, list[dict[str, Any]] | None, AsyncIterator[StreamEvent] | None
    ]:
        """Return predefined response or default success response."""
        if self.call_count < len(self.responses):
            response = self.responses[self.call_count]
            self.call_count += 1
            if isinstance(response, Exception):
                raise response
            return response

        # Default success response
        if stream:

            async def stream_gen():
                for chunk in ["Hello", " world", "!"]:
                    yield StreamEvent(text_delta=chunk)

            return None, None, stream_gen()
        else:
            return "Success response!", None, None


# ============================================================================
# Test Fixtures
# ============================================================================


@pytest.fixture
def mock_model_set() -> list[dict[str, Any]]:
    """Valid model set for testing."""
    return [
        {
            "api_provider": "openai",
            "base_url": "https://api.openai.com/v1",
            "model_identifier": "gpt-4",
            "api_key": "sk-test-key-1",
            "client_type": "openai",
            "max_retry": 2,
            "timeout": 30.0,
            "retry_interval": 1.0,
            "price_in": 0.00003,
            "price_out": 0.00006,
            "temperature": 0.7,
            "max_tokens": 4096,
            "max_context": 32768,
            "tool_call_compat": False,
            "extra_params": {"context_reserve_ratio": 0.1, "context_reserve_tokens": 0},
        },
        {
            "api_provider": "openai",
            "base_url": "https://api.openai.com/v1",
            "model_identifier": "gpt-3.5-turbo",
            "api_key": "sk-test-key-2",
            "client_type": "openai",
            "max_retry": 1,
            "timeout": 30.0,
            "retry_interval": 0.5,
            "price_in": 0.00001,
            "price_out": 0.00002,
            "temperature": 0.7,
            "max_tokens": 4096,
            "max_context": 32768,
            "tool_call_compat": False,
            "extra_params": {"context_reserve_ratio": 0.1, "context_reserve_tokens": 0},
        },
    ]


@pytest.fixture
def sample_payloads() -> list[LLMPayload]:
    """Sample payloads for testing."""
    return [
        LLMPayload(ROLE.SYSTEM, Text("You are helpful.")),
        LLMPayload(ROLE.USER, Text("Hello!")),
    ]


# ============================================================================
# LLMRequest Tests
# ============================================================================


class TestLLMRequest:
    """Test cases for LLMRequest."""

    def test_request_creation(self, mock_model_set: list[dict[str, Any]]) -> None:
        """Test creating LLMRequest."""
        request = LLMRequest(mock_model_set, "test_request")
        assert request.model_set == mock_model_set
        assert request.request_name == "test_request"
        assert request.payloads == []
        assert request.policy is not None
        assert request.clients is not None
        assert request.enable_metrics is True

    def test_request_with_custom_payloads(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        """Test creating LLMRequest with custom payloads."""
        payloads = [LLMPayload(ROLE.USER, Text("Hello"))]
        request = LLMRequest(mock_model_set, "test", payloads=payloads)
        assert request.payloads == payloads

    def test_request_default_initialization(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        """Test that request initializes default values."""
        request = LLMRequest(mock_model_set, "test", payloads=None)
        assert request.payloads == []
        assert isinstance(request.policy, FailoverPolicy)
        assert request.clients is not None  # ModelClientRegistry

    def test_create_default_policy_without_config_uses_load_balanced(self) -> None:
        """Test default policy fallback when model config is not initialized."""
        set_default_policy_factory(None)
        policy = create_default_policy()
        assert isinstance(policy, FailoverPolicy)

    def test_create_default_policy_uses_injected_factory(self) -> None:
        """Test default policy respects injected factory from upper layer."""
        try:
            set_default_policy_factory(lambda: create_policy("round_robin"))
            policy = create_default_policy()
            assert isinstance(policy, RoundRobinPolicy)
        finally:
            set_default_policy_factory(None)

    def test_add_payload(self, mock_model_set: list[dict[str, Any]]) -> None:
        """Test add_payload method."""
        request = LLMRequest(mock_model_set, "test")
        payload1 = LLMPayload(ROLE.USER, Text("Hello"))
        payload2 = LLMPayload(ROLE.USER, Text("World"))

        result = request.add_payload(payload1)
        assert result is request  # Returns self for chaining
        assert len(request.payloads) == 1

        request.add_payload(payload2)
        assert len(request.payloads) == 1
        assert request.payloads[0].role == ROLE.USER
        assert request.payloads[0].content[0].text == "Hello"
        assert request.payloads[0].content[1].text == "World"

    def test_add_payload_at_position(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        """Test add_payload with position parameter."""
        request = LLMRequest(mock_model_set, "test")
        payload1 = LLMPayload(ROLE.USER, Text("First"))
        payload2 = LLMPayload(ROLE.ASSISTANT, Text("Second"))
        payload3 = LLMPayload(ROLE.USER, Text("Third"))

        request.add_payload(payload1)
        request.add_payload(payload2)
        request.add_payload(payload3, position=1)

        assert request.payloads[0].content[0].text == "First"
        assert request.payloads[1].content[0].text == "Third"
        assert request.payloads[2].content[0].text == "Second"

    def test_chaining_add_payload(self, mock_model_set: list[dict[str, Any]]) -> None:
        """Test chaining add_payload calls."""
        request = (
            LLMRequest(mock_model_set, "test")
            .add_payload(LLMPayload(ROLE.USER, Text("Hello")))
            .add_payload(LLMPayload(ROLE.ASSISTANT, Text("Hi")))
            .add_payload(LLMPayload(ROLE.USER, Text("How are you?")))
        )
        assert len(request.payloads) == 3

    @pytest.mark.parametrize("stream,force_stream", [(False, False), (True, False), (False, True)])
    async def test_concurrent_openai_usage_stays_with_the_response(
        self,
        mock_model_set: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
        stream: bool,
        force_stream: bool,
    ) -> None:
        """An overlapping response without usage does not take another response's counts."""
        collector = MetricsCollector()
        attempts = []
        monkeypatch.setattr("src.kernel.llm.request.get_global_collector", lambda: collector)
        monkeypatch.setattr("src.kernel.llm.request.record_trajectory", lambda event, **_: attempts.append(event))
        both_started = asyncio.Event()
        started = 0

        async def create(**params):
            nonlocal started
            started += 1
            if started == 2:
                both_started.set()
            await both_started.wait()
            content = params["messages"][0]["content"]
            usage = None if content == "without-usage" else {
                "prompt_tokens": 120,
                "completion_tokens": 30,
                "total_tokens": 150,
                "prompt_tokens_details": {"cached_tokens": 90, "cache_creation_input_tokens": 10},
                "unknown_private_field": "omitted",
            }
            if not params["stream"]:
                message = SimpleNamespace(content=content, tool_calls=None)
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=message)],
                    usage=usage,
                    _request_id=f"req_{content}",
                )

            async def chunks():
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=content))])
                if usage is not None:
                    yield SimpleNamespace(choices=[], usage={"prompt_tokens": 12})
                    yield SimpleNamespace(choices=[], usage=usage)

            class Stream:
                response = SimpleNamespace(headers={
                    "x-request-id": f"req_{content}",
                    "authorization": "omitted",
                })

                def __aiter__(self):
                    return chunks()

            return Stream()

        client = OpenAIChatClient()
        sdk = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        monkeypatch.setattr(client, "_get_client", lambda *_, **__: sdk)
        models = [{**mock_model_set[0], "force_stream_mode": force_stream}]

        def make_request(name):
            request = LLMRequest(models, name, clients=ModelClientRegistry(openai=client))
            return request.add_payload(LLMPayload(ROLE.USER, Text(name)))

        a, b = await asyncio.gather(
            make_request("with-usage").send(stream=stream),
            make_request("without-usage").send(stream=stream),
        )
        if stream:
            assert collector.get_recent_history() == []
            assert attempts == []

        async def collect(response, iterate=False):
            if iterate:
                return "".join([chunk async for chunk in response])
            return await response

        assert await asyncio.gather(collect(a, stream), collect(b)) == [
            "with-usage", "without-usage",
        ]
        history = {item.request_name: item for item in collector.get_recent_history()}
        assert len(collector.get_recent_history()) == len(attempts) == 2
        assert history["with-usage"].tokens_in == 120
        assert history["with-usage"].tokens_out == 30
        assert history["with-usage"].extra["cache_read_input_tokens"] == 90
        assert history["with-usage"].extra["cache_creation_input_tokens"] == 10
        assert history["without-usage"].tokens_in is None
        assert history["without-usage"].extra == {}
        by_name = {attempt["request_name"]: attempt for attempt in attempts}
        with_usage = by_name["with-usage"]
        assert with_usage["usage"] == {
            "prompt_tokens": 120,
            "completion_tokens": 30,
            "total_tokens": 150,
            "cache_read_input_tokens": 90,
            "cache_creation_input_tokens": 10,
        }
        assert with_usage["metadata"]["provider_usage_reported"] == {
            "prompt_tokens": 120,
            "completion_tokens": 30,
            "total_tokens": 150,
            "prompt_tokens_details": {"cached_tokens": 90, "cache_creation_input_tokens": 10},
        }
        assert with_usage["metadata"]["inspector_request_id"] == a.request_record_id
        assert with_usage["metadata"]["provider_request_id"] == "req_with-usage"
        without_usage = by_name["without-usage"]
        assert without_usage["usage"] == {}
        assert "provider_usage_reported" not in without_usage["metadata"]
        assert without_usage["metadata"]["provider_request_id"] == "req_without-usage"


    @pytest.mark.parametrize("cancel", [False, True])
    async def test_stream_usage_records_only_its_own_failed_attempt(
        self,
        mock_model_set: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
        cancel: bool,
    ) -> None:
        collector = MetricsCollector()
        attempts = []
        monkeypatch.setattr("src.kernel.llm.request.get_global_collector", lambda: collector)
        monkeypatch.setattr("src.kernel.llm.request.record_trajectory", lambda event, **_: attempts.append(event))
        waiting = asyncio.Event()
        closed = asyncio.Event()

        class Stream:
            response = SimpleNamespace(headers={"x-request-id": "invalid\nrequest-id"})

            async def __aiter__(self):
                yield SimpleNamespace(choices=[], usage={"prompt_tokens": 77})
                if cancel:
                    waiting.set()
                    await asyncio.Future()
                raise RuntimeError("provider stream interrupted")

            async def aclose(self):
                closed.set()

        async def create(**_):
            return Stream()

        client = OpenAIChatClient()
        sdk = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        monkeypatch.setattr(client, "_get_client", lambda *_, **__: sdk)
        request = LLMRequest(mock_model_set[:1], "interrupted", clients=ModelClientRegistry(openai=client))
        response = await request.add_payload(LLMPayload(ROLE.USER, Text("fixture"))).send(stream=True)
        assert collector.get_recent_history() == []
        assert attempts == []

        async def consume():
            await response

        task = asyncio.create_task(consume())
        if cancel:
            await asyncio.wait_for(waiting.wait(), timeout=1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            error_type = "CancelledError"
        else:
            with pytest.raises(RuntimeError, match="provider stream interrupted"):
                await task
            error_type = "RuntimeError"
        assert closed.is_set()
        history = collector.get_recent_history()
        assert len(history) == len(attempts) == 1
        assert history[0].tokens_in == 77
        assert history[0].error_type == error_type
        assert history[0].success is False
        if not cancel:
            assert history[0].error == "provider stream interrupted"
        assert attempts[0]["success"] is False
        assert attempts[0]["usage"] == {"prompt_tokens": 77}
        assert "provider_request_id" not in attempts[0]["metadata"]


class TestValidateModelSet:
    """Test cases for _validate_model_set function."""

    def test_valid_model_set(self, mock_model_set: list[dict[str, Any]]) -> None:
        """Test validation of valid model set."""
        from src.kernel.llm.request import _validate_model_set

        result = _validate_model_set(mock_model_set)
        assert result == mock_model_set

    def test_empty_model_set(self) -> None:
        """Test validation of empty model set."""
        from src.kernel.llm.request import _validate_model_set

        with pytest.raises(
            LLMConfigurationError, match="model_set 必须是非空 list\\[dict\\]"
        ):
            _validate_model_set([])

    def test_model_set_not_a_list(self) -> None:
        """Test validation when model_set is not a list."""
        from src.kernel.llm.request import _validate_model_set

        with pytest.raises(
            LLMConfigurationError, match="model_set 必须是非空 list\\[dict\\]"
        ):
            _validate_model_set("not_a_list")  # type: ignore

    def test_model_set_with_non_dict_elements(self) -> None:
        """Test validation when model_set contains non-dict elements."""
        from src.kernel.llm.request import _validate_model_set

        with pytest.raises(
            LLMConfigurationError, match="model_set 必须是 list\\[dict\\]"
        ):
            _validate_model_set([1, 2, 3])  # type: ignore


class TestValidateModelEntry:
    """Test cases for _validate_model_entry function."""

    def test_valid_model_entry(self) -> None:
        """Test validation of valid model entry."""
        from src.kernel.llm.request import _validate_model_entry

        model = {
            "api_provider": "openai",
            "base_url": "https://api.openai.com/v1",
            "model_identifier": "gpt-4",
            "api_key": "sk-test",
            "client_type": "openai",
            "max_retry": 2,
            "timeout": 30.0,
            "retry_interval": 1.0,
            "price_in": 0.00003,
            "price_out": 0.00006,
            "temperature": 0.7,
            "max_tokens": 4096,
            "max_context": 32768,
            "extra_params": {},
        }
        result = _validate_model_entry(model)
        assert result == model
        assert "sk-test" not in repr(result)
        assert "<redacted>" in repr(result)

    def test_missing_required_fields(self) -> None:
        """Test validation with missing required fields."""
        from src.kernel.llm.request import _validate_model_entry

        model = {"api_provider": "openai", "base_url": "https://api.openai.com/v1"}
        with pytest.raises(LLMConfigurationError, match="model_set 元素缺少字段"):
            _validate_model_entry(model)

    def test_invalid_extra_params(self) -> None:
        """Test validation with invalid extra_params."""
        from src.kernel.llm.request import _validate_model_entry

        model = {
            "api_provider": "openai",
            "base_url": "https://api.openai.com/v1",
            "model_identifier": "gpt-4",
            "api_key": "sk-test",
            "client_type": "openai",
            "max_retry": 2,
            "timeout": 30.0,
            "retry_interval": 1.0,
            "price_in": 0.00003,
            "price_out": 0.00006,
            "temperature": 0.7,
            "max_tokens": 4096,
            "max_context": 32768,
            "extra_params": "not_a_dict",  # type: ignore
        }
        with pytest.raises(
            LLMConfigurationError, match="model.extra_params 必须是 dict"
        ):
            _validate_model_entry(model)

    def test_invalid_tool_call_compat(self) -> None:
        """Test validation with invalid tool_call_compat type."""
        from src.kernel.llm.request import _validate_model_entry

        model = {
            "api_provider": "openai",
            "base_url": "https://api.openai.com/v1",
            "model_identifier": "gpt-4",
            "api_key": "sk-test",
            "client_type": "openai",
            "max_retry": 2,
            "timeout": 30.0,
            "retry_interval": 1.0,
            "price_in": 0.00003,
            "price_out": 0.00006,
            "temperature": 0.7,
            "max_tokens": 4096,
            "max_context": 32768,
            "tool_call_compat": "true",  # type: ignore
            "extra_params": {},
        }
        with pytest.raises(
            LLMConfigurationError, match="model.tool_call_compat 必须是 bool"
        ):
            _validate_model_entry(model)


class TestNormalizeToolResultPayload:
    """Test cases for _normalize_tool_result_payload function."""

    def test_non_tool_result_payload_unchanged(self) -> None:
        """Test that non-TOOL_RESULT payloads are unchanged."""
        from src.kernel.llm.request import _normalize_tool_result_payload

        payload = LLMPayload(ROLE.USER, Text("Hello"))
        result = _normalize_tool_result_payload(payload)
        assert result is payload

    def test_tool_result_with_tool_result_content(self) -> None:
        """Test TOOL_RESULT payload with ToolResult content."""
        from src.kernel.llm.request import _normalize_tool_result_payload

        result = ToolResult(value={"output": "success"}, call_id="call_123")
        payload = LLMPayload(ROLE.TOOL_RESULT, result)
        normalized = _normalize_tool_result_payload(payload)

        assert normalized.role == ROLE.TOOL_RESULT
        assert len(normalized.content) == 1
        assert isinstance(normalized.content[0], ToolResult)

    def test_tool_result_with_text_content(self) -> None:
        """Test TOOL_RESULT payload with Text content."""
        from src.kernel.llm.request import _normalize_tool_result_payload

        payload = LLMPayload(ROLE.TOOL_RESULT, Text("Result text"))
        normalized = _normalize_tool_result_payload(payload)

        assert normalized.role == ROLE.TOOL_RESULT
        assert isinstance(normalized.content[0], Text)

    def test_tool_result_with_mixed_content(self) -> None:
        """Test TOOL_RESULT payload with mixed content types."""
        from src.kernel.llm.request import _normalize_tool_result_payload

        payload = LLMPayload(
            ROLE.TOOL_RESULT,
            [
                ToolResult(value={"result": "ok"}, call_id="call_123"),
                Text("Additional info"),
                "raw_string",  # Should be converted to Text
            ],
        )
        normalized = _normalize_tool_result_payload(payload)

        assert len(normalized.content) == 3
        assert isinstance(normalized.content[0], ToolResult)
        assert isinstance(normalized.content[1], Text)
        assert isinstance(normalized.content[2], Text)


class TestExtractTools:
    """Test cases for _extract_tools function."""

    def test_extract_tools_from_payloads(self) -> None:
        """Test extracting tools from payloads."""

        class MockTool:
            @classmethod
            def to_schema(cls) -> dict:
                return {"name": "mock_tool"}

        from src.kernel.llm.request import _extract_tools

        payloads = [
            LLMPayload(ROLE.USER, Text("Hello")),
            LLMPayload(ROLE.TOOL, MockTool),
            LLMPayload(ROLE.TOOL, MockTool),
        ]
        tools = _extract_tools(payloads)

        assert len(tools) == 2
        assert all(t is MockTool for t in tools)

    def test_extract_tools_from_non_tool_roles(self) -> None:
        """Test that non-TOOL roles don't extract tools."""
        from src.kernel.llm.request import _extract_tools

        payloads = [
            LLMPayload(ROLE.SYSTEM, Text("System")),
            LLMPayload(ROLE.USER, Text("User")),
            LLMPayload(ROLE.ASSISTANT, Text("Assistant")),
        ]
        tools = _extract_tools(payloads)

        assert len(tools) == 0

    def test_extract_tools_supports_class_and_instance(self) -> None:
        """Test that TOOL payload can contain both usable classes and instances."""

        class ClassTool:
            @classmethod
            def to_schema(cls) -> dict:
                return {"name": "class_tool"}

        class InstanceTool:
            def to_schema(self) -> dict:
                return {"name": "instance_tool"}

        class InvalidTool:
            pass

        from src.kernel.llm.request import _extract_tools

        payloads = [
            LLMPayload(ROLE.TOOL, [ClassTool, InstanceTool(), InvalidTool]),
        ]

        tools = _extract_tools(payloads)

        assert len(tools) == 2
        assert tools[0] is ClassTool
        assert isinstance(tools[1], InstanceTool)


class TestLLMRequestSend:
    """Test cases for LLMRequest.send method."""

    async def test_send_records_related_ids_without_reusing_request_or_attempt_ids(
        self,
        mock_model_set: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        captured: list[dict[str, Any]] = []
        monkeypatch.setattr(
            "src.kernel.llm.request.record_trajectory",
            lambda event, **_kwargs: captured.append(dict(event)),
        )
        monkeypatch.setattr(
            "src.kernel.llm.request._trajectory_settings",
            lambda: (True, "unused", 0.0, 1, 1, 0),
        )
        request = LLMRequest(
            mock_model_set,
            "life_chatter",
            trajectory_metadata={"consciousness_instance_id": "presence-1"},
            trace_id="trace-1",
            stream_id="stream-1",
            heartbeat_run_id="heartbeat-1",
            call_id="call-1",
        )
        request.add_payload(LLMPayload(ROLE.USER, Text("Hello")))
        request.clients.openai = MockChatClient()

        await request.send(stream=False)

        assert len(captured) == 1
        event = captured[0]
        assert event["trace_id"] == "trace-1"
        assert event["stream_id"] == "stream-1"
        assert event["heartbeat_run_id"] == "heartbeat-1"
        assert event["call_id"] == "call-1"
        assert event["metadata"]["consciousness_instance_id"] == "presence-1"
        assert event["request_id"].startswith("req_")
        assert event["attempt_id"].startswith("attempt_")
        assert event["request_id"] != event["trace_id"]
        assert event["attempt_id"] != event["trace_id"]

    async def test_send_success_non_streaming(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        """Test successful send with non-streaming."""
        request = LLMRequest(mock_model_set, "test")
        request.add_payload(LLMPayload(ROLE.USER, Text("Hello")))

        # Mock the client
        mock_client = MockChatClient()
        request.clients.openai = mock_client

        response = await request.send(stream=False)
        assert response.message == "Success response!"

    async def test_send_rejects_media_before_client_call_when_all_models_are_text_only(
        self,
        mock_model_set: list[dict[str, Any]],
    ) -> None:
        request = LLMRequest(mock_model_set, "text_only_media")
        request.add_payload(
            LLMPayload(
                ROLE.USER,
                Image(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
                    "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
                ),
            )
        )
        mock_client = MockChatClient()
        request.clients.openai = mock_client

        with pytest.raises(UnsupportedModalityError, match="没有模型支持"):
            await request.send(stream=False)

        assert mock_client.call_count == 0

    async def test_send_applies_token_budget_trimming(
        self, mock_model_set: list[dict[str, Any]], monkeypatch
    ) -> None:
        """Test that model max_context budget triggers payload trimming."""

        class CaptureClient(MockChatClient):
            def __init__(self) -> None:
                super().__init__()
                self.last_payloads: list[LLMPayload] = []

            async def create(self, **kwargs):  # type: ignore[override]
                self.last_payloads = kwargs["payloads"]
                return "ok", None, None

        mock_model_set[0]["max_context"] = 120
        mock_model_set[0]["max_tokens"] = 20
        mock_model_set[0]["extra_params"]["context_reserve_ratio"] = 0.0
        mock_model_set[0]["extra_params"]["context_reserve_tokens"] = 0

        request = LLMRequest(mock_model_set, "test")
        for idx in range(6):
            request.add_payload(LLMPayload(ROLE.USER, Text(f"q{idx}")))
            request.add_payload(LLMPayload(ROLE.ASSISTANT, Text(f"a{idx}")))

        monkeypatch.setattr(
            "src.kernel.llm.request.count_payload_tokens",
            lambda payloads, model_identifier: len(payloads) * 30,
        )

        capture_client = CaptureClient()
        request.clients.openai = capture_client

        response = await request.send(stream=False)

        assert len(capture_client.last_payloads) < 12
        assert len(response.payloads) == 12

    async def test_send_applies_task_context_tokens(
        self, mock_model_set: list[dict[str, Any]], monkeypatch
    ) -> None:
        """Task input budget compresses before the model hard context limit."""

        class CaptureClient(MockChatClient):
            def __init__(self) -> None:
                super().__init__()
                self.last_payloads: list[LLMPayload] = []

            async def create(self, **kwargs):  # type: ignore[override]
                self.last_payloads = kwargs["payloads"]
                return "ok", None, None

        mock_model_set[0]["max_context"] = 1000
        mock_model_set[0]["max_tokens"] = 20
        mock_model_set[0]["context_tokens"] = 120

        request = LLMRequest(mock_model_set, "test")
        for idx in range(6):
            request.add_payload(LLMPayload(ROLE.USER, Text(f"q{idx}")))
            request.add_payload(LLMPayload(ROLE.ASSISTANT, Text(f"a{idx}")))

        monkeypatch.setattr(
            "src.kernel.llm.request.count_payload_tokens",
            lambda payloads, model_identifier: len(payloads) * 30,
        )

        capture_client = CaptureClient()
        request.clients.openai = capture_client

        await request.send(stream=False)

        assert len(capture_client.last_payloads) <= 4

    async def test_send_reports_exact_registered_context_delivery(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        delivery_id = "delivery-exact-1"
        suffix = f"<delivery>{delivery_id}</delivery>\nCURRENT_STATE"
        request = LLMRequest(mock_model_set, "test")
        request.add_payload(LLMPayload(ROLE.USER, Text(suffix)))
        request.register_context_delivery(delivery_id, suffix, marker="<delivery>")
        request.clients.openai = MockChatClient()

        response = await request.send(stream=False)
        receipt = response.effective_context_receipt(delivery_id)

        assert receipt is not None
        assert receipt.exact_present is True
        assert receipt.effective_utf8_bytes == len(suffix.encode("utf-8"))
        assert (
            receipt.effective_sha256
            == hashlib.sha256(suffix.encode("utf-8")).hexdigest()
        )
        assert suffix not in repr(receipt)
        assert response.final_request_id
        assert response.final_attempt_id
        assert datetime.fromisoformat(response.final_completed_at).tzinfo is not None
        completed_at = response.final_completed_at
        await response
        assert response.final_completed_at == completed_at

    async def test_send_reports_registered_context_trim_fail_closed(
        self,
        mock_model_set: list[dict[str, Any]],
        monkeypatch,
    ) -> None:
        delivery_id = "delivery-trimmed-1"
        suffix = f"<delivery>{delivery_id}</delivery>\n" + ("x" * 500)
        mock_model_set[0]["max_context"] = 1000
        mock_model_set[0]["max_tokens"] = 20
        mock_model_set[0]["context_tokens"] = 120
        request = LLMRequest(mock_model_set[:1], "test")
        request.add_payload(LLMPayload(ROLE.USER, Text(suffix)))
        request.register_context_delivery(delivery_id, suffix, marker="<delivery>")
        request.clients.openai = MockChatClient()

        monkeypatch.setattr(
            "src.kernel.llm.request.count_payload_tokens",
            lambda payloads, model_identifier: sum(
                len(part.text)
                for payload in payloads
                for part in payload.content
                if isinstance(part, Text)
            ),
        )

        response = await request.send(stream=False)
        receipt = response.effective_context_receipt(delivery_id)

        assert receipt is not None
        assert receipt.exact_present is False
        assert receipt.effective_utf8_bytes is not None
        assert receipt.effective_utf8_bytes < receipt.expected_utf8_bytes
        assert receipt.effective_sha256 != receipt.expected_sha256

    async def test_send_reports_exact_registered_tool_result_delivery(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        delivery_id = "memory-recall-delivery-1"
        result = ToolResult(
            value={"memory_recall_delivery_id": delivery_id, "content": "完整正文"},
            call_id="call-memory-1",
            name="tool-nucleus_read_memory_boundary",
        )
        expected = result.to_text()
        request = LLMRequest(mock_model_set, "test")
        request.add_payload(LLMPayload(ROLE.USER, Text("read the exact memory")))
        request.add_payload(
            LLMPayload(
                ROLE.ASSISTANT,
                ToolCall(
                    id="call-memory-1",
                    name="tool-nucleus_read_memory_boundary",
                    args={},
                ),
            )
        )
        request.add_payload(LLMPayload(ROLE.TOOL_RESULT, result))
        request.register_context_delivery(
            delivery_id,
            expected,
            marker=delivery_id,
            part_kind="tool_result",
        )
        request.clients.openai = MockChatClient()

        response = await request.send(stream=False)
        receipt = response.effective_context_receipt(delivery_id)

        assert receipt is not None
        assert receipt.exact_present is True
        assert receipt.part_kind == "tool_result"
        assert (
            receipt.expected_sha256
            == hashlib.sha256(expected.encode("utf-8")).hexdigest()
        )

    async def test_context_receipt_uses_final_successful_retry_attempt(
        self,
        mock_model_set: list[dict[str, Any]],
        monkeypatch,
    ) -> None:
        delivery_id = "delivery-final-attempt"
        generated_ids: list[tuple[str, str]] = []

        def new_id(prefix: str) -> str:
            value = f"{prefix}_{len(generated_ids)}"
            generated_ids.append((prefix, value))
            return value

        monkeypatch.setattr("src.kernel.llm.request.new_trajectory_id", new_id)
        suffix = f"<delivery>{delivery_id}</delivery>\n" + ("x" * 500)
        first = {**mock_model_set[0], "max_retry": 0, "context_tokens": 900}
        second = {**mock_model_set[1], "max_retry": 0, "context_tokens": 120}
        first["max_context"] = second["max_context"] = 1000
        first["max_tokens"] = second["max_tokens"] = 20
        request = LLMRequest(
            [first, second],
            "test",
            policy=create_policy("load_balanced"),
        )
        request.add_payload(LLMPayload(ROLE.USER, Text(suffix)))
        request.register_context_delivery(delivery_id, suffix, marker="<delivery>")
        request.clients.openai = MockChatClient(
            responses=[LLMTimeoutError("first failed"), ("ok", None, None)]
        )
        monkeypatch.setattr(
            "src.kernel.llm.request.count_payload_tokens",
            lambda payloads, model_identifier: sum(
                len(part.text)
                for payload in payloads
                for part in payload.content
                if isinstance(part, Text)
            ),
        )

        response = await request.send(stream=False)
        receipt = response.effective_context_receipt(delivery_id)

        assert response.message == "ok"
        assert response.final_request_id == [v for p, v in generated_ids if p == "req"][-1]
        assert response.final_attempt_id == [v for p, v in generated_ids if p == "attempt"][-1]
        assert len([v for p, v in generated_ids if p == "attempt"]) == 2
        assert receipt is not None
        assert receipt.exact_present is False
        assert receipt.effective_utf8_bytes is not None
        assert receipt.effective_utf8_bytes < receipt.expected_utf8_bytes

    async def test_send_success_streaming(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        """Test successful send with streaming."""
        request = LLMRequest(mock_model_set, "test")
        request.add_payload(LLMPayload(ROLE.USER, Text("Hello")))

        mock_client = MockChatClient()
        request.clients.openai = mock_client

        response = await request.send(stream=True)

        # Collect streamed content
        chunks = []
        async for chunk in response:
            chunks.append(chunk)

        assert " ".join(chunks) == "Hello  world !"

    async def test_send_with_tool_calls(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        """Test send with tool calls in response."""
        request = LLMRequest(mock_model_set, "test")
        request.add_payload(LLMPayload(ROLE.USER, Text("Hello")))

        # Set up response with tool calls
        mock_client = MockChatClient(
            responses=[
                (
                    "Let me check that",
                    [
                        {
                            "id": "call_123",
                            "name": "get_weather",
                            "args": {"location": "Tokyo"},
                        },
                        {
                            "id": "call_456",
                            "name": "get_time",
                            "args": {"timezone": "UTC"},
                        },
                    ],
                    None,
                )
            ]
        )
        request.clients.openai = mock_client

        response = await request.send(stream=False)

        assert response.message == "Let me check that"
        assert len(response.call_list) == 2
        assert response.call_list[0].name == "get_weather"
        assert response.call_list[1].name == "get_time"

    async def test_send_with_retry_on_error(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        """Test retry mechanism on error."""
        request = LLMRequest(mock_model_set, "test")
        request.add_payload(LLMPayload(ROLE.USER, Text("Hello")))

        # First call fails, second succeeds
        mock_client = MockChatClient(
            responses=[LLMTimeoutError("Timeout"), ("Success!", None, None)]
        )
        request.clients.openai = mock_client

        response = await request.send(stream=False)
        assert response.message == "Success!"
        assert mock_client.call_count == 2

    def test_send_cancelled_error_bubbles_without_retry(
        self, mock_model_set: list[dict[str, Any]], monkeypatch
    ) -> None:
        """CancelledError should propagate immediately and skip retry flow."""
        monkeypatch.setattr(
            "src.kernel.llm.request.count_payload_tokens",
            lambda payloads, model_identifier: 0,
        )

        class CancelClient:
            def __init__(self) -> None:
                self.call_count = 0

            async def create(self, **kwargs):  # type: ignore[no-untyped-def]
                self.call_count += 1
                raise asyncio.CancelledError()

        async def _run() -> None:
            request = LLMRequest(mock_model_set, "test_cancel")
            request.add_payload(LLMPayload(ROLE.USER, Text("Hello")))
            cancel_client = CancelClient()
            request.clients.openai = cancel_client

            with pytest.raises(asyncio.CancelledError):
                await request.send(stream=False)
            assert cancel_client.call_count == 1

        asyncio.run(_run())

    async def test_send_model_switch_after_retries(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        """Test switching to next model after retries exhausted (LoadBalancedPolicy)."""
        from src.kernel.llm.policy import create_policy

        request = LLMRequest(
            mock_model_set, "test", policy=create_policy("load_balanced")
        )
        request.add_payload(LLMPayload(ROLE.USER, Text("Hello")))

        # First model fails all retries, second succeeds
        mock_client = MockChatClient(
            responses=[
                LLMTimeoutError("Timeout"),
                LLMTimeoutError("Timeout"),
                LLMTimeoutError("Timeout"),
                ("Fallback success!", None, None),
            ]
        )
        request.clients.openai = mock_client

        response = await request.send(stream=False)
        assert response.message == "Fallback success!"
        assert mock_client.call_count == 4

    async def test_send_all_models_exhausted(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        """Test when all models are exhausted."""
        # Create model set with limited retries
        limited_model_set = [
            {
                "api_provider": "openai",
                "base_url": "https://api.openai.com/v1",
                "model_identifier": "gpt-4",
                "api_key": "sk-test",
                "client_type": "openai",
                "max_retry": 0,  # No retries
                "timeout": 30.0,
                "retry_interval": 1.0,
                "price_in": 0.00003,
                "price_out": 0.00006,
                "temperature": 0.7,
                "max_tokens": 4096,
                "max_context": 32768,
                "extra_params": {},
            }
        ]

        request = LLMRequest(limited_model_set, "test")
        request.add_payload(LLMPayload(ROLE.USER, Text("Hello")))

        mock_client = MockChatClient(responses=[LLMTimeoutError("Timeout")])
        request.clients.openai = mock_client

        with pytest.raises(LLMTimeoutError):
            await request.send(stream=False)

    async def test_send_with_delay_between_retries(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        """Test that delay is applied between retries (LoadBalancedPolicy)."""
        from src.kernel.llm.policy import create_policy

        request = LLMRequest(
            mock_model_set, "test", policy=create_policy("load_balanced")
        )
        request.add_payload(LLMPayload(ROLE.USER, Text("Hello")))

        mock_client = MockChatClient(
            responses=[LLMTimeoutError("Timeout"), ("Success!", None, None)]
        )
        request.clients.openai = mock_client

        start = asyncio.get_event_loop().time()
        response = await request.send(stream=False)
        elapsed = asyncio.get_event_loop().time() - start

        assert response.message == "Success!"
        # Should have at least retry_interval delay (1.0 second)
        assert elapsed >= 0.9  # Allow small tolerance

    async def test_send_metrics_collection(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        """Test that metrics are collected on send."""
        from src.kernel.llm.monitor import get_global_collector

        # Clear global collector
        collector = get_global_collector()
        collector.clear()

        request = LLMRequest(mock_model_set, "test_request")
        request.add_payload(LLMPayload(ROLE.USER, Text("Hello")))

        mock_client = MockChatClient(responses=[("Success!", None, None)])
        request.clients.openai = mock_client

        await request.send(stream=False)

        # Check metrics were recorded
        history = collector.get_recent_history(limit=10)
        assert len(history) == 1
        assert history[0].model_name == "gpt-4"
        assert history[0].request_name == "test_request"
        assert history[0].success is True

    async def test_send_with_metrics_disabled(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        """Test send with metrics disabled."""
        from src.kernel.llm.monitor import get_global_collector

        collector = get_global_collector()
        collector.clear()

        request = LLMRequest(mock_model_set, "test", enable_metrics=False)
        request.add_payload(LLMPayload(ROLE.USER, Text("Hello")))

        mock_client = MockChatClient(responses=[("Success!", None, None)])
        request.clients.openai = mock_client

        await request.send(stream=False)

        # No metrics should be recorded
        history = collector.get_recent_history(limit=10)
        assert len(history) == 0

    async def test_send_invalid_model_identifier(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        """Test send with invalid model_identifier."""
        invalid_model_set = [
            {
                "api_provider": "openai",
                "base_url": "https://api.openai.com/v1",
                "model_identifier": "",  # Empty identifier
                "api_key": "sk-test",
                "client_type": "openai",
                "max_retry": 2,
                "timeout": 30.0,
                "retry_interval": 1.0,
                "price_in": 0.00003,
                "price_out": 0.00006,
                "temperature": 0.7,
                "max_tokens": 4096,
                "max_context": 32768,
                "extra_params": {},
            }
        ]

        request = LLMRequest(invalid_model_set, "test")
        request.add_payload(LLMPayload(ROLE.USER, Text("Hello")))

        with pytest.raises(
            LLMConfigurationError, match="model.model_identifier 必须是非空字符串"
        ):
            await request.send(stream=False)

    async def test_send_exception_classification(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        """Test that exceptions are properly classified."""
        # Create a model set with max_retry=0 to ensure exception is raised immediately
        no_retry_model_set = [{**model, "max_retry": 0} for model in mock_model_set[:1]]
        request = LLMRequest(no_retry_model_set, "test")
        request.add_payload(LLMPayload(ROLE.USER, Text("Hello")))

        # Use raw exception that should be classified
        mock_client = MockChatClient(responses=[ValueError("rate limit exceeded")])
        request.clients.openai = mock_client

        with pytest.raises(LLMRateLimitError):
            await request.send(stream=False)


# ============================================================================
# Error Logging Level Tests
# ============================================================================


class TestLLMRequestErrorLogging:
    """Test that per-attempt errors are logged at the correct level."""

    @staticmethod
    def _no_retry_model_set(
        mock_model_set: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Return a single-model set with max_retry=0 for immediate failure."""
        return [{**mock_model_set[0], "max_retry": 0}]

    async def test_5xx_api_error_logs_warning_not_error(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        """Test that LLMAPIError with status_code>=500 is logged as WARNING."""
        from unittest.mock import MagicMock, patch

        from src.kernel.llm.exceptions import LLMAPIError

        request = LLMRequest(self._no_retry_model_set(mock_model_set), "test")
        request.add_payload(LLMPayload(ROLE.USER, Text("Hello")))
        request.clients.openai = MockChatClient(
            responses=[LLMAPIError("Internal server error", status_code=500)]
        )

        mock_logger = MagicMock()
        with patch("src.kernel.llm.request.logger", mock_logger):
            with pytest.raises(LLMAPIError):
                await request.send(stream=False)

        # Per-attempt log must be a warning
        assert mock_logger.warning.called, "Expected warning for transient 5xx error"
        warning_msgs = " ".join(str(c) for c in mock_logger.warning.call_args_list)
        assert "暂时失败" in warning_msgs, "Warning should mention transient failure"
        # Per-attempt must NOT produce a bare 'LLM 请求失败' error
        error_msgs = " ".join(str(c) for c in mock_logger.error.call_args_list)
        assert "请求失败" not in error_msgs or "重试已耗尽" in error_msgs

    async def test_503_api_error_logs_warning_not_error(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        """Test that LLMAPIError with status_code=503 is logged as WARNING."""
        from unittest.mock import MagicMock, patch

        from src.kernel.llm.exceptions import LLMAPIError

        request = LLMRequest(self._no_retry_model_set(mock_model_set), "test")
        request.add_payload(LLMPayload(ROLE.USER, Text("Hello")))
        request.clients.openai = MockChatClient(
            responses=[LLMAPIError("Service unavailable", status_code=503)]
        )

        mock_logger = MagicMock()
        with patch("src.kernel.llm.request.logger", mock_logger):
            with pytest.raises(LLMAPIError):
                await request.send(stream=False)

        assert mock_logger.warning.called, "Expected warning for transient 503 error"
        warning_msgs = " ".join(str(c) for c in mock_logger.warning.call_args_list)
        assert "暂时失败" in warning_msgs
        error_msgs = " ".join(str(c) for c in mock_logger.error.call_args_list)
        assert "请求失败" not in error_msgs or "重试已耗尽" in error_msgs

    async def test_4xx_api_error_logs_error(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        """Test that LLMAPIError with status_code<500 is logged as ERROR."""
        from unittest.mock import MagicMock, patch

        from src.kernel.llm.exceptions import LLMAPIError

        request = LLMRequest(self._no_retry_model_set(mock_model_set), "test")
        request.add_payload(LLMPayload(ROLE.USER, Text("Hello")))
        request.clients.openai = MockChatClient(
            responses=[LLMAPIError("Bad request", status_code=400)]
        )

        mock_logger = MagicMock()
        with patch("src.kernel.llm.request.logger", mock_logger):
            with pytest.raises(LLMAPIError):
                await request.send(stream=False)

        mock_logger.error.assert_called()

    async def test_api_error_without_status_code_logs_error(
        self, mock_model_set: list[dict[str, Any]]
    ) -> None:
        """Test that LLMAPIError with no status_code is logged as ERROR."""
        from unittest.mock import MagicMock, patch

        from src.kernel.llm.exceptions import LLMAPIError

        request = LLMRequest(self._no_retry_model_set(mock_model_set), "test")
        request.add_payload(LLMPayload(ROLE.USER, Text("Hello")))
        request.clients.openai = MockChatClient(
            responses=[LLMAPIError("Unknown API error")]
        )

        mock_logger = MagicMock()
        with patch("src.kernel.llm.request.logger", mock_logger):
            with pytest.raises(LLMAPIError):
                await request.send(stream=False)

        mock_logger.error.assert_called()
