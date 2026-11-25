"""
OpenAI 模型客户端实现。

实现了 ChatModelClient、EmbeddingModelClient、RerankModelClient 协议，
基于 openai>=2.x SDK，支持异步聊天、流式输出、embedding 与 rerank。
"""

from __future__ import annotations

import inspect
import json
import re
import threading
from types import SimpleNamespace
from typing import Any, AsyncIterator

from json_repair import repair_json

from src.kernel.logger import get_logger
from src.kernel.llm.payload.tooling import LLMUsable
from src.kernel.llm.tool_call_compat import (
    build_tool_call_compat_prompt,
    parse_tool_call_compat_response,
)

from ..exceptions import (
    LLMAPIError,
    LLMConfigurationError,
    LLMContentFilterError,
    UnsupportedModalityError,
)
from ..payload import Audio, File, Image, LLMPayload, ReasoningText, Text, ToolCall, ToolResult, Video
from ..roles import ROLE
from ..token_counter import count_payload_tokens
from .base import ChatCreateResult, ProviderResponseMetadata, StreamEvent

logger = get_logger("kernel.llm.openai_client", display="OpenAI客户端")


def _log_openai_request_body(
    api_name: str,
    params: dict[str, Any],
    *,
    model_set: dict[str, Any] | None = None,
    payloads: list[LLMPayload] | None = None,
    request_name: str | None = None,
) -> int | None:
    """将 OpenAI 请求体送入请求检视器，便于在 WebUI 中核查 payload 结构。"""
    metadata: dict[str, Any] = {}
    if isinstance(model_set, dict):
        provider = model_set.get("api_provider") or model_set.get("client_type") or model_set.get("base_url")
        if provider is not None:
            metadata["api_provider"] = str(provider)
    if request_name:
        metadata["request_name"] = request_name
    if payloads:
        try:
            metadata["estimated_input_tokens"] = count_payload_tokens(
                payloads,
                model_identifier=str(params.get("model") or "cl100k_base"),
            )
        except Exception:
            pass
    try:
        from src.kernel.llm.request_inspector import capture
        return capture(api_name, params, metadata)
    except Exception:
        return None


def _build_httpx_timeout(timeout: float | None) -> Any:
    """根据总超时时间构造 httpx.Timeout 实例。

    Args:
        timeout: 总超时秒数，非正数或非数值时返回 None。

    Returns:
        httpx.Timeout 实例，或 None（不限超时）。
    """
    import httpx

    if not isinstance(timeout, (int, float)):
        return None

    total = float(timeout)
    if total <= 0:
        return None

    connect_timeout = min(total, 10.0)
    pool_timeout = min(total, 5.0)
    return httpx.Timeout(
        timeout=total,
        connect=connect_timeout,
        read=total,
        write=total,
        pool=pool_timeout,
    )


def _image_to_data_url(image: Image) -> str:
    """Build an OpenAI image data URL from already-validated media only."""
    return image.data_url


_AUDIO_MIME_TO_FORMAT: dict[str, str] = {
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
}


def _audio_mime_to_format(mime_type: str) -> str:
    """Map a validated audio MIME type to OpenAI's supported wire format."""
    try:
        return _AUDIO_MIME_TO_FORMAT[mime_type]
    except KeyError as exc:
        raise UnsupportedModalityError(
            f"OpenAI Chat Completions 不支持音频 MIME: {mime_type!r}"
        ) from exc


def _coerce_tool_arguments_json(args: Any) -> str:
    """将工具参数规范化为可安全回灌到 function.arguments 的 JSON 文本。"""
    if isinstance(args, str):
        stripped = args.strip()
        if not stripped:
            return "{}"
        try:
            normalized = json.loads(stripped)
        except Exception:
            try:
                normalized = repair_json(stripped, return_objects=True)
            except Exception:
                logger.warning("检测到非法 tool_call.arguments，已回退为 JSON 字符串字面量")
                normalized = stripped
        return json.dumps(normalized, ensure_ascii=False)

    try:
        return json.dumps(args if args is not None else {}, ensure_ascii=False)
    except Exception:
        return json.dumps(str(args), ensure_ascii=False)


def _parse_tool_arguments(args_raw: Any) -> dict[str, Any] | list[Any] | str | int | float | bool | None:
    """尽量将上游返回的 function.arguments 解析为结构化 JSON。"""
    if args_raw is None:
        return {}
    if not isinstance(args_raw, str):
        return args_raw

    stripped = args_raw.strip()
    if not stripped:
        return {}

    try:
        return json.loads(stripped)
    except Exception:
        try:
            return repair_json(stripped, return_objects=True)
        except Exception:
            return args_raw


def _to_openai_tool(tool: Any) -> dict[str, Any]:
    """将单个 LLMUsable 工具转换为 OpenAI tools 格式。

    默认自动注入 ``reason`` 必填参数；组件可用
    ``auto_reason_parameter = False`` 显式退出，不改动已声明的参数。

    Args:
        tool: 实现了 ``to_schema()`` 的工具对象。

    Returns:
        符合 OpenAI tools 格式的 dict。
    """
    schema = tool.to_schema()
    # 兼容两类 schema：
    # 1) 已经是 OpenAI tools 格式：{"type":"function","function":{...}}
    # 2) 仅 function schema：{"name":...,"description":...,"parameters":...}
    if schema.get("type") == "function" and "function" in schema:
        result: dict[str, Any] = schema
    else:
        result = {"type": "function", "function": schema}

    func = result.get("function", {})
    params = func.get("parameters", {})
    if isinstance(params, dict):
        _normalize_schema_for_grammar(params)
    props = params.get("properties", {})
    schema_has_reason = isinstance(props, dict) and "reason" in props
    execute_has_reason = _callable_accepts_reason(getattr(tool, "execute", None))
    auto_reason_enabled = getattr(tool, "auto_reason_parameter", True) is not False
    if auto_reason_enabled and not schema_has_reason and not execute_has_reason:
        props["reason"] = {
            "type": "string",
            "description": "说明你选择此动作/工具的原因",
        }
        params["properties"] = props
        required: list[str] = params.get("required", [])
        if "reason" not in required:
            required.append("reason")
        params["required"] = required
        func["parameters"] = params
        result["function"] = func

    return result


def _callable_accepts_reason(callable_obj: Any) -> bool:
    """判断可调用对象是否显式接收 ``reason`` 参数。

    Args:
        callable_obj: 待检查的可调用对象（通常是组件 ``execute``）。

    Returns:
        bool: 若显式声明 ``reason`` 或存在 ``**kwargs`` 则返回 True。
    """
    if not callable(callable_obj):
        return False

    try:
        sig = inspect.signature(callable_obj)
    except (TypeError, ValueError):
        return False

    if "reason" in sig.parameters:
        return True

    return any(
        p.kind == inspect.Parameter.VAR_KEYWORD
        for p in sig.parameters.values()
    )


def _normalize_schema_for_grammar(schema: Any) -> None:
    """就地归一化 JSON Schema，提升与 grammar 编译器的兼容性。"""
    if isinstance(schema, list):
        for item in schema:
            _normalize_schema_for_grammar(item)
        return

    if not isinstance(schema, dict):
        return

    if schema.get("default") is None:
        schema.pop("default", None)

    if schema.get("type") == "array" and "items" not in schema:
        schema["items"] = {"type": "string"}

    if schema.get("type") == "object" and "properties" not in schema:
        schema.setdefault("additionalProperties", {"type": "string"})

    for key in (
        "properties",
        "items",
        "additionalProperties",
        "anyOf",
        "allOf",
        "oneOf",
    ):
        value = schema.get(key)
        if isinstance(value, dict):
            for child in value.values():
                _normalize_schema_for_grammar(child)
        elif isinstance(value, list):
            for child in value:
                _normalize_schema_for_grammar(child)


def _should_include_tool_result_name(model_name: str, model_set: Any) -> bool:
    """Gemini 原生 function_response 要求 name；仅对 Gemini 兼容链路补充该字段。"""
    markers = [model_name]
    if isinstance(model_set, dict):
        markers.extend(
            str(model_set.get(key) or "")
            for key in ("api_provider", "base_url", "model_identifier")
        )
    return any("gemini" in marker.lower() for marker in markers if marker)


def _payloads_to_openai_messages(
    payloads: list[LLMPayload],
    *,
    include_tool_result_name: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """将内部 LLMPayload 列表转换为 OpenAI messages 与 tools 格式。

    Args:
        payloads: 待转换的 payload 列表。

    Returns:
        二元组 (messages, tools)，均为 OpenAI API 所需的 dict 列表。
    """
    messages: list[dict[str, Any]] = []
    tools: list[dict[str, Any]] = []
    tool_call_names: dict[str, str] = {}
    pending_tool_calls: list[tuple[str, str]] = []

    def consume_tool_call(call_id: str | None) -> tuple[str | None, str | None]:
        """Return and consume the matching pending tool call, if one exists."""
        if call_id:
            for index, (pending_id, pending_name) in enumerate(pending_tool_calls):
                if pending_id == call_id:
                    pending_tool_calls.pop(index)
                    return pending_id, pending_name
            return call_id, tool_call_names.get(call_id)

        if pending_tool_calls:
            return pending_tool_calls.pop(0)
        return None, None

    for payload in payloads:
        if payload.role == ROLE.TOOL:
            # TOOL role 不进入 messages；只收集 tools schema
            for item in payload.content:
                tools.append(_to_openai_tool(item))
            continue

        if payload.role == ROLE.TOOL_RESULT:
            tool_payloads: list[tuple[str | None, str | None, str]] = []
            fallback_text: str | None = None

            for part in payload.content:
                if isinstance(part, File):
                    raise UnsupportedModalityError(
                        f"OpenAI tool result 不支持媒体类型: {type(part).__name__}"
                    )
                if isinstance(part, ToolResult):
                    tool_payloads.append((part.call_id, part.name, part.to_text()))
                    continue

                if isinstance(part, Text) and fallback_text is None:
                    fallback_text = part.text
                    continue

                call_id_value = getattr(part, "call_id", None)
                call_id = call_id_value if isinstance(call_id_value, str) and call_id_value else None
                name_value = getattr(part, "name", None)
                name = name_value if isinstance(name_value, str) and name_value else None

                to_text = getattr(part, "to_text", None)
                if callable(to_text):
                    try:
                        text_value = to_text()
                        text = text_value if isinstance(text_value, str) else str(text_value)
                    except Exception:
                        text = ""
                    tool_payloads.append((call_id, name, text))

            if tool_payloads:
                for tool_call_id, tool_name, content_text in tool_payloads:
                    resolved_call_id = tool_call_id
                    resolved_name = tool_name
                    if include_tool_result_name:
                        matched_call_id, matched_name = consume_tool_call(tool_call_id)
                        resolved_call_id = resolved_call_id or matched_call_id
                        resolved_name = resolved_name or matched_name
                    message = {
                        "role": "tool",
                        "content": content_text,
                        **({"tool_call_id": resolved_call_id} if resolved_call_id else {}),
                    }
                    if include_tool_result_name:
                        if resolved_name:
                            message["name"] = resolved_name
                    messages.append(message)
            else:
                content_text = fallback_text or ""
                if include_tool_result_name:
                    resolved_call_id, resolved_name = consume_tool_call(None)
                    if resolved_call_id and resolved_name:
                        messages.append(
                            {
                                "role": "tool",
                                "content": content_text,
                                "tool_call_id": resolved_call_id,
                                "name": resolved_name,
                            }
                        )
                    else:
                        # Gemini rejects orphan function responses without a name.
                        # Preserve their text as ordinary context instead.
                        messages.append({"role": "user", "content": content_text})
                else:
                    messages.append({"role": "tool", "content": content_text})
            continue

        role = payload.role.value

        if payload.role == ROLE.ASSISTANT:
            tool_calls_list: list[dict[str, Any]] = []
            text_parts: list[str] = []
            reasoning_parts: list[str] = []

            for idx, part in enumerate(payload.content):
                if isinstance(part, ToolCall):
                    args_text = _coerce_tool_arguments_json(part.args)
                    call_id = part.id or f"call_{idx}"
                    if call_id and part.name:
                        tool_call_names[call_id] = part.name
                        pending_tool_calls.append((call_id, part.name))
                    tool_calls_list.append(
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": part.name,
                                "arguments": args_text,
                            },
                        }
                    )
                    continue

                if isinstance(part, ReasoningText):
                    reasoning_parts.append(part.text)
                    continue

                if isinstance(part, Text):
                    text_parts.append(part.text)
                    continue

            reasoning_content = "".join(reasoning_parts)
            if tool_calls_list:
                message: dict[str, Any] = {
                    "role": role,
                    "content": "".join(text_parts),
                    "tool_calls": tool_calls_list,
                }
                if reasoning_content:
                    message["reasoning_content"] = reasoning_content
                messages.append(message)
                continue

            if all(isinstance(part, (Text, ReasoningText)) for part in payload.content):
                message = {"role": role, "content": "".join(text_parts)}
                if reasoning_content:
                    message["reasoning_content"] = reasoning_content
                messages.append(message)
                continue

        # 单纯文本消息走简洁格式
        if len(payload.content) == 1 and isinstance(payload.content[0], Text):
            messages.append({"role": role, "content": payload.content[0].text})
            continue

        # 多模态内容
        parts: list[dict[str, Any]] = []
        reasoning_parts: list[str] = []
        for part in payload.content:
            if isinstance(part, Text):
                parts.append({"type": "text", "text": part.text})
            elif isinstance(part, ReasoningText):
                reasoning_parts.append(part.text)
            elif isinstance(part, Image):
                parts.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": _image_to_data_url(part)},
                    }
                )
            elif isinstance(part, Audio):
                parts.append(
                    {
                        "type": "input_audio",
                        "input_audio": {
                            "data": part.value,
                            "format": _audio_mime_to_format(part.mime_type),
                        },
                    }
                )
            elif isinstance(part, Video):
                raise UnsupportedModalityError(
                    "OpenAI Chat Completions 当前不支持视频输入"
                )
            else:
                raise UnsupportedModalityError(
                    f"OpenAI serializer 不支持内容类型: {type(part).__name__}"
                )

        message = {"role": role, "content": parts}
        if payload.role == ROLE.ASSISTANT and reasoning_parts:
            message["reasoning_content"] = "".join(reasoning_parts)
        messages.append(message)

    return messages, tools


def _parse_completion_message(
    msg: Any,
) -> tuple[str, list[dict[str, Any]], str | None]:
    """从 OpenAI 响应消息对象中提取文本内容与工具调用列表。

    Args:
        msg: OpenAI ``ChatCompletionMessage`` 对象。

    Returns:
        三元组 (message_content, tool_calls, reasoning_content)。
        tool_calls 中每个元素形如 ``{"id": ..., "name": ..., "args": ...}``。
    """
    message_content: str = msg.content or ""
    tool_calls: list[dict[str, Any]] = []
    reasoning_content = _extract_reasoning_content(msg)

    if getattr(msg, "tool_calls", None):
        for tc in msg.tool_calls:
            args = _parse_tool_arguments(getattr(tc.function, "arguments", None))
            tool_calls.append(
                {
                    "id": tc.id,
                    "name": tc.function.name,
                    "args": args,
                }
            )

    # 兼容旧式 function_call（部分提供商）
    fn_call = getattr(msg, "function_call", None)
    fn_name = getattr(fn_call, "name", None) if fn_call is not None else None
    if not tool_calls and isinstance(fn_name, str) and fn_name:
        fn_args_raw = getattr(fn_call, "arguments", None)
        args = _parse_tool_arguments(fn_args_raw)
        tool_calls.append(
            {
                "id": None,
                "name": fn_name,
                "args": args,
            }
        )

    return message_content, tool_calls, reasoning_content


def _extract_reasoning_content(message: Any) -> str | None:
    """从 provider 响应对象中提取 reasoning_content。"""
    for attr_name in ("reasoning_content", "reasoning"):
        if isinstance(message, dict):
            raw_value = message.get(attr_name)
        else:
            raw_value = getattr(message, attr_name, None)
        normalized = _normalize_reasoning_value(raw_value)
        if normalized:
            return normalized
    return None


def _is_thinking_enabled(extra_params: dict[str, Any]) -> bool:
    """判断当前 OpenAI-compatible 请求是否启用了 reasoning/thinking 模式。"""
    enable_thinking = extra_params.get("enable_thinking")
    if enable_thinking is not None:
        return bool(enable_thinking)

    thinking = extra_params.get("thinking")
    if isinstance(thinking, dict):
        thinking_type = thinking.get("type")
        if isinstance(thinking_type, str):
            return thinking_type.lower() not in {"disabled", "off", "none", "false"}
        return bool(thinking)
    return bool(thinking)


def _normalize_reasoning_value(value: Any) -> str | None:
    """将不同 provider 的 reasoning 字段统一归一化为字符串。"""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        chunks: list[str] = []
        for item in value:
            normalized = _normalize_reasoning_value(item)
            if normalized:
                chunks.append(normalized)
        return "".join(chunks) or None

    text = getattr(value, "text", None)
    if isinstance(text, str):
        return text

    content = getattr(value, "content", None)
    if isinstance(content, str):
        return content

    if isinstance(value, dict):
        for key in ("text", "content", "reasoning_content", "reasoning"):
            normalized = _normalize_reasoning_value(value.get(key))
            if normalized:
                return normalized

    return None


def _should_backfill_reasoning_content(messages: list[dict[str, Any]]) -> bool:
    """当上下文中已存在 reasoning_content 时，为缺失的 assistant 历史统一回填。"""
    for message in messages:
        if message.get("role") != "assistant":
            continue
        reasoning_content = message.get("reasoning_content")
        if isinstance(reasoning_content, str) and reasoning_content.strip():
            return True
    return False


def _usage_get_field(container: Any, key: str) -> Any:
    """从 dict / 对象两种形态中读取 usage 字段。"""
    if isinstance(container, dict):
        return container.get(key)
    return getattr(container, key, None)


def _as_int_or_none(value: Any) -> int | None:
    """将 usage 值规范为 int；无法转换时返回 None。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            parsed = int(value.strip())
            return parsed
        except Exception:
            return None
    return None


def _extract_usage_payload(resp: Any) -> dict[str, int] | None:
    """从 provider 响应对象中提取 usage/caching 指标。"""
    usage = getattr(resp, "usage", None)
    if usage is None:
        return None

    prompt_tokens = _as_int_or_none(_usage_get_field(usage, "prompt_tokens"))
    completion_tokens = _as_int_or_none(_usage_get_field(usage, "completion_tokens"))
    total_tokens = _as_int_or_none(_usage_get_field(usage, "total_tokens"))

    prompt_details = _usage_get_field(usage, "prompt_tokens_details")
    cache_read_input_tokens = _as_int_or_none(
        _usage_get_field(usage, "cache_read_input_tokens")
    )
    cache_creation_input_tokens = _as_int_or_none(
        _usage_get_field(usage, "cache_creation_input_tokens")
    )

    # 兼容 OpenAI 以及部分兼容网关的 details 结构。
    if cache_read_input_tokens is None and prompt_details is not None:
        cache_read_input_tokens = _as_int_or_none(
            _usage_get_field(prompt_details, "cache_read_input_tokens")
        )
    if cache_creation_input_tokens is None and prompt_details is not None:
        cache_creation_input_tokens = _as_int_or_none(
            _usage_get_field(prompt_details, "cache_creation_input_tokens")
        )

    # OpenAI 官方字段：cached_tokens（等价于 cache_read_input_tokens）。
    if cache_read_input_tokens is None and prompt_details is not None:
        cache_read_input_tokens = _as_int_or_none(
            _usage_get_field(prompt_details, "cached_tokens")
        )

    data: dict[str, int] = {}
    if prompt_tokens is not None:
        data["prompt_tokens"] = prompt_tokens
    if completion_tokens is not None:
        data["completion_tokens"] = completion_tokens
    if total_tokens is not None:
        data["total_tokens"] = total_tokens
    if cache_read_input_tokens is not None:
        data["cache_read_input_tokens"] = cache_read_input_tokens
    if cache_creation_input_tokens is not None:
        data["cache_creation_input_tokens"] = cache_creation_input_tokens

    return data or None


_USAGE_FIELDS = (
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "prompt_cache_hit_tokens",
    "prompt_cache_miss_tokens",
)
_USAGE_DETAIL_FIELDS = (
    "cached_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "reasoning_tokens",
    "audio_tokens",
    "accepted_prediction_tokens",
    "rejected_prediction_tokens",
)


def _reported_usage_fields(source: Any, fields: tuple[str, ...]) -> dict[str, int]:
    return {
        key: value
        for key in fields
        if type(value := _usage_get_field(source, key)) is int
    }


def _capture_response_metadata(metadata: ProviderResponseMetadata, response: Any) -> None:
    usage = getattr(response, "usage", None)
    if usage is not None:
        reported: dict[str, int | dict[str, int]] = dict(
            _reported_usage_fields(usage, _USAGE_FIELDS)
        )
        for key in ("prompt_tokens_details", "completion_tokens_details"):
            details = _reported_usage_fields(_usage_get_field(usage, key), _USAGE_DETAIL_FIELDS)
            if details:
                reported[key] = details
        normalized = _extract_usage_payload(response)
        if normalized or reported:
            metadata.usage = normalized or {}
            metadata.reported_usage = reported

    if metadata.request_id is None:
        request_id = getattr(response, "_request_id", None)
        if not isinstance(request_id, str):
            transport = getattr(response, "response", response)
            headers = getattr(transport, "headers", None)
            get_header = getattr(headers, "get", None)
            request_id = get_header("x-request-id") if callable(get_header) else None
        if isinstance(request_id, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", request_id):
            metadata.request_id = request_id


_MAX_MALFORMED_COMPLETION_CHARS = 500
_STRUCTURED_CLIENT_ERROR_CODES = frozenset(
    {
        "insufficient_user_quota",
        "capability_not_supported",
        "invalid_request_error",
        "model_not_found",
    }
)


def _truncate_for_error(value: Any, *, limit: int = _MAX_MALFORMED_COMPLETION_CHARS) -> str:
    """把异常正文压成单行，避免把整段网关垃圾写进日志。"""
    text = value if isinstance(value, str) else repr(value)
    text = " ".join(text.split())
    if len(text) > limit:
        return text[:limit] + "…"
    return text


def _llm_api_error_from_provider_payload(
    payload: dict[str, Any], *, model_name: str
) -> LLMAPIError | None:
    """从兼容网关的 error 对象构造 LLMAPIError；没有 error 字段则返回 None。"""
    error = payload.get("error")
    if error is None:
        return None
    if isinstance(error, str):
        return LLMAPIError(
            error,
            status_code=502,
            error_code="malformed_chat_completion",
            model=model_name,
        )
    if isinstance(error, dict):
        message = str(error.get("message") or error)
        code = error.get("code") or error.get("type")
        code_text = str(code).strip().lower() if code else ""
        status_code = 400 if code_text in _STRUCTURED_CLIENT_ERROR_CODES else 502
        return LLMAPIError(
            message,
            status_code=status_code,
            error_code=str(code) if code else "malformed_chat_completion",
            model=model_name,
        )
    return LLMAPIError(
        _truncate_for_error(error),
        status_code=502,
        error_code="malformed_chat_completion",
        model=model_name,
    )


def _malformed_chat_completion_error(resp: Any, *, model_name: str) -> LLMAPIError:
    return LLMAPIError(
        f"模型返回非 ChatCompletion 响应: {_truncate_for_error(resp)}",
        status_code=502,
        error_code="malformed_chat_completion",
        model=model_name,
    )


def _objectify_completion(value: Any) -> Any:
    """把 dict completion 收成可用属性访问的对象。"""
    if isinstance(value, dict):
        return SimpleNamespace(**{key: _objectify_completion(item) for key, item in value.items()})
    if isinstance(value, list):
        return [_objectify_completion(item) for item in value]
    return value


def _iter_sse_json_payloads(text: str) -> list[Any]:
    """从 SSE 或粘连的 ``data:`` 事件中抽出 JSON 对象。"""
    decoder = json.JSONDecoder()
    payloads: list[Any] = []
    idx = 0
    while True:
        pos = text.find("data:", idx)
        if pos < 0:
            break
        cursor = pos + 5
        while cursor < len(text) and text[cursor] in " \t":
            cursor += 1
        if text.startswith("[DONE]", cursor):
            idx = cursor + 6
            continue
        try:
            obj, end = decoder.raw_decode(text, cursor)
        except Exception:
            idx = cursor + 1
            continue
        payloads.append(obj)
        idx = end
    return payloads


def _assemble_chat_completion_from_sse(text: str) -> Any | None:
    """把误当作非流式返回的 SSE chunk 拼回 ChatCompletion 形态。"""
    if "data:" not in text and "chat.completion.chunk" not in text:
        return None

    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_acc: dict[int, dict[str, str | None]] = {}
    finish_reason: str | None = None
    usage: Any = None
    model: Any = None
    completion_id: Any = None
    saw_chunk = False

    for obj in _iter_sse_json_payloads(text):
        if not isinstance(obj, dict):
            continue
        if obj.get("object") == "chat.completion" and "choices" in obj:
            return _objectify_completion(obj)
        if obj.get("object") != "chat.completion.chunk" and "choices" not in obj:
            continue
        saw_chunk = True
        model = obj.get("model") or model
        completion_id = obj.get("id") or completion_id
        if obj.get("usage") is not None:
            usage = obj["usage"]
        for choice in obj.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            if choice.get("finish_reason"):
                finish_reason = str(choice["finish_reason"])
            delta = choice.get("delta") or choice.get("message") or {}
            if not isinstance(delta, dict):
                continue
            content = delta.get("content")
            if isinstance(content, str) and content:
                content_parts.append(content)
            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(reasoning, str) and reasoning:
                reasoning_parts.append(reasoning)
            for tool_call in delta.get("tool_calls") or []:
                if not isinstance(tool_call, dict):
                    continue
                index = tool_call.get("index", 0)
                try:
                    slot_index = int(index)
                except (TypeError, ValueError):
                    slot_index = 0
                slot = tool_acc.setdefault(
                    slot_index, {"id": None, "name": "", "arguments": ""}
                )
                if tool_call.get("id"):
                    slot["id"] = str(tool_call["id"])
                function = tool_call.get("function") or {}
                if isinstance(function, dict):
                    if function.get("name"):
                        slot["name"] = str(function["name"])
                    arguments = function.get("arguments")
                    if isinstance(arguments, str) and arguments:
                        slot["arguments"] = str(slot["arguments"] or "") + arguments

    if not saw_chunk:
        return None

    tool_calls = []
    for slot_index in sorted(tool_acc):
        slot = tool_acc[slot_index]
        name = slot.get("name") or ""
        arguments = slot.get("arguments") or ""
        if not name and not arguments:
            continue
        tool_calls.append(
            SimpleNamespace(
                id=slot.get("id"),
                function=SimpleNamespace(name=name, arguments=arguments),
            )
        )

    message = SimpleNamespace(
        content="".join(content_parts) or None,
        tool_calls=tool_calls or None,
        function_call=None,
        reasoning_content="".join(reasoning_parts) or None,
        role="assistant",
    )
    logger.warning(
        "网关在非流式聊天请求中返回了 SSE chunk，已在本地拼回 ChatCompletion"
    )
    return SimpleNamespace(
        id=completion_id,
        model=model,
        choices=[SimpleNamespace(message=message, finish_reason=finish_reason)],
        usage=usage,
    )


def _require_chat_completion(resp: Any, *, model_name: str) -> Any:
    """确保非流式 chat.completions 返回带 choices 的对象。

    部分兼容网关在额度耗尽、或 thinking+tools 时仍回 HTTP 200，body 却是
    SSE chunk、JSON 字符串或纯错误对象。openai SDK 默认不严格校验时会把
    解析结果原样交给调用方，随后访问 ``resp.choices`` 会变成 AttributeError。
    """
    if (
        resp is not None
        and not isinstance(resp, (str, bytes, bytearray, dict))
        and hasattr(resp, "choices")
    ):
        return resp

    parsed: Any = resp
    if isinstance(resp, (bytes, bytearray)):
        try:
            parsed = resp.decode("utf-8")
        except UnicodeDecodeError:
            raise _malformed_chat_completion_error(resp, model_name=model_name) from None

    if isinstance(parsed, str):
        assembled = _assemble_chat_completion_from_sse(parsed)
        if assembled is not None:
            return assembled
        stripped = parsed.strip()
        loaded: Any = None
        if stripped:
            try:
                loaded = json.loads(stripped)
            except Exception:
                loaded = None
        if isinstance(loaded, str):
            assembled = _assemble_chat_completion_from_sse(loaded)
            if assembled is not None:
                return assembled
            raise _malformed_chat_completion_error(loaded, model_name=model_name)
        if isinstance(loaded, dict):
            parsed = loaded
        else:
            raise _malformed_chat_completion_error(
                stripped or parsed, model_name=model_name
            )

    if isinstance(parsed, dict):
        if "choices" in parsed:
            return _objectify_completion(parsed)
        structured = _llm_api_error_from_provider_payload(
            parsed, model_name=model_name
        )
        if structured is not None:
            raise structured
        raise _malformed_chat_completion_error(parsed, model_name=model_name)

    raise _malformed_chat_completion_error(resp, model_name=model_name)


# _ClientCacheKey: (api_key, base_url, loop_id, timeout, trust_env, force_ipv4)
_ClientCacheKey = tuple[str, str | None, int, float | None, bool, bool]


class OpenAIChatClient:
    """OpenAI 聊天、embedding 与 rerank 客户端。

    依赖 openai>=2.x，纯异步实现。

    配置来源：由上层传入的单个模型配置 dict（见 ``LLMRequest`` 的 model_set 约束）。

    支持的 extra_params 保留键（不传递给 API）：

    - ``trust_env``：是否信任系统代理环境变量，默认 True。
    - ``force_ipv4``：是否强制使用 IPv4 出口，默认 False。
    - ``context_reserve_ratio`` / ``context_reserve_tokens``：由上层策略使用，此处忽略。
    - ``context_compression_trigger_tokens`` / ``context_compression_trigger_ratio``：由上层上下文压缩策略使用，此处忽略。
    - ``force_sync_http``：已废弃，忽略。
    """

    def __init__(self) -> None:
        """初始化客户端，建立内部缓存与锁."""
        self._lock = threading.Lock()
        self._clients: dict[_ClientCacheKey, Any] = {}
        self._platform_info: Any = None

    async def aclose(self) -> None:
        """关闭并清空所有按事件循环缓存的 SDK 客户端。"""
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()

        for client in clients:
            close = getattr(client, "close", None)
            if close is None:
                close = getattr(client, "aclose", None)
            if close is None:
                continue
            result = close()
            if inspect.isawaitable(result):
                await result

    # ------------------------------------------------------------------
    # 内部工具方法
    # ------------------------------------------------------------------

    def _get_loop_key(self) -> int:
        """获取当前事件循环的唯一标识，无循环时返回 0。

        Returns:
            事件循环对象的 id，或 0。
        """
        import asyncio

        try:
            loop = asyncio.get_running_loop()
            return id(loop)
        except RuntimeError:
            return 0

    def _ensure_platform_info(self) -> Any:
        """懒加载并缓存 openai SDK 的平台信息，用于减少重复计算。

        Returns:
            平台信息对象，若获取失败则返回 None。
        """
        with self._lock:
            if self._platform_info is not None:
                return self._platform_info

        try:
            from openai._base_client import get_platform

            platform_info = get_platform()
        except Exception:
            platform_info = None

        with self._lock:
            if self._platform_info is None:
                self._platform_info = platform_info
        return self._platform_info

    def _get_client(
        self,
        *,
        api_key: str,
        base_url: str | None,
        timeout: float | None,
        trust_env: bool,
        force_ipv4: bool,
    ) -> Any:
        """获取或创建异步 AsyncOpenAI 客户端（按循环缓存）。

        Args:
            api_key: OpenAI 兼容 API 密钥。
            base_url: 自定义 base URL，None 表示使用默认。
            timeout: 总超时秒数，None 表示不限。
            trust_env: 是否信任系统代理环境变量。
            force_ipv4: 是否强制使用 IPv4 出口。

        Returns:
            AsyncOpenAI 实例。
        """
        loop_key = self._get_loop_key()
        timeout_key = float(timeout) if isinstance(timeout, (int, float)) else None
        cache_key: _ClientCacheKey = (
            api_key, base_url, loop_key, timeout_key, trust_env, force_ipv4
        )

        with self._lock:
            cached = self._clients.get(cache_key)
            if cached is not None:
                return cached

        from openai import AsyncOpenAI
        import httpx

        limits = httpx.Limits(
            max_connections=100,
            max_keepalive_connections=5,
            keepalive_expiry=10.0,
        )
        timeout_config = _build_httpx_timeout(timeout)
        base_transport = (
            httpx.AsyncHTTPTransport(local_address="0.0.0.0")
            if force_ipv4
            else httpx.AsyncHTTPTransport()
        )
        http_client_kwargs: dict[str, Any] = {
            "transport": base_transport,
            "trust_env": trust_env,
            "limits": limits,
        }
        if timeout_config is not None:
            http_client_kwargs["timeout"] = timeout_config

        http_client = httpx.AsyncClient(**http_client_kwargs)

        kwargs: dict[str, Any] = {"api_key": api_key, "http_client": http_client}
        if base_url:
            kwargs["base_url"] = base_url
        if isinstance(timeout, (int, float)):
            kwargs["timeout"] = float(timeout)
        # 重要：重试策略完全由 policy 控制，provider 侧必须禁用自动重试。
        kwargs["max_retries"] = 0

        client = AsyncOpenAI(**kwargs)
        try:
            platform_info = self._ensure_platform_info()
            if platform_info is not None:
                client._platform = platform_info
        except Exception:
            pass

        with self._lock:
            self._clients[cache_key] = client
        return client

    def _evict_client(
        self,
        *,
        api_key: str,
        base_url: str | None,
        timeout: float | None,
        trust_env: bool,
        force_ipv4: bool,
    ) -> Any | None:
        """从缓存中移除并返回对应的异步客户端（用于连接错误后强制重建）。

        Args:
            api_key: API 密钥。
            base_url: 自定义 base URL。
            timeout: 超时秒数。
            trust_env: 是否信任代理环境变量。
            force_ipv4: 是否强制 IPv4。

        Returns:
            被移除的客户端实例，若不存在则为 None。
        """
        loop_key = self._get_loop_key()
        timeout_key = float(timeout) if isinstance(timeout, (int, float)) else None
        cache_key: _ClientCacheKey = (
            api_key, base_url, loop_key, timeout_key, trust_env, force_ipv4
        )
        with self._lock:
            return self._clients.pop(cache_key, None)

    def _extract_model_params(
        self, model_set: dict[str, Any]
    ) -> tuple[str, str | None, float | None, bool, bool, dict[str, Any]]:
        """从 model_set dict 中解析并校验公共连接参数。

        Args:
            model_set: 单个模型配置字典。

        Returns:
            六元组 ``(api_key, base_url, timeout, trust_env, force_ipv4, extra_params)``。

        Raises:
            ValueError: api_key 为空或 extra_params 非 dict 时抛出。
        """
        api_key = str(model_set.get("api_key") or "")
        if not api_key:
            raise ValueError("model.api_key 不能为空")

        base_url = model_set.get("base_url")
        base_url = str(base_url) if base_url else None
        timeout = model_set.get("timeout")

        extra_params = model_set.get("extra_params")
        if extra_params is None:
            extra_params = {}
        if not isinstance(extra_params, dict):
            raise ValueError("model.extra_params 必须是 dict")

        extra_params = dict(extra_params)
        trust_env_raw = extra_params.pop("trust_env", None)
        trust_env = bool(trust_env_raw) if trust_env_raw is not None else True
        force_ipv4 = bool(extra_params.pop("force_ipv4", False))
        # 以下键由上层策略消费，client 侧不传给 API
        extra_params.pop("context_reserve_ratio", None)
        extra_params.pop("context_reserve_tokens", None)
        extra_params.pop("context_compression_trigger_tokens", None)
        extra_params.pop("context_compression_trigger_ratio", None)
        extra_params.pop("force_sync_http", None)

        timeout_float = float(timeout) if isinstance(timeout, (int, float)) else None
        return api_key, base_url, timeout_float, trust_env, force_ipv4, extra_params

    # ------------------------------------------------------------------
    # 公开接口
    # ------------------------------------------------------------------

    async def create(
        self,
        *,
        model_name: str,
        payloads: list[LLMPayload],
        tools: list[LLMUsable],
        request_name: str,
        model_set: Any,
        stream: bool,
    ) -> ChatCreateResult:
        """Return the five-element chat tuple and its provider metadata.

        For a streamed result, usage is available after the caller drains
        that result's iterator.
        """
        del tools  # 通过 payloads 中 ROLE.TOOL 传入，此参数保持协议兼容

        if not isinstance(model_set, dict):
            raise TypeError("OpenAIChatClient 期望 model_set 为单个模型配置 dict")

        api_key, base_url, timeout, trust_env, force_ipv4, extra_params = (
            self._extract_model_params(model_set)
        )
        # force_sync_http 已废弃，移除后不传给 API
        extra_params.pop("force_sync_http", None)

        client = self._get_client(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
            trust_env=trust_env,
            force_ipv4=force_ipv4,
        )
        messages, openai_tools = _payloads_to_openai_messages(
            payloads,
            include_tool_result_name=_should_include_tool_result_name(model_name, model_set),
        )
        tool_call_compat = bool(model_set.get("tool_call_compat", False))

        if tool_call_compat and openai_tools:
            compat_prompt = build_tool_call_compat_prompt(openai_tools)
            messages = [*messages, {"role": "user", "content": compat_prompt}]

        max_tokens = model_set.get("max_tokens")
        temperature = model_set.get("temperature")

        params: dict[str, Any] = {
            "model": model_name,
            "messages": messages,
        }
        if isinstance(max_tokens, int):
            params["max_tokens"] = max_tokens
        if isinstance(temperature, (int, float)):
            params["temperature"] = float(temperature)

        # 允许每模型注入额外参数（如 top_p/response_format/tool_choice 等）
        params.update(extra_params)

        # 判定是否开启了思考模式（兼容：SiliconFlow/DashScope/Anthropic 风格参数名）
        # 思考模式通常与 tool_choice="required" 冲突。
        thinking_enabled = _is_thinking_enabled(extra_params)

        if openai_tools and not tool_call_compat:
            params["tools"] = openai_tools
            if "tool_choice" not in params:
                # 默认使用 auto，避免强制 tool 调用带来的兼容性问题。
                # 如需强制调用，请在 model_set.extra_params 显式传入 tool_choice="required"。
                params["tool_choice"] = "auto"
        else:
            params.pop("tool_choice", None)

        # 新增：区分标准参数与非标准参数（统一走 extra_body，避免 openai SDK 因未知参数报错）
        standard_params = {
            "model", "messages", "max_tokens", "temperature", "top_p", "n", "stream",
            "stop", "presence_penalty", "frequency_penalty", "logit_bias", "user",
            "tools", "tool_choice", "response_format", "seed", "parallel_tool_calls",
            "functions", "function_call", "extra_body"
        }
        extra_body: dict[str, Any] = {}
        for key in list(params.keys()):
            if key not in standard_params:
                extra_body[key] = params.pop(key)
        if extra_body:
            existing = params.get("extra_body")
            if isinstance(existing, dict):
                merged = {**existing, **extra_body}
                params["extra_body"] = merged
            else:
                params["extra_body"] = extra_body

        # 若上下文中已存在带 reasoning_content 的 assistant 响应，
        # 或者启用了 thinking 模式（API 要求所有 assistant 消息必须包含 reasoning_content），
        # 则为其余缺失字段的 assistant 历史统一回填，避免 follow-up 400。
        if thinking_enabled or _should_backfill_reasoning_content(messages):
            for msg in messages:
                if (
                    msg.get("role") == "assistant"
                    and "reasoning_content" not in msg
                ):
                    content = msg.get("content")
                    msg["reasoning_content"] = content if isinstance(content, str) else ""

        request_record_id = _log_openai_request_body(
            "chat.completions.create",
            params,
            model_set=model_set,
            payloads=payloads,
            request_name=request_name,
        )

        metadata = ProviderResponseMetadata()
        if not stream:
            message_content, tool_calls, stream_iter, reasoning_content = await self._create_non_stream(
                client=client,
                params=params,
                tool_call_compat=tool_call_compat,
                openai_tools=openai_tools,
                api_key=api_key,
                base_url=base_url,
                timeout=timeout,
                trust_env=trust_env,
                force_ipv4=force_ipv4,
                model_name=model_name,
                metadata=metadata,
            )
        else:
            message_content, tool_calls, stream_iter, reasoning_content = await self._create_stream(
                client=client,
                params=params,
                metadata=metadata,
            )
        return ChatCreateResult(
            (message_content, tool_calls, stream_iter, reasoning_content, request_record_id),
            metadata,
        )

    async def _create_non_stream(
        self,
        *,
        client: Any,
        params: dict[str, Any],
        tool_call_compat: bool,
        openai_tools: list[dict[str, Any]],
        api_key: str,
        base_url: str | None,
        timeout: float | None,
        trust_env: bool,
        force_ipv4: bool,
        model_name: str,
        metadata: ProviderResponseMetadata,
    ) -> tuple[str | None, list[dict[str, Any]] | None, None, str | None]:
        """执行非流式聊天请求并返回解析结果。"""
        params = dict(params)
        params["stream"] = False
        try:
            resp = await client.chat.completions.create(**params)
        except Exception as e:
            err_name = type(e).__name__.lower()
            err_text = str(e).lower()
            if any(
                kw in err_name or kw in err_text
                for kw in ("timeout", "connect", "network", "transport")
            ):
                stale = self._evict_client(
                    api_key=api_key,
                    base_url=base_url,
                    timeout=timeout,
                    trust_env=trust_env,
                    force_ipv4=force_ipv4,
                )
                if stale is not None:
                    try:
                        await stale.close()
                    except Exception:
                        pass
            raise

        resp = _require_chat_completion(resp, model_name=model_name)
        _capture_response_metadata(metadata, resp)
        if not resp.choices:
            raise LLMContentFilterError(
                f"模型返回空响应（可能触发了安全过滤器）。Response: {resp}",
                filter_type="empty_choices",
                model=model_name,
            )

        msg = resp.choices[0].message
        message_content, tool_calls, reasoning_content = _parse_completion_message(msg)

        if tool_call_compat and openai_tools and not tool_calls:
            parsed_message, parsed_calls = parse_tool_call_compat_response(
                message_content
            )
            return parsed_message, parsed_calls, None, reasoning_content

        return message_content, tool_calls, None, reasoning_content

    async def _create_stream(
        self,
        *,
        client: Any,
        params: dict[str, Any],
        metadata: ProviderResponseMetadata,
    ) -> tuple[None, None, AsyncIterator[StreamEvent], None]:
        """执行流式聊天请求并返回事件迭代器。"""
        stream_resp = await client.chat.completions.create(**params, stream=True)
        if isinstance(stream_resp, (str, bytes, bytearray, dict)) or not hasattr(
            stream_resp, "__aiter__"
        ):
            raise _malformed_chat_completion_error(
                stream_resp, model_name=str(params.get("model") or "")
            )
        _capture_response_metadata(metadata, stream_resp)

        async def iter_events() -> AsyncIterator[StreamEvent]:
            """逐块迭代流式响应，产出 StreamEvent。

            OpenAI 标准流格式：首包携带 tool_call id，后续增量包 id 为 None，
            通过 index 归属。使用 ``index_to_id`` 维护映射关系。
            """
            index_to_id: dict[int, str] = {}

            try:
                async for chunk in stream_resp:
                    _capture_response_metadata(metadata, chunk)
                    if not hasattr(chunk, "choices") or not chunk.choices:
                        continue
                    choice = chunk.choices[0]
                    delta = choice.delta

                    content = getattr(delta, "content", None)
                    if content:
                        yield StreamEvent(text_delta=content)

                    reasoning_content = _extract_reasoning_content(delta)
                    if reasoning_content:
                        yield StreamEvent(reasoning_delta=reasoning_content)

                    tool_calls_delta = getattr(delta, "tool_calls", None)
                    if tool_calls_delta:
                        for tc in tool_calls_delta:
                            fn = getattr(tc, "function", None)
                            tc_id: str | None = getattr(tc, "id", None)
                            tc_index: int | None = getattr(tc, "index", None)

                            if tc_id and tc_index is not None:
                                index_to_id[tc_index] = tc_id

                            effective_id = tc_id or (
                                index_to_id.get(tc_index)
                                if tc_index is not None
                                else None
                            )

                            yield StreamEvent(
                                tool_call_id=effective_id,
                                tool_name=getattr(fn, "name", None) if fn else None,
                                tool_args_delta=(
                                    getattr(fn, "arguments", None) if fn else None
                                ),
                            )

                    function_call_delta = getattr(delta, "function_call", None)
                    if function_call_delta and not tool_calls_delta:
                        yield StreamEvent(
                            tool_call_id="function_call",
                            tool_name=getattr(function_call_delta, "name", None),
                            tool_args_delta=getattr(
                                function_call_delta, "arguments", None
                            ),
                        )
            finally:
                close = getattr(stream_resp, "aclose", None)
                if not callable(close):
                    close = getattr(stream_resp, "close", None)
                if callable(close):
                    maybe_awaitable = close()
                    if inspect.isawaitable(maybe_awaitable):
                        await maybe_awaitable

        return None, None, iter_events(), None

    async def create_embedding(
        self,
        *,
        model_name: str,
        inputs: list[str],
        request_name: str,
        model_set: Any,
    ) -> list[list[float]]:
        """发起 embedding 请求，返回向量列表。

        Args:
            model_name: embedding 模型名称。
            inputs: 待向量化的文本列表，不能为空。
            request_name: 请求名称，用于追踪，此处不使用。
            model_set: 单个模型配置 dict。

        Returns:
            与 ``inputs`` 等长的向量列表，每个向量为 float 列表。

        Raises:
            TypeError: model_set 不是 dict 时抛出。
            ValueError: api_key 为空、inputs 为空或 extra_params 非 dict 时抛出。
        """
        del request_name

        if not isinstance(model_set, dict):
            raise TypeError("OpenAIChatClient 期望 model_set 为单个模型配置 dict")
        if not inputs:
            raise ValueError("inputs 不能为空")

        api_key, base_url, timeout, trust_env, force_ipv4, extra_params = (
            self._extract_model_params(model_set)
        )
        client = self._get_client(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
            trust_env=trust_env,
            force_ipv4=force_ipv4,
        )

        params: dict[str, Any] = {
            "model": model_name,
            "input": inputs,
        }
        # 过滤掉 embedding API 不支持的参数
        embedding_safe_params = {
            k: v for k, v in extra_params.items()
            if k not in ("enable_thinking", "thinking", "reasoning_effort")
        }
        params.update(embedding_safe_params)

        _log_openai_request_body("embeddings.create", params)
        resp = await client.embeddings.create(**params)
        data = getattr(resp, "data", None)
        if not data:
            return []

        out: list[list[float]] = []
        for item in data:
            vec = getattr(item, "embedding", None)
            if isinstance(vec, list):
                out.append([float(v) for v in vec])
        return out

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
        """发起 rerank 请求，返回按相关性降序排列的结果。

        仅支持提供商 SDK 原生 ``rerank`` 接口。
        若 SDK 不存在该接口，抛出 ``LLMConfigurationError`` 交由上级处理。

        Args:
            model_name: rerank 模型名称。
            query: 查询文本，不能为空。
            documents: 待排序的文档列表（str 或 dict），不能为空。
            top_n: 返回结果数量上限，None 表示全部返回。
            request_name: 请求名称，用于追踪，此处不使用。
            model_set: 单个模型配置 dict。

        Returns:
            每个元素为 ``{"index": int, "score": float, "document": Any}``，
            按 score 降序排列。

        Raises:
            TypeError: model_set 不是 dict 时抛出。
            ValueError: query/documents 为空或 extra_params 非 dict 时抛出。
            LLMConfigurationError: 当前 SDK 不支持原生 rerank 接口时抛出。
        """
        del request_name

        if not isinstance(model_set, dict):
            raise TypeError("OpenAIChatClient 期望 model_set 为单个模型配置 dict")
        if not query:
            raise ValueError("query 不能为空")
        if not documents:
            raise ValueError("documents 不能为空")

        api_key, base_url, timeout, trust_env, force_ipv4, extra_params = (
            self._extract_model_params(model_set)
        )
        client = self._get_client(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
            trust_env=trust_env,
            force_ipv4=force_ipv4,
        )

        # 尝试调用 SDK 原生 rerank 接口
        rerank_api = getattr(client, "rerank", None)
        rerank_create = (
            getattr(rerank_api, "create", None) if rerank_api is not None else None
        )
        if callable(rerank_create):
            params: dict[str, Any] = {
                "model": model_name,
                "query": query,
                "documents": documents,
            }
            if isinstance(top_n, int) and top_n > 0:
                params["top_n"] = top_n

            _log_openai_request_body("rerank.create", params)
            maybe_resp = rerank_create(**params)
            if inspect.isawaitable(maybe_resp):
                resp = await maybe_resp
            else:
                resp = maybe_resp

            data = (
                getattr(resp, "results", None)
                or getattr(resp, "data", None)
                or []
            )
            out: list[dict[str, Any]] = []
            for rec in data:
                idx = getattr(rec, "index", None)
                score = getattr(rec, "relevance_score", None)
                if score is None:
                    score = getattr(rec, "score", None)
                index = int(idx) if isinstance(idx, int) else 0
                out.append(
                    {
                        "index": index,
                        "score": float(score) if isinstance(score, (int, float)) else 0.0,
                        "document": documents[index] if 0 <= index < len(documents) else None,
                    }
                )
            return out

        raise LLMConfigurationError(
            f"当前 SDK 客户端不支持原生 rerank 接口，模型：{model_name}"
        )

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
        """按 MiMo TTS Chat Completions 协议生成语音。"""
        del request_name
        if not isinstance(model_set, dict):
            raise TypeError("OpenAIChatClient 期望 model_set 为单个模型配置 dict")
        normalized_text = str(text or "").strip()
        if not normalized_text:
            raise ValueError("TTS 文本不能为空")
        if output_format not in {"wav", "mp3"}:
            raise ValueError("TTS 输出格式只支持 wav/mp3")

        api_key, base_url, timeout, trust_env, force_ipv4, extra_params = (
            self._extract_model_params(model_set)
        )
        extra_params.pop("tts_wire_profile", None)
        client = self._get_client(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
            trust_env=trust_env,
            force_ipv4=force_ipv4,
        )
        messages: list[dict[str, str]] = []
        normalized_instructions = str(instructions or "").strip()
        if normalized_instructions:
            messages.append({"role": "user", "content": normalized_instructions})
        messages.append({"role": "assistant", "content": normalized_text})
        response = await client.chat.completions.create(
            model=model_name,
            messages=messages,
            extra_body={
                "audio": {"format": output_format, "voice": voice},
                **extra_params,
            },
        )
        choices = getattr(response, "choices", None) or []
        if not choices:
            raise LLMContentFilterError("MiMo TTS 返回空 choices")
        message = getattr(choices[0], "message", None)
        audio = getattr(message, "audio", None)
        data = getattr(audio, "data", None)
        if not isinstance(data, str) or not data.strip():
            raise LLMConfigurationError("MiMo TTS 响应缺少 message.audio.data")
        import base64

        return base64.b64decode(data)

    async def create_transcription(
        self,
        *,
        model_name: str,
        audio_bytes: bytes,
        request_name: str,
        model_set: Any,
        mime_type: str = "audio/wav",
    ) -> str:
        """发起语音转文字请求。

        默认使用 OpenAI ``audio/transcriptions``；当模型配置
        ``extra_params.asr_wire_profile = \"mimo_chat_completions\"`` 时，
        按 MiMo-V2.5-ASR 官方协议改走 Chat Completions ``input_audio``。

        Args:
            model_name: ASR 模型名称。
            audio_bytes: WAV 格式的音频字节数据。
            request_name: 请求名称，用于追踪，此处不使用。
            model_set: 单个模型配置 dict。

        Returns:
            识别出的文字内容。

        Raises:
            TypeError: model_set 不是 dict 时抛出。
            ValueError: api_key 为空或 extra_params 非 dict 时抛出。
        """
        import io

        del request_name

        if not isinstance(model_set, dict):
            raise TypeError("OpenAIChatClient 期望 model_set 为单个模型配置 dict")

        api_key, base_url, timeout, trust_env, force_ipv4, extra_params = (
            self._extract_model_params(model_set)
        )
        client = self._get_client(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
            trust_env=trust_env,
            force_ipv4=force_ipv4,
        )

        wire_profile = str(extra_params.pop("asr_wire_profile", "") or "").strip()
        language = str(extra_params.pop("asr_language", "auto") or "auto").strip()
        if wire_profile == "mimo_chat_completions":
            import base64

            if mime_type not in {"audio/wav", "audio/mpeg", "audio/mp3"}:
                raise UnsupportedModalityError(
                    f"MiMo-V2.5-ASR 只支持 WAV/MP3，收到: {mime_type!r}"
                )
            encoded = base64.b64encode(audio_bytes).decode("ascii")
            data_url = f"data:{mime_type};base64,{encoded}"
            response = await client.chat.completions.create(
                model=model_name,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "input_audio",
                                "input_audio": {"data": data_url},
                            }
                        ],
                    }
                ],
                extra_body={
                    "asr_options": {"language": language},
                    **extra_params,
                },
            )
            choices = getattr(response, "choices", None) or []
            if not choices:
                raise LLMContentFilterError("MiMo ASR 返回空 choices")
            message = getattr(choices[0], "message", None)
            text = getattr(message, "content", None)
            return text if isinstance(text, str) else str(text or "")

        suffix = ".mp3" if mime_type in {"audio/mpeg", "audio/mp3"} else ".wav"
        resp = await client.audio.transcriptions.create(
            model=model_name,
            file=(f"audio{suffix}", io.BytesIO(audio_bytes), mime_type),
            **extra_params,
        )
        text = getattr(resp, "text", None)
        return text if isinstance(text, str) else str(resp)
