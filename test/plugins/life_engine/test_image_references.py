"""Verify reference inputs come from canonical attachments in the active chat."""

import base64
from types import SimpleNamespace

import pytest

from plugins.life_engine.tools.image_references import (
    ImageReferenceError,
    resolve_current_image_references,
)
from src.core.models.media import MediaAttachment, MediaSegmentType
from src.core.models.message import Message
from src.kernel.llm.payload.media import MediaKind, MediaRef

_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMB/TxXDe0AAAAASUVORK5CYII="
)


def _image(data: bytes = _PNG, *, source: str | None = "message-1") -> MediaAttachment:
    return MediaAttachment(
        segment_type=MediaSegmentType.IMAGE,
        media_ref=MediaRef.from_bytes(data, kind=MediaKind.IMAGE, source_message_id=source),
        filename="../../private-source-name.png",
    )


def _tool(attachments: list[MediaAttachment], *, stream: str = "stream-1"):
    return SimpleNamespace(
        trigger_message=Message(message_id="message-1", stream_id="stream-1", attachments=attachments),
        stream_id=stream,
        chat_stream=SimpleNamespace(stream_id=stream),
    )


def test_reference_selection_returns_verified_bytes_and_uses_safe_filenames() -> None:
    other = _PNG + b"other"
    emoji = MediaAttachment(segment_type=MediaSegmentType.EMOJI, media_ref=_image().media_ref)
    tool = _tool([emoji, _image(), _image(other, source=None)])

    assert resolve_current_image_references(tool, [2, 1]) == [
        ("image-2.png", other, "image/png"),
        ("image-1.png", _PNG, "image/png"),
    ]


@pytest.mark.parametrize(
    ("indices", "error"),
    [([], "ImageReferenceCountInvalid"), ([True], "ImageReferenceIndexInvalid"),
     ([1, 1], "ImageReferenceIndexDuplicated"), ([2], "ImageReferenceIndexNotFound")],
)
def test_reference_selection_checks_indices(indices: list[int], error: str) -> None:
    with pytest.raises(ImageReferenceError, match=error):
        resolve_current_image_references(_tool([_image()]), indices)


def test_reference_selection_requires_same_chat_and_source() -> None:
    with pytest.raises(ImageReferenceError, match="ImageReferenceOutsideCurrentChat"):
        resolve_current_image_references(_tool([_image()], stream="elsewhere"), [1])
    with pytest.raises(ImageReferenceError, match="ImageReferenceOutsideCurrentMessage"):
        resolve_current_image_references(_tool([_image(source="other-message")]), [1])


def test_reference_selection_rejects_descriptor_only_history() -> None:
    descriptor = MediaAttachment.from_descriptor(_image().to_descriptor())
    with pytest.raises(ImageReferenceError, match="ImageReferenceBytesUnavailable"):
        resolve_current_image_references(_tool([descriptor]), [1])


def test_reference_selection_obeys_individual_and_aggregate_limits() -> None:
    tool = _tool([_image(), _image()])
    with pytest.raises(ImageReferenceError, match="ImageReferenceTooLarge"):
        resolve_current_image_references(tool, [1], max_item_bytes=len(_PNG) - 1)
    with pytest.raises(ImageReferenceError, match="ImageReferencesTooLarge"):
        resolve_current_image_references(tool, [1, 2], max_total_bytes=len(_PNG) * 2 - 1)
