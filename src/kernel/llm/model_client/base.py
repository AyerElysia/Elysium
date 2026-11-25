from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Protocol

from ..payload import LLMPayload, LLMUsable, ReasoningText


@dataclass(frozen=True, slots=True)
class StreamEvent:
    """provider-agnostic 的流事件。"""

    text_delta: str | None = None
    reasoning_delta: str | None = None
    reasoning_signature_delta: str | None = None
    reasoning_block_type: str | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    tool_args_delta: str | None = None


@dataclass(slots=True)
class ProviderResponseMetadata:
    """Usage and request identity owned by one provider response."""

    usage: dict[str, int] = field(default_factory=dict)
    reported_usage: dict[str, int | dict[str, int]] = field(default_factory=dict)
    request_id: str | None = None


_ChatCreateValues = tuple[
    str | None,
    list[dict[str, Any]] | None,
    AsyncIterator[StreamEvent] | None,
    str | list[ReasoningText] | None,
    int | None,
]


class ChatCreateResult(_ChatCreateValues):
    """Existing chat tuple with optional request-owned provider metadata."""

    provider_metadata: ProviderResponseMetadata

    def __new__(
        cls, values: _ChatCreateValues, provider_metadata: ProviderResponseMetadata
    ) -> ChatCreateResult:
        result = super().__new__(cls, values)
        result.provider_metadata = provider_metadata
        return result


class ChatModelClient(Protocol):
    async def create(
        self,
        *,
        model_name: str,
        payloads: list[LLMPayload],
        tools: list[LLMUsable],
        request_name: str,
        model_set: Any,
        stream: bool,
    ) -> _ChatCreateValues:
        """发起一次聊天请求。

        返回五元组：
        - message: 非流时的完整文本；流式则为 None
        - tool_calls: 非流时解析出的工具调用列表；流式则为 None（将通过 StreamEvent 解析）
        - stream_iter: 流式迭代器；非流则为 None
        - reasoning_content: 非流时的推理内容；流式则为 None（将通过 StreamEvent 解析）
        - request_record_id: 请求检视器中的记录 ID；未启用时为 None
        """
        ...


class EmbeddingModelClient(Protocol):
    async def create_embedding(
        self,
        *,
        model_name: str,
        inputs: list[str],
        request_name: str,
        model_set: Any,
    ) -> list[list[float]]:
        """发起 embedding 请求并返回向量列表。"""
        ...


class RerankModelClient(Protocol):
    async def create_rerank(
        self,
        *,
        model_name: str,
        query: str,
        documents: list[Any],
        top_n: int | None,
        request_name: str,
        model_set: Any,
    ) -> list[dict[str, Any]]:
        """发起 rerank 请求并返回排序结果。"""
        ...


class SpeechModelClient(Protocol):
    async def create_speech(
        self,
        *,
        model_name: str,
        text: str,
        request_name: str,
        model_set: Any,
        voice: str = "mimo_default",
        instructions: str = "",
        output_format: str = "wav",
    ) -> bytes:
        """发起文本转语音请求并返回音频字节。"""
        ...


class ASRModelClient(Protocol):
    async def create_transcription(
        self,
        *,
        model_name: str,
        audio_bytes: bytes,
        request_name: str,
        model_set: Any,
        mime_type: str = "audio/wav",
    ) -> str:
        """发起语音转文字请求并返回识别结果。"""
        ...
