"""Generate a local image through the configured OpenAI-compatible Images API."""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
import json
import re
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI, DefaultAsyncHttpxClient
from PIL import Image, UnidentifiedImageError

from src.app.plugin_system.api.llm_api import get_model_set_by_name
from src.app.plugin_system.base import BaseTool
from src.kernel.llm.types import ModelEntry

from ..storage.workspace_file_io import project_exact_bytes, read_exact_bytes, run_workspace_file_io
from .image_delivery import (
    ImageDeliveryUnavailable,
    ImageGenerationResult,
    prepare_image_delivery,
    send_generated_image,
)
from .image_references import (
    MAX_IMAGE_REFERENCES,
    MAX_REFERENCE_IMAGE_BYTES,
    MAX_REFERENCE_TOTAL_BYTES,
    ImageReference,
    ImageReferenceError,
    resolve_current_image_references,
)

ImageSize = Literal["1024x1024", "1536x1024", "1024x1536"]
ImageQuality = Literal["low", "medium", "high"]
_MAX_IMAGE_BYTES = 20 * 1024 * 1024  # Limit of action-life_send_image.
_MAX_RESPONSE_BYTES = 4 * ((_MAX_IMAGE_BYTES + 2) // 3) + 64 * 1024
_MAX_IMAGE_PIXELS = 16 * 1024 * 1024
_MAX_PROMPT_BYTES = 24 * 1024
_SUFFIXES = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}
_IMAGE_DIRECTORY = "runtime/generated_images"
_GENERATED_NAME = re.compile(r"[0-9a-f]{32}\.(png|jpg|webp)\Z")


class InvalidImageResponse(ValueError):
    """The gateway returned no usable image."""


async def _request_image(
    route: ModelEntry,
    *,
    prompt: str,
    size: ImageSize,
    quality: ImageQuality,
    timeout: float,
    references: list[ImageReference],
) -> bytearray:
    body = bytearray()
    async with asyncio.timeout(timeout):
        async with AsyncOpenAI(
            api_key=route["api_key"], base_url=route["base_url"],
            max_retries=0, timeout=timeout,
            http_client=DefaultAsyncHttpxClient(follow_redirects=False),
        ) as client:
            images = client.images.with_streaming_response
            options = dict(model=route["model_identifier"], prompt=prompt, n=1, size=size, quality=quality)
            if references:
                source = references[0] if len(references) == 1 else references
                request = images.edit(image=source, **options)
            else:
                request = images.generate(**options)
            async with request as response:
                async for chunk in response.iter_bytes(chunk_size=64 * 1024):
                    if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                        raise InvalidImageResponse("ImageResponseTooLarge")
                    body.extend(chunk)
    return body


def _image_payload(body: bytearray) -> bytes | str:
    try:
        images = json.loads(body)["data"]
        if not isinstance(images, list) or len(images) != 1:
            raise InvalidImageResponse("ExpectedOneImage")
        item = images[0]
        if not isinstance(item, dict):
            raise InvalidImageResponse("InvalidImagePayload")
        encoded = item.get("b64_json")
        if encoded is None and isinstance(item.get("url"), str):
            return item["url"]
        if not isinstance(encoded, str) or len(encoded) > 4 * ((_MAX_IMAGE_BYTES + 2) // 3):
            raise InvalidImageResponse("ImagePayloadInvalidOrTooLarge")
        return base64.b64decode(encoded, validate=True)
    except (KeyError, TypeError, json.JSONDecodeError, UnicodeError, binascii.Error) as exc:
        raise InvalidImageResponse("InvalidImagePayload") from exc


async def _download_image(url: str, hosts: list[str], timeout: float) -> bytes:
    try:
        target = urlsplit(url)
        valid = (
            target.scheme == "https" and target.hostname in hosts
            and target.port in (None, 443) and not target.username and not target.password
            and not target.fragment and not any(c.isspace() or c == "\\" for c in url)
        )
    except ValueError:
        valid = False
    if not valid:
        raise InvalidImageResponse("ImageDownloadHostNotAllowed")

    data = bytearray()
    try:
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(follow_redirects=False, timeout=timeout) as client:
                async with client.stream("GET", url) as response:
                    response.raise_for_status()
                    async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                        if len(data) + len(chunk) > _MAX_IMAGE_BYTES:
                            raise InvalidImageResponse("ImageDownloadTooLarge")
                        data.extend(chunk)
    except (httpx.HTTPError, TimeoutError) as exc:
        raise InvalidImageResponse("ImageDownloadFailed") from exc
    return bytes(data)


def _image_details(data: bytes) -> tuple[str, int, int]:
    if not data or len(data) > _MAX_IMAGE_BYTES:
        raise InvalidImageResponse("ImagePayloadInvalidOrTooLarge")
    try:
        with Image.open(io.BytesIO(data)) as image:
            suffix = _SUFFIXES.get(image.format)
            width, height = image.size
            if suffix is None or width * height > _MAX_IMAGE_PIXELS:
                raise InvalidImageResponse("ImageFormatOrDimensionsInvalid")
            image.verify()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, SyntaxError) as exc:
        raise InvalidImageResponse("InvalidImageBytes") from exc

    return suffix, width, height


def _mime_type(suffix: str) -> str:
    return f"image/{'jpeg' if suffix == 'jpg' else suffix}"


def _save_image(workspace: Path, data: bytes) -> dict[str, Any]:
    suffix, width, height = _image_details(data)
    relative = f"{_IMAGE_DIRECTORY}/{uuid4().hex}.{suffix}"
    project_exact_bytes(workspace, relative, data, max_bytes=_MAX_IMAGE_BYTES)
    return {
        "path": str(workspace / relative),
        "width": width,
        "height": height,
        "mime_type": _mime_type(suffix),
    }


def _load_references(
    tool: BaseTool, workspace: Path, image_refs: list[int], reference_paths: list[str],
) -> list[ImageReference]:
    if len(image_refs) + len(reference_paths) > MAX_IMAGE_REFERENCES:
        raise ImageReferenceError("ImageReferenceCountInvalid")
    references = resolve_current_image_references(tool, image_refs) if image_refs else []
    for path in reference_paths:
        if not isinstance(path, str):
            raise ImageReferenceError("GeneratedImageReferenceInvalid")
        target = Path(path)
        if target.parent != workspace / _IMAGE_DIRECTORY or not _GENERATED_NAME.fullmatch(target.name):
            raise ImageReferenceError("GeneratedImageReferenceInvalid")
        try:
            data = read_exact_bytes(
                workspace, f"{_IMAGE_DIRECTORY}/{target.name}", max_bytes=MAX_REFERENCE_IMAGE_BYTES,
            )
        except (OSError, RuntimeError) as exc:
            raise ImageReferenceError("GeneratedImageReferenceUnavailable") from exc
        references.append((target.name, data, _mime_type(target.suffix[1:])))

    if sum(len(data) for _, data, _ in references) > MAX_REFERENCE_TOTAL_BYTES:
        raise ImageReferenceError("ImageReferencesTooLarge")
    for _, data, mime in references:
        try:
            suffix, _, _ = _image_details(data)
        except InvalidImageResponse as exc:
            raise ImageReferenceError("ImageReferenceBytesInvalid") from exc
        if _mime_type(suffix) != mime:
            raise ImageReferenceError("ImageReferenceMimeMismatch")
    return references


class GenerateImageTool(BaseTool):
    """Create or edit an image and optionally deliver it to an explicit destination."""

    tool_name = "generate_image"
    tool_description = (
        "生成一张图片，或者使用参考图生成和修改。返回成图的本地绝对路径和实际尺寸。"
        "要生成后直接发给指定会话，请从 nucleus_proactive_query(resource=reachability) "
        "返回的同一条目标记录中原样填写 audience_ref 和 surface_ref，然后查看 delivery.status。"
        "只在 delivery.status 为 delivered 时告诉对方已送达。"
        "省略目标时只保存；需要发到当前聊天，可把 path 传给 action-life_send_image。"
    )
    chatter_allow: ClassVar[list[str]] = ["life_chatter"]
    auto_reason_parameter: ClassVar[bool] = False

    @classmethod
    def to_schema(cls) -> dict[str, Any]:
        schema = super().to_schema()
        schema["function"]["name"] = cls.tool_name
        schema["function"]["parameters"]["additionalProperties"] = False
        return schema

    async def execute(
        self,
        prompt: Annotated[str, "描述你要生成的画面、构图、风格和需要原样出现的文字。"],
        size: Annotated[ImageSize, "图片尺寸，默认为 1024x1024，横图 1536x1024，竖图 1024x1536。"] = "1024x1024",
        quality: Annotated[ImageQuality, "生成质量，默认 medium。"] = "medium",
        image_refs: Annotated[
            list[int] | None, "引用触发本轮的同一条消息中的普通图片编号，从 1 起，例如 [1]。",
        ] = None,
        reference_paths: Annotated[
            list[str] | None, "要参考或继续修改的已生成图片；原样填写本工具先前返回的绝对路径。",
        ] = None,
        audience_ref: Annotated[str, "从已登记会话记录取得的对象引用，发送时与 surface_ref 同填。"] = "",
        surface_ref: Annotated[str, "与 audience_ref 来自同一条会话记录的完整会话引用。"] = "",
    ) -> tuple[bool, dict[str, Any]]:
        if not isinstance(prompt, str) or not prompt.strip() or "\0" in prompt:
            return False, {"error": "InvalidImagePrompt"}
        try:
            prompt_bytes = prompt.encode("utf-8")
        except UnicodeError:
            return False, {"error": "InvalidImagePrompt"}
        if len(prompt_bytes) > _MAX_PROMPT_BYTES:
            return False, {"error": "ImagePromptTooLarge", "max_bytes": _MAX_PROMPT_BYTES}
        if size not in ("1024x1024", "1536x1024", "1024x1536") or quality not in (
            "low", "medium", "high",
        ):
            return False, {"error": "InvalidImageOptions"}

        config = self.plugin.config
        settings = config.image_generation
        if not settings.enabled:
            return False, {"error": "ImageGenerationDisabled"}

        if (image_refs is not None and not isinstance(image_refs, list)) or (
            reference_paths is not None and not isinstance(reference_paths, list)
        ):
            return False, {"error": "ImageReferenceListInvalid"}
        if (
            not isinstance(audience_ref, str) or not isinstance(surface_ref, str)
            or bool(audience_ref) != bool(surface_ref)
        ):
            return False, {"error": "ImageDeliveryDestinationInvalid"}

        workspace = Path(config.settings.workspace_path).resolve()
        references = []
        if image_refs or reference_paths:
            try:
                references = await run_workspace_file_io(
                    _load_references, self, workspace, image_refs or [], reference_paths or [],
                )
            except ImageReferenceError as exc:
                return False, {"error": str(exc)}

        destination = None
        if audience_ref:
            try:
                destination = await prepare_image_delivery(
                    self, audience_ref=audience_ref, surface_ref=surface_ref,
                )
            except ImageDeliveryUnavailable as exc:
                return False, {"error": str(exc)}

        try:
            route = get_model_set_by_name(settings.model)[0]
        except (IndexError, KeyError, ValueError):
            return False, {"error": "ImageModelNotConfigured"}
        if route["client_type"] != "openai" or not route["api_key"] or not route["base_url"]:
            return False, {"error": "ImageModelRouteInvalid"}

        try:
            body = await _request_image(
                route, prompt=prompt, size=size, quality=quality,
                timeout=settings.timeout_seconds, references=references,
            )
            payload = await run_workspace_file_io(_image_payload, body)
            if isinstance(payload, str):
                payload = await _download_image(payload, settings.download_hosts, settings.timeout_seconds)
        except (TimeoutError, APITimeoutError):
            return False, {"error": "ImageGenerationTimeout"}
        except APIStatusError as exc:
            return False, {"error": "ImageProviderRejected", "http_status": exc.status_code}
        except APIConnectionError:
            return False, {"error": "ImageProviderUnavailable"}
        except InvalidImageResponse as exc:
            return False, {"error": str(exc)}

        try:
            image = await run_workspace_file_io(
                _save_image, workspace, payload,
            )
        except InvalidImageResponse as exc:
            return False, {"error": str(exc)}
        except (OSError, RuntimeError):
            return False, {"error": "ImageSaveFailed"}
        delivery = {"status": "not_requested"}
        if destination is not None:
            delivery = await send_generated_image(destination, path=Path(image["path"]))
        return True, ImageGenerationResult({
            **image, "model": route["model_identifier"], "provider": route["api_provider"],
            "delivery": delivery,
        })
