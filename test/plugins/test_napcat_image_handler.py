from __future__ import annotations

import base64
from io import BytesIO
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

from plugins.napcat_adapter.events.message import MessageEventHandler
from src.core.transport.message_receive.converter import MessageConverter


_IMAGE_HANDLER_PATH = "plugins.napcat_adapter.events.message.download_image_base64"
_IMAGE_URL = "https://example.test/image.gif"


def _image_segment(sub_type: object) -> dict:
    return {
        "type": "image",
        "data": {
            "sub_type": sub_type,
            "url": _IMAGE_URL,
        },
    }


@pytest.mark.parametrize(
    ("sub_type", "expected_type"),
    [
        (0, "image"),
        (4, "emoji"),  # KSMART
        (9, "emoji"),  # NapCat-compatible extension value
        (1, "emoji"),
        (7, "emoji"),
        (None, "emoji"),  # marketFace/旧版 image 段可能省略 sub_type
    ],
)
async def test_image_subtypes_are_converted_to_base64_segments(
    sub_type: object,
    expected_type: str,
) -> None:
    handler = MessageEventHandler(client=None, get_config=lambda: None)  # type: ignore[arg-type]
    get_image_base64 = AsyncMock(return_value="encoded-image")

    with patch(_IMAGE_HANDLER_PATH, get_image_base64):
        result = await handler._handle_image(_image_segment(sub_type))

    assert result == {"type": expected_type, "data": "encoded-image"}
    get_image_base64.assert_awaited_once_with(_IMAGE_URL)
    assert result["data"] != _IMAGE_URL


@pytest.mark.parametrize("sub_type", [99, "not-a-subtype", True])
async def test_invalid_image_subtypes_use_placeholder_without_download(sub_type: object) -> None:
    handler = MessageEventHandler(client=None, get_config=lambda: None)  # type: ignore[arg-type]
    get_image_base64 = AsyncMock()

    with patch(_IMAGE_HANDLER_PATH, get_image_base64):
        result = await handler._handle_image(_image_segment(sub_type))

    assert result == {"type": "text", "data": "[无法解析的图片]"}
    get_image_base64.assert_not_awaited()


async def test_image_download_failure_retains_a_placeholder() -> None:
    handler = MessageEventHandler(client=None, get_config=lambda: None)  # type: ignore[arg-type]
    get_image_base64 = AsyncMock(side_effect=RuntimeError("download failed"))

    with patch(_IMAGE_HANDLER_PATH, get_image_base64):
        result = await handler._handle_image(_image_segment(4))

    assert result == {"type": "text", "data": "[图片下载失败]"}
    get_image_base64.assert_awaited_once_with(_IMAGE_URL)


async def test_image_download_timeout_returns_placeholder() -> None:
    handler = MessageEventHandler(client=None, get_config=lambda: None)  # type: ignore[arg-type]
    get_image_base64 = AsyncMock(side_effect=TimeoutError)

    with patch(_IMAGE_HANDLER_PATH, get_image_base64):
        result = await handler._handle_image(_image_segment(9))

    assert result == {"type": "text", "data": "[图片处理超时]"}
    get_image_base64.assert_awaited_once_with(_IMAGE_URL)


@pytest.mark.parametrize("available", [True, False])
async def test_direct_message_preserves_text_and_photo_in_one_envelope(available: bool) -> None:
    handler = MessageEventHandler(client=None, get_config=lambda: None)  # type: ignore[arg-type]
    download = AsyncMock(return_value="encoded-image")
    if not available:
        download.side_effect = RuntimeError("download failed")
    message = {
        "message_type": "private",
        "message_id": "42",
        "sender": {"user_id": "1"},
        "self_id": "2",
        "message": [
            {"type": "text", "data": {"text": "before"}},
            _image_segment(0),
            {"type": "text", "data": {"text": "after"}},
        ],
    }

    with patch(_IMAGE_HANDLER_PATH, download):
        envelope = await handler.handle(message)

    image = {"type": "image", "data": "encoded-image"} if available else {
        "type": "text", "data": "[图片下载失败]",
    }
    assert envelope["message_info"]["message_id"] == "42"
    assert envelope["message_segment"] == [
        {"type": "text", "data": "before"},
        image,
        {"type": "text", "data": "after"},
    ]


async def test_forward_keeps_every_text_and_image_segment_in_child_message() -> None:
    class Client:
        call = AsyncMock(return_value={"data": {"messages": [{
            "sender": {"nickname": "sender"},
            "message": [
                {"type": "text", "data": {"text": "before"}},
                _image_segment(0),
                {"type": "text", "data": {"text": "after"}},
            ],
        }]}})

    handler = MessageEventHandler(client=Client(), get_config=lambda: None)  # type: ignore[arg-type]
    download = AsyncMock(return_value="encoded-image")
    message = {
        "message_type": "private",
        "message_id": "42",
        "sender": {"user_id": "1"},
        "self_id": "2",
        "message": [{"type": "forward", "data": {"id": "forward-1"}}],
    }

    with patch(_IMAGE_HANDLER_PATH, download):
        envelope = await handler.handle(message)

    assert envelope["message_segment"]["data"] == [
        {"type": "text", "data": "这是一条转发消息：\n"},
        {"type": "text", "data": "【sender】:"},
        {"type": "text", "data": "before"},
        {"type": "image", "data": "encoded-image"},
        {"type": "text", "data": "after"},
        {"type": "text", "data": "\n"},
    ]
    download.assert_awaited_once_with(_IMAGE_URL)


async def test_forward_download_budget_keeps_earlier_images_and_following_text() -> None:
    handler = MessageEventHandler(client=None, get_config=lambda: None)  # type: ignore[arg-type]
    forward = handler._parse_forward_messages([{
        "sender": {"nickname": "QQ"},
        "message": [*(_image_segment(0) for _ in range(5)),
                    {"type": "text", "data": {"text": "caption"}}],
    }], 0)
    assert forward
    download = AsyncMock(return_value="encoded-image")

    with patch(_IMAGE_HANDLER_PATH, download):
        await handler._resolve_forward_images(forward)

    assert forward == [
        {"type": "text", "data": "【QQ】:"},
        *({"type": "image", "data": "encoded-image"} for _ in range(4)),
        {"type": "text", "data": "[图片超出读取数量]"},
        {"type": "text", "data": "caption"},
        {"type": "text", "data": "\n"},
    ]
    assert download.await_count == 4


async def test_nested_qq_forward_preserves_deep_text_and_images_through_message_converter() -> None:
    child = {
        "sender": {"nickname": "innermost"},
        "message": [
            {"type": "text", "data": {"text": "deep before"}},
            _image_segment(0),
            {"type": "text", "data": {"text": "deep after"}},
        ],
    }
    for index in range(3):
        child = {
            "sender": {"nickname": f"outer-{index}"},
            "message": [{"type": "forward", "data": {"content": [child]}}],
        }

    class Client:
        call = AsyncMock(return_value={"data": {"messages": [child]}})

    handler = MessageEventHandler(client=Client(), get_config=lambda: None)  # type: ignore[arg-type]
    with BytesIO() as buffer:
        Image.new("RGB", (5, 5)).save(buffer, format="PNG")
        image = base64.b64encode(buffer.getvalue()).decode("ascii")
    message = {
        "message_type": "private",
        "message_id": "43",
        "sender": {"user_id": "1"},
        "self_id": "2",
        "message": [{"type": "forward", "data": {"id": "forward-2"}}],
    }

    with patch(_IMAGE_HANDLER_PATH, AsyncMock(return_value=image)):
        envelope = await handler.handle(message)

    converted = await MessageConverter().envelope_to_message(envelope)
    text = converted.processed_plain_text
    assert "innermost" in text
    assert "deep before" in text
    assert "deep after" in text
    assert len(converted.attachments) == 1
