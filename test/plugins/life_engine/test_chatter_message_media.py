from __future__ import annotations

import base64
from types import SimpleNamespace

from plugins.life_engine.core.chatter import LifeRecognizeVoiceTool
from src.core.models.message import Message, MessageType

_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
_WAV_BYTES = b"RIFF$\x00\x00\x00WAVEfmt "
_MP4_BYTES = b"\x00\x00\x00\x18ftypmp42"


def _base64(data: bytes) -> str:
    return "base64|" + base64.b64encode(data).decode("ascii")


def _make_tool(messages: list[Message]) -> LifeRecognizeVoiceTool:
    tool = LifeRecognizeVoiceTool.__new__(LifeRecognizeVoiceTool)
    tool.chat_stream = SimpleNamespace(
        stream_id="stream-1",
        context=SimpleNamespace(
            unread_messages=messages,
            current_message=None,
            history_messages=[],
        )
    )
    return tool


def _message(
    message_id: str,
    *,
    media: list[dict] | None = None,
) -> Message:
    return Message(
        message_id=message_id,
        content={"media": media or []},
        message_type=MessageType.IMAGE if media else MessageType.TEXT,
        sender_id="user-1",
        sender_name="Alice",
        platform="qq",
        chat_type="private",
        stream_id="stream-1",
    )


def test_selects_latest_unread_media() -> None:
    tool = _make_tool([
        _message("m1", media=[{"type": "image", "data": _base64(_PNG_BYTES)}]),
        _message("m2", media=[{"type": "video", "data": {"base64": _base64(_MP4_BYTES)}}]),
    ])

    selected = tool._select_media("latest", "auto")

    assert selected is not None
    assert selected.message.message_id == "m2"
    assert selected.kind == "video"
    assert selected.data_for_native == _base64(_MP4_BYTES)


def test_filters_by_media_type() -> None:
    tool = _make_tool([
        _message("m1", media=[{"type": "image", "data": _base64(_PNG_BYTES)}]),
        _message("m2", media=[{"type": "video", "data": {"base64": _base64(_MP4_BYTES)}}]),
    ])

    selected = tool._select_media("latest", "image")

    assert selected is not None
    assert selected.message.message_id == "m1"
    assert selected.kind == "image"


def test_filters_audio_media_type() -> None:
    tool = _make_tool([
        _message("m1", media=[{"type": "image", "data": _base64(_PNG_BYTES)}]),
        _message(
            "m2",
            media=[
                {
                    "type": "voice",
                    "data": {
                        "base64": _base64(_WAV_BYTES),
                        "filename": "sound.wav",
                        "mime_type": "audio/wav",
                    },
                }
            ],
        ),
    ])

    selected = tool._select_media("latest", "audio")

    assert selected is not None
    assert selected.message.message_id == "m2"
    assert selected.kind == "audio"
    assert selected.data_for_native == _base64(_WAV_BYTES)
    assert selected.mime_type == "audio/wav"


def test_audio_media_type_uses_nested_mime() -> None:
    tool = _make_tool([
        _message(
            "m1",
            media=[
                {
                    "type": "voice",
                    "data": {
                        "base64": _base64(_WAV_BYTES),
                        "filename": "sound.wav",
                        "mime_type": "audio/wav",
                    },
                }
            ],
        ),
    ])

    selected = tool._select_media("latest", "audio")

    assert selected is not None
    assert selected.mime_type == "audio/wav"
