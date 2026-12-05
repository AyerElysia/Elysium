"""KOOK 事件处理

将 KOOK 事件（s=0 的 d 字段）转换为 MessageEnvelope。
纯传输层：不做内容过滤、不做行为判断。

消息类型（type）:
    1=文本, 2=图片, 3=视频, 4=文件, 8=语音, 9=KMarkdown, 10=卡片, 255=系统事件
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
from typing import Any, Callable
from urllib.parse import urlsplit

from src.app.plugin_system.api.log_api import get_logger
from src.core.media_planner import DEFAULT_MAX_ITEM_BYTES, DEFAULT_MAX_TOTAL_BYTES
from src.core.transport.received_files import persist_received_file
from src.core.transport.wire import (
    MessageBuilder,
    MessageEnvelope,
    SegPayload,
    UserRole,
)

from .client import KookAPIClient
from .config import KookAdapterConfig

logger = get_logger("kook_adapter")

_CARD_IMAGE_CDN_HOSTS = frozenset({"img.kookapp.cn", "img.kaiheila.cn"})
_CARD_IMAGE_DEADLINE_SECONDS = 6.0
_CARD_MAX_IMAGES = 4


def _kook_event_unix_seconds(event: dict[str, Any]) -> float | None:
    """Normalize KOOK create_at / msg_timestamp to unix seconds."""

    raw = event.get("msg_timestamp")
    if raw in {None, ""}:
        raw = event.get("create_at")
    if raw in {None, ""}:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value > 1e17:
        value /= 1e9
    elif value > 1e14:
        value /= 1e6
    elif value > 1e11:
        value /= 1e3
    return value


def rest_direct_message_to_person_event(
    message: dict[str, Any],
    *,
    target_id: str,
) -> dict[str, Any]:
    """Map one REST private-message row onto the Gateway PERSON event shape."""

    author = message.get("author") if isinstance(message.get("author"), dict) else {}
    msg_id = str(message.get("id") or message.get("msg_id") or "").strip()
    author_id = str(message.get("author_id") or author.get("id") or "").strip()
    create_at = message.get("create_at") or message.get("msg_timestamp")
    event = {
        "channel_type": "PERSON",
        "type": message.get("type", 1),
        "target_id": str(target_id or "").strip(),
        "author_id": author_id,
        "content": str(message.get("content") or ""),
        "msg_id": msg_id,
        "extra": {"author": author},
    }
    if create_at not in {None, ""}:
        event["msg_timestamp"] = create_at
        event["create_at"] = create_at
    return event


def select_unread_direct_messages(
    messages: list[dict[str, Any]],
    *,
    bot_id: str,
    seen_ids: set[str],
    unread_count: int,
    limit: int,
) -> list[dict[str, Any]]:
    """Pick the newest unread user DMs; never walk older history on later polls.

    KOOK last_read_time is not a reliable unread watermark. unread_count names
    the newest window. Already-seen ids are dropped inside that window only.
    """

    user_messages: list[dict[str, Any]] = []
    for message in messages:
        msg_id = str(message.get("id") or "").strip()
        author = message.get("author") if isinstance(message.get("author"), dict) else {}
        author_id = str(message.get("author_id") or author.get("id") or "").strip()
        if not msg_id:
            continue
        if bot_id and author_id == bot_id:
            continue
        user_messages.append(message)
    user_messages.sort(key=lambda item: int(item.get("create_at") or 0))
    window_size = min(max(unread_count, 0), limit, len(user_messages))
    if window_size <= 0:
        return []
    window = user_messages[-window_size:]
    pending: list[dict[str, Any]] = []
    for message in window:
        msg_id = str(message.get("id") or "").strip()
        if msg_id in seen_ids:
            continue
        pending.append(message)
    return pending


# KMarkdown 内嵌媒体语法: (img)/(video)/(audio)/(file)[url]
_KMD_MEDIA_RE = re.compile(r"\((img|video|audio|file)\)\[([^\]]+)\]")
# KMarkdown 提及语法: (met)用户ID/here/all(met)
_KMD_MET_RE = re.compile(r"\(met\)([^()]+)\(met\)")
# KMarkdown 服务器表情: (emj)表情名(emj)[表情ID]
_KMD_EMJ_RE = re.compile(r"\(emj\)([^()]+)\(emj\)\[[^\]]+\]")
# unicode emoji shortcode: :name:
_KMD_SHORTCODE_RE = re.compile(r":([a-zA-Z0-9_+\-]+):")
# 频道/角色提及
_KMD_CHN_RE = re.compile(r"\(chn\)([^()]+)\(chn\)")
_KMD_ROL_RE = re.compile(r"\(rol\)([^()]+)\(rol\)")


class KookEventHandler:
    """KOOK 事件 → MessageEnvelope 转换器。"""

    def __init__(
        self,
        get_config: Callable[[], KookAdapterConfig | None],
        bot_id: str,
        client: KookAPIClient | None = None,
    ) -> None:
        self._get_config = get_config
        self._bot_id = bot_id
        self._client = client

    def _config(self) -> KookAdapterConfig | None:
        return self._get_config()

    async def handle_event(self, event: dict[str, Any]) -> MessageEnvelope | None:
        """处理 KOOK 事件，返回 MessageEnvelope 或 None。"""
        msg_type = event.get("type")
        channel_type = event.get("channel_type", "")
        author_id = event.get("author_id", "")

        # 忽略 Bot 自己的消息
        if author_id == self._bot_id:
            return None

        # 系统事件（type=255）暂不转发到核心
        if msg_type == 255:
            self._handle_system_event(event)
            return None

        # 频道过滤（配置驱动，非内容规则）
        if not self._should_process(channel_type, event):
            return None

        return await self._build_envelope(event)

    def _should_process(self, channel_type: str, event: dict[str, Any]) -> bool:
        """根据配置判断是否处理该消息（频道黑白名单 / 私信开关）。"""
        config = self._config()
        if not config:
            return True

        if channel_type == "PERSON":
            return config.features.enable_dm

        if channel_type == "GROUP":
            target_id = event.get("target_id", "")
            list_type = config.features.channel_list_type
            channel_list = config.features.channel_list

            if not channel_list:
                return True  # 空名单 = 不过滤

            in_list = target_id in channel_list
            if list_type == "whitelist":
                return in_list
            else:  # blacklist
                return not in_list

        return True

    async def _build_envelope(self, event: dict[str, Any]) -> MessageEnvelope:
        """将 KOOK 消息事件构建为 MessageEnvelope（与 napcat 段格式对齐）。"""
        extra = event.get("extra", {})
        author = extra.get("author", {})
        channel_type = event.get("channel_type", "GROUP")

        author_id = event.get("author_id", "")
        author_name = author.get("username", "") or author.get("nickname", "") or author_id
        content = event.get("content", "")
        msg_id = event.get("msg_id", "")
        msg_type = event.get("type", 1)
        target_id = event.get("target_id", "")
        guild_id = extra.get("guild_id", "")
        channel_name = extra.get("channel_name", "")
        mention_list = extra.get("mention", [])

        # 构建消息段（媒体类消息需下载媒体数据）
        segments: list[SegPayload] = await self._build_segments(msg_type, content, extra)

        # 是否被 @（metadata mention 列表或 KMarkdown (met) 语法）
        kmd_met_ids: list[str] = []
        if msg_type == 9:
            kmd_met_ids = _KMD_MET_RE.findall(content)
        is_mentioned = self._bot_id in mention_list or self._bot_id in kmd_met_ids

        if not segments:
            logger.debug(f"KOOK 消息无可解析内容 type={msg_type}")
            segments = [SegPayload(type="text", data="")]

        # 角色映射（KOOK 服务器内置角色: 0=创建者, 1=管理员）
        author_roles = author.get("roles") or []
        if author.get("is_bot"):
            user_role = UserRole.BOT
        elif 0 in author_roles:
            user_role = UserRole.OWNER
        elif 1 in author_roles:
            user_role = UserRole.OPERATOR
        elif channel_type == "PERSON":
            user_role = UserRole.OTHER
        else:
            user_role = UserRole.MEMBER

        # 构建 envelope（MessageBuilder 为链式 API，无构造参数）
        is_dm = channel_type == "PERSON"
        builder = (
            MessageBuilder()
            .direction("incoming")
            .message_id(msg_id)
            .platform("kook")
            .from_user(
                user_id=author_id,
                platform="kook",
                nickname=author_name,
                role=user_role,
            )
        )
        if not is_dm:
            builder.from_group(
                group_id=target_id,
                platform="kook",
                name=channel_name,
            )

        builder.seg_list(segments)
        builder.metadata(
            {
                "is_mentioned": is_mentioned,
                "kook_guild_id": guild_id,
                "kook_channel_type": channel_type,
                "kook_target_id": target_id,
            }
        )
        occurred_at = _kook_event_unix_seconds(event)
        if occurred_at is not None:
            builder.timestamp_ms(int(occurred_at * 1000))

        envelope = builder.build()
        if occurred_at is not None:
            message_info = envelope.get("message_info")
            if isinstance(message_info, dict):
                message_info["time"] = occurred_at
        # 顶层快捷字段（兼容旧消费方）+ 原始事件
        envelope["raw_message"] = event
        envelope["kook_guild_id"] = guild_id
        envelope["kook_channel_type"] = channel_type
        envelope["kook_target_id"] = target_id
        envelope["kook_is_mentioned"] = is_mentioned

        return envelope

    # ─── 消息段构建 ─────────────────────────────────────────

    async def _build_segments(
        self, msg_type: int, content: str, extra: dict[str, Any]
    ) -> list[SegPayload]:
        """根据消息类型构建消息段列表。"""
        if msg_type == 2:  # 图片
            seg = await self._download_media_seg(content, "image")
            return [seg] if seg else [SegPayload(type="text", data="[图片]")]

        if msg_type == 3:  # 视频（体积大，占位处理）
            return [SegPayload(type="text", data="[视频消息]")]

        if msg_type == 4:  # 文件
            return await self._build_file_segments(content, extra)

        if msg_type == 8:  # 语音（听语音：下载音频进多模态链路）
            seg = await self._download_media_seg(content, "voice")
            return [seg] if seg else [SegPayload(type="text", data="[语音]")]

        if msg_type == 9:  # KMarkdown
            return await self._parse_kmarkdown(content)

        if msg_type == 10:  # 卡片消息
            return await self._build_card_segments(content)

        # type=1 纯文本及未知类型
        if content:
            return [SegPayload(type="text", data=content)]
        return []

    async def _download_media_seg(
        self, url: str, seg_type: str
    ) -> SegPayload | None:
        """下载媒体并构建 base64 数据段（框架禁止消费远程 URL，必须内联字节）。"""
        if not url or not self._client:
            return None
        try:
            media_bytes = await self._client.download_media_bytes(url)
        except Exception as exc:
            logger.error(f"KOOK 媒体下载失败: error_type={type(exc).__name__}")
            return None
        if not media_bytes:
            return None
        b64 = base64.b64encode(media_bytes).decode("ascii")
        return SegPayload(type=seg_type, data=b64)

    async def _build_file_segments(
        self, content: str, extra: dict[str, Any]
    ) -> list[SegPayload]:
        """文件消息：下载到本地并构建 file 段。"""
        attachments = extra.get("attachments") or {}
        file_name = attachments.get("name") or "file"
        file_size = attachments.get("size")

        if content and self._client:
            try:
                media_bytes = await self._client.download_media_bytes(content)
                reference = await persist_received_file(
                    media_bytes,
                    filename=file_name,
                    platform="kook",
                )
                return [
                    SegPayload(
                        type="file",
                        data={
                            "name": reference.filename,
                            "size": reference.size_bytes,
                            "path": str(reference.path),
                            "sha256": reference.sha256,
                            "storage_key": reference.storage_key,
                            "materialized": True,
                        },
                    )
                ]
            except Exception as exc:
                logger.error(
                    "KOOK 文件下载失败，保留元数据: "
                    f"error_type={type(exc).__name__}"
                )
        return [
            SegPayload(
                type="file",
                data={
                    "name": file_name,
                    "size": file_size,
                    "materialized": False,
                },
            )
        ]

    async def _parse_kmarkdown(self, content: str) -> list[SegPayload]:
        """解析 KMarkdown：文本/@/内嵌媒体/表情。"""
        segments: list[SegPayload] = []
        # 提取内嵌媒体
        media_matches = list(_KMD_MEDIA_RE.finditer(content))
        text = _KMD_MEDIA_RE.sub("\u0001", content)

        # 提及 → at 段
        def _met_repl(m: re.Match) -> str:
            return f"\u0002{m.group(1)}\u0003"

        text = _KMD_MET_RE.sub(_met_repl, text)

        # 服务器表情 / unicode shortcode / 频道 / 角色 → 文本占位
        text = _KMD_EMJ_RE.sub(lambda m: f"[表情:{m.group(1)}]", text)
        text = _KMD_SHORTCODE_RE.sub(lambda m: f"[表情:{m.group(1)}]", text)
        text = _KMD_CHN_RE.sub(lambda m: f"[频道:{m.group(1)}]", text)
        text = _KMD_ROL_RE.sub(lambda m: f"[角色:{m.group(1)}]", text)

        # 按占位符切分还原顺序
        media_iter = iter(media_matches)
        tokens = re.split("(\u0001|\u0002[^\u0003]*\u0003)", text)
        for token in tokens:
            if not token:
                continue
            if token == "\u0001":
                m = next(media_iter, None)
                if m:
                    seg = await self._kmd_media_to_seg(m.group(1), m.group(2))
                    if seg:
                        segments.append(seg)
            elif token.startswith("\u0002"):
                uid = token[1:-1]
                if uid in ("here", "all"):
                    segments.append(SegPayload(type="text", data=f"@{uid}"))
                else:
                    segments.append(SegPayload(type="at", data=uid))
            else:
                stripped = token.strip()
                if stripped:
                    segments.append(SegPayload(type="text", data=token))
        return segments

    async def _kmd_media_to_seg(self, kind: str, url: str) -> SegPayload | None:
        """KMarkdown 内嵌媒体 → 消息段。"""
        if kind == "img":
            seg = await self._download_media_seg(url, "image")
            return seg or SegPayload(type="text", data="[图片]")
        if kind == "audio":
            seg = await self._download_media_seg(url, "voice")
            return seg or SegPayload(type="text", data="[语音]")
        if kind == "video":
            return SegPayload(type="text", data="[视频消息]")
        if kind == "file":
            return SegPayload(type="file", data={"url": url})
        return None

    async def _build_card_segments(self, content: str) -> list[SegPayload]:
        """Materialize KOOK card text and image elements in display order."""
        try:
            cards = json.loads(content)
        except (ValueError, TypeError, RecursionError):
            return [SegPayload(type="text", data="[卡片消息]")]

        segments: list[SegPayload] = []
        pending_images: list[tuple[int, dict[str, Any]]] = []

        def append_text(text: str) -> None:
            text = text.strip()
            if not text:
                return
            segments.append(SegPayload(type="text", data=text))

        def walk(node: Any) -> None:
            if isinstance(node, list):
                for item in node:
                    walk(item)
            if not isinstance(node, dict):
                return
            kind = node.get("type")
            value = node.get("content")
            if isinstance(value, str):
                append_text(value)
            if kind == "image":
                if len(pending_images) >= _CARD_MAX_IMAGES:
                    append_text("[卡片图片超出读取数量]")
                    return
                alt = node.get("alt")
                placeholder = "[卡片图片不可用]"
                if isinstance(alt, str) and alt:
                    placeholder += f" {alt}"
                pending_images.append((len(segments), node))
                segments.append(SegPayload(type="text", data=placeholder))
                return
            if kind == "section":
                accessory, text = node.get("accessory"), node.get("text")
                if node.get("mode") == "left":
                    walk(accessory)
                    walk_text(text)
                else:
                    walk_text(text)
                    walk(accessory)
            for key, child in node.items():
                if kind == "section" and key in ("text", "accessory"):
                    continue
                if key == "text":
                    walk_text(child)
                else:
                    walk(child)

        def walk_text(node: Any) -> None:
            if isinstance(node, str):
                append_text(node)
            else:
                walk(node)

        try:
            walk(cards)
        except RecursionError:
            append_text("[卡片嵌套内容过深]")
        if pending_images and self._client:
            images = await asyncio.gather(*(
                self._read_card_image(node) for _, node in pending_images
            ))
            used_bytes = 0
            for (index, _), image in zip(pending_images, images, strict=True):
                if image is None:
                    continue
                if used_bytes + len(image) > DEFAULT_MAX_TOTAL_BYTES:
                    segments[index] = SegPayload(type="text", data="[卡片图片超出读取大小]")
                    continue
                used_bytes += len(image)
                segments[index] = SegPayload(
                    type="image", data=base64.b64encode(image).decode("ascii"),
                )
        result: list[SegPayload] = []
        for segment in segments:
            if result and result[-1]["type"] == segment["type"] == "text":
                result[-1]["data"] += "\n" + segment["data"]
            else:
                result.append(segment)
        return result or [SegPayload(type="text", data="[卡片消息]")]

    async def _read_card_image(self, node: dict[str, Any]) -> bytes | None:
        """Read one card image from the platform CDN within a total deadline."""
        if self._client is None:
            return None
        try:
            async with asyncio.timeout(_CARD_IMAGE_DEADLINE_SECONDS):
                for source in (node.get("src"), node.get("fallbackUrl")):
                    if not isinstance(source, str) or not source:
                        continue
                    try:
                        url = urlsplit(source)
                        if url.scheme != "https" or url.netloc not in _CARD_IMAGE_CDN_HOSTS:
                            continue
                        image = await self._client.download_card_image(
                            source, max_bytes=DEFAULT_MAX_ITEM_BYTES,
                        )
                    except Exception as exc:
                        logger.warning(f"KOOK 卡片图片读取失败: error_type={type(exc).__name__}")
                        continue
                    if image:
                        return image
        except TimeoutError:
            logger.warning("KOOK 卡片图片读取超时")
        return None

    def _handle_system_event(self, event: dict[str, Any]) -> None:
        """记录系统事件（仅日志，不转发）。"""
        extra = event.get("extra", {})
        event_type = extra.get("type", "unknown")
        body = extra.get("body", {})
        logger.debug(f"KOOK 系统事件: type={event_type} body_keys={list(body.keys())}")
