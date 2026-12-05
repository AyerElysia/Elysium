from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from plugins.kook_adapter import events
from plugins.kook_adapter.client import KookAPIClient
from plugins.kook_adapter.events import KookEventHandler, rest_direct_message_to_person_event
from src.core.media_planner import DEFAULT_MAX_ITEM_BYTES


class _FileClient:
    def __init__(self, body: bytes) -> None:
        self.body = body
        self.urls: list[str] = []

    async def download_media_bytes(self, url: str) -> bytes:
        self.urls.append(url)
        return self.body


@pytest.mark.asyncio
async def test_kook_file_materializes_content_addressed_reference(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    body = "KOOK 收到的附件".encode()
    client = _FileClient(body)
    handler = KookEventHandler(lambda: None, "bot", client)  # type: ignore[arg-type]
    monkeypatch.chdir(tmp_path)

    segments = await handler._build_file_segments(
        "https://example.invalid/resource",
        {"attachments": {"name": "进度.txt", "size": len(body)}},
    )

    assert client.urls == ["https://example.invalid/resource"]
    assert len(segments) == 1
    assert segments[0]["type"] == "file"
    data = segments[0]["data"]
    assert data["materialized"] is True
    assert data["name"] == "进度.txt"
    assert data["sha256"] == hashlib.sha256(body).hexdigest()
    assert "url" not in data
    assert Path(data["path"]).read_bytes() == body


@pytest.mark.asyncio
async def test_kook_file_failure_preserves_only_content_free_metadata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class _FailingClient:
        async def download_media_bytes(self, url: str) -> bytes:
            raise TimeoutError("secret resource body")

    handler = KookEventHandler(lambda: None, "bot", _FailingClient())  # type: ignore[arg-type]
    monkeypatch.chdir(tmp_path)

    segments = await handler._build_file_segments(
        "https://example.invalid/secret-token",
        {"attachments": {"name": "notes.zip", "size": 42}},
    )

    assert segments == [
        {
            "type": "file",
            "data": {
                "name": "notes.zip",
                "size": 42,
                "materialized": False,
            },
        }
    ]


@pytest.mark.parametrize("via_rest", [True, False])
async def test_kook_card_preserves_text_and_images_in_display_order(via_rest: bool) -> None:
    image_url = "https://img.kookapp.cn/assets/first.png"
    later_url = "https://img.kaiheila.cn/assets/later.png"

    class CardMediaClient:
        calls: list[tuple[str, int]]

        def __init__(self) -> None:
            self.calls = []

        async def download_card_image(self, url: str, *, max_bytes: int) -> bytes:
            self.calls.append((url, max_bytes))
            return b"first" if url == image_url else b"later"

    content = json.dumps([{"type": "card", "modules": [
        {"type": "header", "text": {"type": "plain-text", "content": "title"}},
        {"type": "section", "mode": "left", "text": {"type": "kmarkdown", "content": "caption"},
         "accessory": {"type": "image", "src": image_url}},
        {"type": "image-group", "elements": [{"type": "image", "src": later_url}]},
        {"type": "context", "elements": [{"type": "plain-text", "content": "after"}]},
    ]}])
    row = {"id": "message-1", "type": 10, "author_id": "user", "content": content}
    if via_rest:
        event = rest_direct_message_to_person_event(row, target_id="user")
    else:
        event = {**row, "channel_type": "GROUP", "target_id": "channel", "msg_id": row["id"]}
    client = CardMediaClient()
    handler = KookEventHandler(lambda: None, "bot", client)  # type: ignore[arg-type]

    envelope = await handler.handle_event(event)

    assert envelope is not None
    assert envelope["message_info"]["message_id"] == "message-1"
    assert envelope["message_segment"] == [
        {"type": "text", "data": "title"},
        {"type": "image", "data": "Zmlyc3Q="},
        {"type": "text", "data": "caption"},
        {"type": "image", "data": "bGF0ZXI="},
        {"type": "text", "data": "after"},
    ]
    assert client.calls == [(image_url, DEFAULT_MAX_ITEM_BYTES), (later_url, DEFAULT_MAX_ITEM_BYTES)]


async def test_kook_card_missing_images_leave_caption_and_can_use_platform_fallback() -> None:
    disallowed_url = "https://untrusted.example/image.png"
    fallback_url = "https://img.kookapp.cn/assets/fallback.png"
    broken_url = "https://img.kaiheila.cn/assets/broken.png"

    class CardMediaClient:
        calls: list[str]

        def __init__(self) -> None:
            self.calls = []

        async def download_card_image(self, url: str, *, max_bytes: int) -> bytes:
            assert max_bytes == DEFAULT_MAX_ITEM_BYTES
            self.calls.append(url)
            if url == broken_url:
                raise TimeoutError("download failed")
            return b"fallback"

    content = json.dumps([{"type": "card", "modules": [
        {"type": "context", "elements": [
            {"type": "plain-text", "content": "before"},
            {"type": "image", "src": disallowed_url, "fallbackUrl": fallback_url},
            {"type": "image", "src": broken_url},
            {"type": "plain-text", "content": "after"},
        ]},
    ]}])
    client = CardMediaClient()
    handler = KookEventHandler(lambda: None, "bot", client)  # type: ignore[arg-type]

    assert await handler._build_segments(10, content, {}) == [
        {"type": "text", "data": "before"},
        {"type": "image", "data": "ZmFsbGJhY2s="},
        {"type": "text", "data": "[卡片图片不可用]\nafter"},
    ]
    assert client.calls == [fallback_url, broken_url]


async def test_kook_card_timeout_and_excess_images_leave_the_original_caption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(events, "_CARD_IMAGE_DEADLINE_SECONDS", 0.05)
    monkeypatch.setattr(events, "_CARD_MAX_IMAGES", 2)
    origin = "https://img.kookapp.cn/assets"
    stuck = f"{origin}/slow.png"
    quick = f"{origin}/quick.png"
    excess = f"{origin}/excess.png"

    class CardMediaClient:
        calls: list[str]

        def __init__(self) -> None:
            self.calls = []

        async def download_card_image(self, url: str, *, max_bytes: int) -> bytes:
            self.calls.append(url)
            if url == stuck:
                await asyncio.Event().wait()
            return b"quick"

    content = json.dumps({"type": "card", "modules": [
        {"type": "container", "elements": [
            {"type": "image", "src": stuck},
            {"type": "image", "src": quick},
            {"type": "image", "src": excess},
        ]},
        {"type": "section", "text": "caption"},
    ]})
    client = CardMediaClient()
    handler = KookEventHandler(lambda: None, "bot", client)  # type: ignore[arg-type]

    assert await handler._build_segments(10, content, {}) == [
        {"type": "text", "data": "[卡片图片不可用]"},
        {"type": "image", "data": "cXVpY2s="},
        {"type": "text", "data": "[卡片图片超出读取数量]\ncaption"},
    ]
    assert client.calls == [stuck, quick]


async def test_kook_card_image_download_stream_is_bounded_and_does_not_follow_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    downloaded_paths: list[str] = []

    def request_handler(request: httpx.Request) -> httpx.Response:
        downloaded_paths.append(request.url.path)
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"location": "https://example.invalid/other"})
        return httpx.Response(200, content=b"too-large")

    async_client = httpx.AsyncClient

    def client_with_mock_transport(**kwargs: object) -> httpx.AsyncClient:
        return async_client(transport=httpx.MockTransport(request_handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_with_mock_transport)
    client = KookAPIClient("")

    with pytest.raises(ValueError, match="media byte budget"):
        await client.download_card_image("https://img.kookapp.cn/large", max_bytes=2)
    with pytest.raises(httpx.HTTPStatusError):
        await client.download_card_image("https://img.kookapp.cn/redirect", max_bytes=20)
    assert downloaded_paths == ["/large", "/redirect"]
