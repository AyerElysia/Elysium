"""Take image inputs from the message bound to the active tool call."""

from __future__ import annotations

from src.core.components.base.tool import BaseTool
from src.core.models.media import MediaSegmentType

MAX_IMAGE_REFERENCES = 4
MAX_REFERENCE_IMAGE_BYTES = 10 * 1024 * 1024
MAX_REFERENCE_TOTAL_BYTES = 20 * 1024 * 1024
_REFERENCE_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}

ImageReference = tuple[str, bytes, str]


class ImageReferenceError(ValueError):
    """A requested attachment cannot be reused as an image reference."""


def resolve_current_image_references(
    tool: BaseTool,
    indices: list[int],
    *,
    max_item_bytes: int = MAX_REFERENCE_IMAGE_BYTES,
    max_total_bytes: int = MAX_REFERENCE_TOTAL_BYTES,
) -> list[ImageReference]:
    """Return references in caller order from the active message's image attachments.

    Transport validation binds inline bytes to each immutable attachment.
    Descriptor-only history may identify an image but cannot supply its bytes.
    """
    if not isinstance(indices, list) or not (1 <= len(indices) <= MAX_IMAGE_REFERENCES):
        raise ImageReferenceError("ImageReferenceCountInvalid")
    if any(type(index) is not int or index < 1 for index in indices):
        raise ImageReferenceError("ImageReferenceIndexInvalid")
    if len(set(indices)) != len(indices):
        raise ImageReferenceError("ImageReferenceIndexDuplicated")

    message = tool.trigger_message
    if not message or not message.message_id or not message.stream_id:
        raise ImageReferenceError("ImageReferenceMessageUnavailable")
    if message.stream_id != tool.stream_id:
        raise ImageReferenceError("ImageReferenceOutsideCurrentChat")
    active_stream = getattr(getattr(tool, "chat_stream", None), "stream_id", "")
    if active_stream and active_stream != message.stream_id:
        raise ImageReferenceError("ImageReferenceOutsideCurrentChat")

    images = [
        attachment.media_ref for attachment in message.attachments
        if attachment.segment_type is MediaSegmentType.IMAGE
    ]
    if max(indices) > len(images):
        raise ImageReferenceError("ImageReferenceIndexNotFound")

    references: list[ImageReference] = []
    total_bytes = 0
    for index in indices:
        ref = images[index - 1]
        if ref.source_message_id is not None and ref.source_message_id != message.message_id:
            raise ImageReferenceError("ImageReferenceOutsideCurrentMessage")
        if not ref.data:
            raise ImageReferenceError("ImageReferenceBytesUnavailable")
        extension = _REFERENCE_EXTENSIONS.get(ref.mime_type)
        if extension is None:
            raise ImageReferenceError("ImageReferenceFormatUnsupported")
        if ref.size_bytes > max_item_bytes:
            raise ImageReferenceError("ImageReferenceTooLarge")
        total_bytes += ref.size_bytes
        if total_bytes > max_total_bytes:
            raise ImageReferenceError("ImageReferencesTooLarge")
        references.append((f"image-{index}.{extension}", ref.data, ref.mime_type))
    return references
