"""Generate a local image through the configured OpenAI-compatible Images API."""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
import json
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal
from uuid import uuid4

from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI, DefaultAsyncHttpxClient
from PIL import Image, UnidentifiedImageError

from src.app.plugin_system.api.llm_api import get_model_set_by_name
from src.app.plugin_system.base import BaseTool
from src.kernel.llm.types import ModelEntry

from ..storage.workspace_file_io import project_exact_bytes, run_workspace_file_io

ImageSize = Literal["1024x1024", "1536x1024", "1024x1536"]
ImageQuality = Literal["low", "medium", "high"]
_MAX_IMAGE_BYTES = 20 * 1024 * 1024  # Limit of action-life_send_image.
_MAX_RESPONSE_BYTES = 4 * ((_MAX_IMAGE_BYTES + 2) // 3) + 64 * 1024
_MAX_IMAGE_PIXELS = 16 * 1024 * 1024
_MAX_PROMPT_BYTES = 24 * 1024
_SUFFIXES = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}


class InvalidImageResponse(ValueError):
    """The gateway returned no usable image."""


async def _request_image(
    route: ModelEntry,
    *,
    prompt: str,
    size: ImageSize,
    quality: ImageQuality,
    timeout: float,
) -> bytearray:
    body = bytearray()
    async with asyncio.timeout(timeout):
        async with AsyncOpenAI(
            api_key=route["api_key"], base_url=route["base_url"],
            max_retries=0, timeout=timeout,
            http_client=DefaultAsyncHttpxClient(follow_redirects=False),
        ) as client:
            async with client.images.with_streaming_response.generate(
                model=route["model_identifier"], prompt=prompt, n=1,
                size=size, quality=quality,
            ) as response:
                async for chunk in response.iter_bytes(chunk_size=64 * 1024):
                    if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                        raise InvalidImageResponse("ImageResponseTooLarge")
                    body.extend(chunk)
    return body


def _save_image(workspace: Path, body: bytearray) -> dict[str, Any]:
    try:
        images = json.loads(body)["data"]
        if not isinstance(images, list) or len(images) != 1:
            raise InvalidImageResponse("ExpectedOneImage")
        encoded = images[0]["b64_json"]
        if not isinstance(encoded, str) or len(encoded) > 4 * ((_MAX_IMAGE_BYTES + 2) // 3):
            raise InvalidImageResponse("ImagePayloadInvalidOrTooLarge")
        data = base64.b64decode(encoded, validate=True)
    except (KeyError, TypeError, json.JSONDecodeError, UnicodeError, binascii.Error) as exc:
        raise InvalidImageResponse("InvalidImagePayload") from exc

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

    relative = f"runtime/generated_images/{uuid4().hex}.{suffix}"
    project_exact_bytes(workspace, relative, data, max_bytes=_MAX_IMAGE_BYTES)
    return {
        "path": str(workspace / relative),
        "width": width,
        "height": height,
        "mime_type": f"image/{'jpeg' if suffix == 'jpg' else suffix}",
    }


class GenerateImageTool(BaseTool):
    """Make one image available for the active chat's existing send action."""

    tool_name = "generate_image"
    tool_description = (
        "根据文字描述生成一张图片。返回图片的本地绝对路径和实际尺寸。"
        "如果你想把成图发给当前聊天，把返回的 path 传给 action-life_send_image。"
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

        try:
            route = get_model_set_by_name(settings.model)[0]
        except (KeyError, ValueError):
            return False, {"error": "ImageModelNotConfigured"}
        if route["client_type"] != "openai" or not route["api_key"] or not route["base_url"]:
            return False, {"error": "ImageModelRouteInvalid"}

        try:
            body = await _request_image(
                route, prompt=prompt, size=size, quality=quality,
                timeout=settings.timeout_seconds,
            )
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
                _save_image, Path(config.settings.workspace_path).resolve(), body,
            )
        except InvalidImageResponse as exc:
            return False, {"error": str(exc)}
        except (OSError, RuntimeError):
            return False, {"error": "ImageSaveFailed"}
        return True, {**image, "model": route["model_identifier"], "provider": route["api_provider"]}
