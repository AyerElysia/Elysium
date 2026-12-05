"""消息事件处理器

处理 message / message_sent 事件，将 OneBot 消息段转换为 MessageEnvelope。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import orjson

from src.app.plugin_system.api.log_api import get_logger
from src.core.transport.received_files import (
    MAX_RECEIVED_FILE_BYTES,
    persist_received_file,
)
from src.core.transport.wire import MessageBuilder, SegPayload, UserRole
from src.core.utils.base64_helper import base64_encode_bytes
from src.kernel.concurrency import get_task_manager

from ..utils.cache import (
    GROUP_INFO_TTL,
    MEMBER_INFO_TTL,
    SELF_INFO_TTL,
    get_cached,
    set_cached,
)
from ..utils.constants import ACCEPT_FORMAT, QQ_FACE, RealMessageType
from ..utils.media import download_image_base64

if TYPE_CHECKING:
    from ..client import NapCatClient
    from ..config import NapcatAdapterConfig

logger = get_logger("napcat_adapter")


class MessageEventHandler:
    """处理来自 NapCat 的消息事件。"""

    _AUDIO_EXTENSIONS = frozenset({
        ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".oga", ".opus", ".amr", ".silk",
    })
    _VIDEO_EXTENSIONS = frozenset({
        ".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".flv", ".wmv", ".mpeg", ".mpg", ".3gp", ".ts", ".m2ts",
    })
    _FILE_DOWNLOAD_TIMEOUT_SECONDS = 45.0
    _FORWARD_IMAGE_LIMIT = 4

    def __init__(self, client: "NapCatClient", get_config: Any) -> None:
        self._client = client
        self._get_config = get_config

    def _config(self) -> "NapcatAdapterConfig | None":
        return self._get_config()

    def _canonical_person_key(self, user_id: str) -> str:
        """Return an explicitly configured cross-platform person key."""
        config = self._config()
        if config is None:
            return ""
        aliases: dict[str, str] = {}
        for item in config.identity.account_identity_aliases:
            raw = str(item or "").strip()
            if not raw or "=" not in raw:
                continue
            account_id, canonical_key = raw.split("=", 1)
            account_id = account_id.strip()
            canonical_key = canonical_key.strip()
            if account_id and canonical_key:
                aliases[account_id] = canonical_key
        return aliases.get(str(user_id or "").strip(), "")

    # ------------------------------------------------------------------
    # 主入口
    # ------------------------------------------------------------------

    async def handle(self, raw: dict[str, Any]) -> Any:
        """处理 message 事件。"""
        # 忽略 Bot 自己的消息回声
        sender = raw.get("sender", {}) or {}
        sender_id = str(sender.get("user_id", "") or "").strip()
        self_id = str(raw.get("self_id", "") or "").strip()
        if sender_id and self_id and sender_id == self_id:
            logger.debug(f"忽略 Bot 自己的消息回声: message_id={raw.get('message_id', '')}")
            return None

        return await self._build_envelope(raw)

    async def handle_sent(self, raw: dict[str, Any]) -> Any:
        """处理 message_sent 事件（Bot 自己发送的消息回声感知）。

        默认不处理，避免重复。如需感知可在此扩展。
        """
        # 目前不推送 Bot 自己发的消息到核心
        return None

    # ------------------------------------------------------------------
    # Envelope 构建
    # ------------------------------------------------------------------

    async def _build_envelope(self, raw: dict[str, Any]) -> Any:
        """将原始消息构建为 MessageEnvelope。"""
        sender = raw.get("sender", {}) or {}
        message_type = raw.get("message_type")
        message_id = str(raw.get("message_id", ""))
        message_time = time.time()

        msg_builder = MessageBuilder()

        # 角色映射
        role = sender.get("role", "")
        if role == "owner":
            sender["role"] = UserRole.OWNER
        elif role == "admin":
            sender["role"] = UserRole.OPERATOR
        elif role == "member":
            sender["role"] = UserRole.MEMBER

        (
            msg_builder.direction("incoming")
            .message_id(message_id)
            .timestamp_ms(int(message_time * 1000))
            .from_user(
                user_id=str(sender.get("user_id", "")),
                platform="qq",
                nickname=sender.get("nickname", ""),
                cardname=sender.get("card", ""),
                user_avatar=sender.get("avatar", ""),
                role=sender.get("role", ""),
            )
        )

        # 群消息：附加群信息
        if message_type == "group":
            group_id = raw.get("group_id")
            if group_id:
                group_info = await self._get_group_info(group_id)
                msg_builder.from_group(
                    group_id=str(group_id),
                    platform="qq",
                    name=(group_info.get("group_name", "") if group_info else ""),
                )

        # 解析消息段
        segments = raw.get("message") or []
        seg_list: list[SegPayload] = []

        for segment in segments:
            if not isinstance(segment, dict):
                continue
            seg = await self._handle_segment(segment, raw)
            if seg:
                seg_list.append(seg)

        if not seg_list:
            logger.warning("消息内容为空，添加占位符文本")
            seg_list.append({"type": "text", "data": "[消息内容为空]"})

        msg_builder.format_info(
            content_format=[seg["type"] for seg in seg_list],
            accept_format=ACCEPT_FORMAT,
        )
        msg_builder.seg_list(seg_list)

        envelope = msg_builder.build()
        sender_id = str(sender.get("user_id", "") or "").strip()
        canonical_person_key = self._canonical_person_key(sender_id)
        message_info = envelope["message_info"]
        extra = message_info.get("extra")
        if not isinstance(extra, dict):
            extra = {}
            message_info["extra"] = extra
        extra.update({
            "sender_platform_account_key": f"qq:{sender_id}" if sender_id else "",
            "canonical_person_key": canonical_person_key,
            "identity_resolution_status": "resolved",
            "identity_display_name_source": "onebot_sender",
        })
        return envelope

    # ------------------------------------------------------------------
    # 消息段分发
    # ------------------------------------------------------------------

    async def _handle_segment(
        self, segment: dict, raw_message: dict, in_reply: bool = False
    ) -> SegPayload | None:
        """处理单个消息段。"""
        seg_type = segment.get("type")
        if seg_type != RealMessageType.image and not isinstance(segment.get("data", {}), dict):
            return {"type": "text", "data": "[无法解析的消息段]"}

        match seg_type:
            case RealMessageType.text:
                return self._handle_text(segment)
            case RealMessageType.face:
                return self._handle_face(segment)
            case RealMessageType.image:
                return await self._handle_image(segment)
            case RealMessageType.at:
                return await self._handle_at(segment, raw_message)
            case RealMessageType.reply:
                return await self._handle_reply(segment, raw_message, in_reply)
            case RealMessageType.record:
                return await self._handle_record(segment)
            case RealMessageType.video:
                return await self._handle_video(segment)
            case RealMessageType.rps:
                return self._handle_rps(segment)
            case RealMessageType.dice:
                return self._handle_dice(segment)
            case RealMessageType.forward:
                return await self._handle_forward(segment)
            case RealMessageType.json:
                return self._handle_json(segment)
            case RealMessageType.file:
                return await self._handle_file(segment, raw_message)
            case _:
                logger.debug(f"不支持的消息段类型: {seg_type}")
                return None

    # ------------------------------------------------------------------
    # 各类型消息段处理
    # ------------------------------------------------------------------

    def _handle_text(self, segment: dict) -> SegPayload:
        data = segment.get("data", {})
        return {"type": "text", "data": data.get("text", "")}

    def _handle_face(self, segment: dict) -> SegPayload | None:
        data = segment.get("data", {})
        face_id = str(data.get("id", ""))
        if face_id in QQ_FACE:
            return {"type": "text", "data": QQ_FACE[face_id]}
        logger.debug(f"未知表情 ID: {face_id}")
        return None

    async def _handle_image(self, segment: dict) -> SegPayload:
        data = segment.get("data", {})
        if not isinstance(data, dict):
            return {"type": "text", "data": "[无法解析的图片]"}

        image_url = data.get("url", "")
        if not isinstance(image_url, str) or not image_url:
            logger.warning("图片消息缺少 URL")
            return {"type": "text", "data": "[图片地址缺失]"}

        # 解析 sub_type
        raw_sub_type = data.get("sub_type")
        if raw_sub_type is None:
            image_sub_type = 1
        elif isinstance(raw_sub_type, bool):
            return {"type": "text", "data": "[无法解析的图片]"}
        elif isinstance(raw_sub_type, int):
            image_sub_type = raw_sub_type
        elif isinstance(raw_sub_type, str):
            try:
                image_sub_type = int(raw_sub_type.strip(), 10)
            except ValueError:
                return {"type": "text", "data": "[无法解析的图片]"}
        else:
            return {"type": "text", "data": "[无法解析的图片]"}

        if image_sub_type not in {0, 1, 2, 3, 4, 5, 6, 7, 9}:
            return {"type": "text", "data": "[无法解析的图片]"}

        try:
            async with asyncio.timeout(25):
                image_base64 = await download_image_base64(image_url)
        except TimeoutError:
            logger.error("图片下载超时")
            return {"type": "text", "data": "[图片处理超时]"}
        except Exception as exc:
            logger.error(f"图片处理失败: error_type={type(exc).__name__}")
            return {"type": "text", "data": "[图片下载失败]"}

        if image_sub_type == 0:
            return {"type": "image", "data": image_base64}
        return {"type": "emoji", "data": image_base64}

    async def _handle_at(self, segment: dict, raw_message: dict) -> SegPayload | None:
        data = segment.get("data", {})
        if not data:
            return None

        qq_id = data.get("qq")
        self_id = raw_message.get("self_id")
        group_id = raw_message.get("group_id")

        if str(self_id) == str(qq_id):
            # 被 @ 了
            self_info = await self._get_self_info()
            if self_info:
                return {"type": "at", "data": f"{self_info.get('nickname')}:{self_info.get('user_id')}"}
            return None
        else:
            if qq_id and group_id:
                member_info = await self._get_member_info(group_id, qq_id)
                if member_info:
                    return {"type": "at", "data": f"{member_info.get('nickname')}:{member_info.get('user_id')}"}
            return None

    async def _handle_reply(
        self, segment: dict, raw_message: dict, in_reply: bool
    ) -> SegPayload | None:
        if in_reply:
            return None

        data = segment.get("data", {})
        if not data:
            return None

        message_id = data.get("id")
        if not message_id:
            return None

        message_detail = await self._get_message_detail(message_id)
        if not message_detail:
            return {"type": "text", "data": "[无法获取被引用的消息]"}

        # 递归处理被引用消息
        reply_segments: list[SegPayload] = []
        for reply_seg in message_detail.get("message", []):
            if isinstance(reply_seg, dict):
                result = await self._handle_segment(reply_seg, raw_message, in_reply=True)
                if result:
                    reply_segments.append(result)

        sender_info = message_detail.get("sender", {})
        sender_nickname = sender_info.get("nickname") or "未知用户"
        sender_id = sender_info.get("user_id")

        prefix = f"[回复<{sender_nickname}({sender_id})>：" if sender_id else f"[回复<{sender_nickname}>："
        suffix = "]，说："

        brief_segments = [
            {"type": seg.get("type", "text"), "data": seg.get("data", "")} for seg in reply_segments
        ] or [{"type": "text", "data": "[无法获取被引用的消息]"}]

        return {
            "type": "seglist",
            "data": [{"type": "text", "data": prefix}, *brief_segments, {"type": "text", "data": suffix}],
        }

    async def _handle_record(self, segment: dict) -> SegPayload | None:
        data = segment.get("data", {})
        file = data.get("file", "")
        if not file:
            return None

        try:
            resp = await self._client.call("get_record", {"file": file, "out_format": "mp3"})
            record_data = resp.get("data", {})
            audio_base64 = record_data.get("base64", "")
            if not audio_base64:
                # 尝试从 URL 下载
                url = record_data.get("url") or record_data.get("file")
                if url and isinstance(url, str) and url.startswith("http"):
                    import httpx
                    async with httpx.AsyncClient(timeout=15) as client:
                        r = await client.get(url)
                        if r.status_code == 200:
                            audio_base64 = await get_task_manager().to_thread(base64_encode_bytes, r.content)
        except Exception as e:
            logger.error(f"语音消息处理失败: {e}")
            return None

        if not audio_base64:
            logger.warning("语音消息未获取到音频数据")
            return None

        return {"type": "voice", "data": audio_base64}

    async def _handle_video(self, segment: dict) -> SegPayload | None:
        config = self._config()
        if config and not config.features.enable_video_processing:
            return {"type": "text", "data": "[视频消息]"}

        data = segment.get("data", {})

        # 直接有 base64
        video_base64 = data.get("base64")
        if isinstance(video_base64, str) and video_base64:
            if video_base64.startswith("base64://"):
                video_base64 = video_base64[9:]
            return {
                "type": "video",
                "data": {
                    "base64": video_base64,
                    "filename": data.get("filename", "video.mp4"),
                },
            }

        # 从 URL 或本地路径获取
        video_url = data.get("url")
        file_path = data.get("filePath") or data.get("file_path")

        if file_path and Path(file_path).exists():
            video_bytes = await asyncio.to_thread(Path(file_path).read_bytes)
            video_base64 = await get_task_manager().to_thread(base64_encode_bytes, video_bytes)
            return {
                "type": "video",
                "data": {
                    "base64": video_base64,
                    "filename": Path(file_path).name,
                    "size_mb": len(video_bytes) / (1024 * 1024),
                },
            }
        elif video_url:
            try:
                import httpx
                timeout_val = config.features.video_download_timeout if config else 60
                max_size = (config.features.video_max_size_mb if config else 200) * 1024 * 1024
                async with httpx.AsyncClient(timeout=timeout_val, follow_redirects=True) as client:
                    r = await client.get(video_url)
                    if r.status_code == 200 and len(r.content) <= max_size:
                        video_base64 = await get_task_manager().to_thread(base64_encode_bytes, r.content)
                        return {
                            "type": "video",
                            "data": {
                                "base64": video_base64,
                                "filename": "video.mp4",
                                "size_mb": len(r.content) / (1024 * 1024),
                                "url": video_url,
                            },
                        }
            except Exception as e:
                logger.error(f"视频下载失败: {e}")

        return {"type": "text", "data": "[视频消息]"}

    def _handle_rps(self, segment: dict) -> SegPayload:
        data = segment.get("data", {})
        res = data.get("result", "")
        shape = {"1": "布", "2": "剪刀"}.get(res, "石头")
        return {"type": "text", "data": f"[发送了一个魔法猜拳表情，结果是：{shape}]"}

    def _handle_dice(self, segment: dict) -> SegPayload:
        data = segment.get("data", {})
        res = data.get("result", "")
        return {"type": "text", "data": f"[扔了一个骰子，点数是{res}]"}

    async def _handle_forward(self, segment: dict) -> SegPayload | None:
        """处理合并转发消息。"""
        data = segment.get("data", {})
        forward_id = data.get("id") if isinstance(data, dict) else None
        if not forward_id:
            return None

        try:
            resp = await self._client.call("get_forward_msg", {"id": forward_id})
            messages = resp.get("data", {}).get("messages", [])
        except Exception as e:
            logger.warning(f"获取转发消息失败: {e}")
            return None

        if not messages:
            return None

        parts = self._parse_forward_messages(messages, 0)
        if not parts:
            return None
        await self._resolve_forward_images(parts)
        return {
            "type": "seglist",
            "data": [{"type": "text", "data": "这是一条转发消息：\n"}, *parts],
        }

    def _parse_forward_messages(self, message_list: list, layer: int) -> list[SegPayload]:
        """递归解析每个转发消息段，扁平保留作者、文本和图片的顺序。"""
        seg_list: list[SegPayload] = []
        for sub_msg in message_list:
            if not isinstance(sub_msg, dict):
                continue
            sender_info = sub_msg.get("sender")
            nickname = sender_info.get("nickname") if isinstance(sender_info, dict) else None
            nickname_prefix = ("--" * layer) + f"【{nickname or 'QQ用户'}】:"

            parts: list[SegPayload] = []
            for segment in sub_msg.get("message") or []:
                if not isinstance(segment, dict):
                    continue
                data = segment.get("data")
                if not isinstance(data, dict):
                    continue
                match segment.get("type"):
                    case RealMessageType.text:
                        text = data.get("text")
                        if isinstance(text, str) and text:
                            parts.append({"type": "text", "data": text})
                    case RealMessageType.image:
                        img_type = "image" if str(data.get("sub_type", 0)) == "0" else "emoji"
                        parts.append({"type": img_type, "data": data.get("url") or ""})
                    case RealMessageType.forward:
                        contents = data.get("content")
                        nested: list[SegPayload] = []
                        if layer < 3 and isinstance(contents, list):
                            nested = self._parse_forward_messages(contents, layer + 1)
                        if nested:
                            parts.append({"type": "text", "data": "\n"})
                            parts.extend(nested)
                        else:
                            parts.append({"type": "text", "data": "【转发消息】"})

            if parts:
                seg_list.append({"type": "text", "data": nickname_prefix})
                seg_list.extend(parts)
                seg_list.append({"type": "text", "data": "\n"})

        return seg_list

    async def _resolve_forward_images(self, parts: list[SegPayload]) -> None:
        """Download a bounded set of images concurrently and retain their positions."""
        candidates: list[tuple[int, str, str]] = []
        for index, segment in enumerate(parts):
            seg_type, url = segment["type"], segment["data"]
            if seg_type not in ("image", "emoji"):
                continue
            label = "图片" if seg_type == "image" else "表情包"
            if not isinstance(url, str) or not url.startswith(("http://", "https://")):
                parts[index] = {"type": "text", "data": f"[{label}不可用]"}
            elif len(candidates) >= self._FORWARD_IMAGE_LIMIT:
                parts[index] = {"type": "text", "data": f"[{label}超出读取数量]"}
            else:
                candidates.append((index, url, label))

        async def fetch(url: str) -> str | None:
            try:
                async with asyncio.timeout(25):
                    return await download_image_base64(url)
            except Exception as exc:
                logger.warning(f"转发图片未下载: error_type={type(exc).__name__}")
                return None

        images = await asyncio.gather(*(fetch(url) for _, url, _ in candidates))
        for (index, _, label), b64 in zip(candidates, images, strict=True):
            if b64:
                parts[index] = {"type": parts[index]["type"], "data": b64}
            else:
                parts[index] = {"type": "text", "data": f"[{label}不可用]"}

    def _handle_json(self, segment: dict) -> SegPayload | None:
        """处理 JSON 卡片消息。"""
        data = segment.get("data", {})
        json_str = data.get("data", "")
        if not json_str:
            return None

        try:
            nested = orjson.loads(json_str)
        except Exception:
            return None

        if not isinstance(nested, dict):
            return None

        # 小程序分享
        if "app" in nested and "com.tencent.miniapp" in str(nested.get("app", "")):
            meta = nested.get("meta", {})
            detail = meta.get("detail_1", {})
            if detail:
                parts = []
                if detail.get("title"):
                    parts.append(f"来源: {detail['title']}")
                if detail.get("desc"):
                    parts.append(f"标题: {detail['desc']}")
                qqdocurl = detail.get("qqdocurl", "")
                if qqdocurl:
                    parts.append(f"链接: {qqdocurl}")
                if parts:
                    return {
                        "type": "text",
                        "data": "这是一条小程序分享消息，可以根据来源，考虑使用对应解析工具\n" + "\n".join(parts),
                    }

        # 音乐分享
        if nested.get("view") == "music" and "com.tencent.music" in str(nested.get("app", "")):
            music = nested.get("meta", {}).get("music", {})
            if music:
                tag = music.get("tag", "未知来源")
                title = music.get("title", "未知歌曲")
                desc = music.get("desc", "未知艺术家")
                jump_url = music.get("jumpUrl", "")
                return {
                    "type": "text",
                    "data": f"这是一张来自【{tag}】的音乐分享卡片：\n歌曲: {title}\n艺术家: {desc}\n跳转链接: {jump_url}",
                }

        # 图文分享
        if nested.get("view") == "news" and "com.tencent.tuwen" in str(nested.get("app", "")):
            news = nested.get("meta", {}).get("news", {})
            if news:
                tag = news.get("tag", "")
                title = news.get("title", "")
                desc = news.get("desc", "")
                jump_url = news.get("jumpUrl", "")
                return {
                    "type": "text",
                    "data": f"这是一条来自【{tag}】的分享：\n标题: {title}\n描述: {desc}\n链接: {jump_url}",
                }

        return None

    async def _handle_file(self, segment: dict, raw_message: dict | None = None) -> SegPayload | None:
        """处理文件消息（含视频/音频文件智能识别）。"""
        data = segment.get("data", {})
        if not data:
            return None

        file_name = data.get("file")
        file_size = data.get("file_size")
        file_id = data.get("file_id")

        # 视频文件检测
        if self._is_video_file(file_name):
            config = self._config()
            if not config or config.features.enable_video_processing:
                video_result = await self._try_resolve_video_from_file_data(data, raw_message)
                if video_result:
                    return video_result

        # 音频文件检测
        if self._is_audio_file(file_name):
            audio_result = await self._try_resolve_audio_from_file_data(data, raw_message)
            if audio_result:
                return audio_result

        # 普通文件需要先物化为受控本地引用；正文不进入提示词或普通日志。
        materialized = await self._materialize_received_file(data, raw_message)
        if materialized is not None:
            return {"type": "file", "data": materialized}

        # 获取失败时保留稳定元数据，让上层知道收到过附件，而不是伪装成已下载。
        return {
            "type": "file",
            "data": {
                "name": file_name,
                "size": file_size,
                "id": file_id,
                "materialized": False,
            },
        }

    async def _materialize_received_file(
        self,
        data: dict[str, Any],
        raw_message: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        file_name = str(data.get("file") or data.get("name") or "file")
        file_id = str(data.get("file_id") or data.get("id") or "")
        declared_size = self._coerce_file_size(
            data.get("file_size")
            if data.get("file_size") is not None
            else data.get("size")
        )
        if declared_size is not None and declared_size > MAX_RECEIVED_FILE_BYTES:
            logger.warning(
                "NapCat 入站文件超过物化上限，保留元数据: "
                f"file_id={file_id or 'unknown'} size_bytes={declared_size}"
            )
            return None

        try:
            async with asyncio.timeout(self._FILE_DOWNLOAD_TIMEOUT_SECONDS):
                source = dict(data)
                file_bytes = await self._file_bytes_from_source(source)

                if file_bytes is None and file_id and self._client is not None:
                    resolved = await self._client.get_file(file_id=file_id)
                    if isinstance(resolved, dict):
                        source.update(resolved)
                        file_bytes = await self._file_bytes_from_source(source)

                if file_bytes is None and file_id and self._client is not None:
                    group_id = (raw_message or {}).get("group_id")
                    if group_id:
                        busid = self._coerce_file_size(data.get("busid")) or 0
                        resolved = await self._client.get_group_file_url(
                            int(group_id),
                            file_id,
                            busid,
                        )
                        if isinstance(resolved, dict):
                            source.update(resolved)
                            file_bytes = await self._file_bytes_from_source(source)

                if file_bytes is None:
                    return None
                if declared_size is not None and declared_size != len(file_bytes):
                    logger.warning(
                        "NapCat 入站文件声明大小与实际不一致，按实际内容保存: "
                        f"file_id={file_id or 'unknown'} declared={declared_size} "
                        f"actual={len(file_bytes)}"
                    )
                reference = await persist_received_file(
                    file_bytes,
                    filename=file_name,
                    platform="qq",
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "NapCat 入站文件物化失败，保留元数据: "
                f"file_id={file_id or 'unknown'} error_type={type(exc).__name__}"
            )
            return None

        return {
            "name": reference.filename,
            "size": reference.size_bytes,
            "id": file_id or None,
            "path": str(reference.path),
            "sha256": reference.sha256,
            "storage_key": reference.storage_key,
            "materialized": True,
        }

    async def _file_bytes_from_source(self, data: dict[str, Any]) -> bytes | None:
        encoded = self._extract_media_base64(data)
        if encoded:
            return self._decode_file_base64(encoded)

        local_path = self._extract_media_path(data)
        if local_path:
            path = Path(local_path)
            try:
                stat = await asyncio.to_thread(path.stat)
            except OSError:
                pass
            else:
                if path.is_file() and stat.st_size <= MAX_RECEIVED_FILE_BYTES:
                    return await asyncio.to_thread(path.read_bytes)

        url = self._extract_media_url(data)
        if not url:
            return None
        return await self._download_file_bytes(url)

    @staticmethod
    def _decode_file_base64(value: str) -> bytes:
        encoded = str(value or "").strip()
        if encoded.startswith("data:"):
            _, separator, encoded = encoded.partition(",")
            if not separator:
                raise ValueError("invalid data URL")
        if encoded.startswith("base64://"):
            encoded = encoded.removeprefix("base64://")
        elif encoded.startswith("base64|"):
            encoded = encoded.removeprefix("base64|")
        if len(encoded) > ((MAX_RECEIVED_FILE_BYTES + 2) // 3) * 4 + 4:
            raise ValueError("received file exceeds configured byte limit")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("invalid received file base64") from exc
        if len(raw) > MAX_RECEIVED_FILE_BYTES:
            raise ValueError("received file exceeds configured byte limit")
        return raw

    @staticmethod
    async def _download_file_bytes(url: str) -> bytes:
        import httpx

        chunks: list[bytes] = []
        total = 0
        async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                content_length = response.headers.get("content-length")
                if content_length and int(content_length) > MAX_RECEIVED_FILE_BYTES:
                    raise ValueError("received file exceeds configured byte limit")
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_RECEIVED_FILE_BYTES:
                        raise ValueError("received file exceeds configured byte limit")
                    chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _coerce_file_size(value: Any) -> int | None:
        if isinstance(value, bool) or value is None:
            return None
        try:
            size = int(value)
        except (TypeError, ValueError):
            return None
        return size if size >= 0 else None

    # ------------------------------------------------------------------
    # 文件类型辅助
    # ------------------------------------------------------------------

    @classmethod
    def _is_video_file(cls, file_name: Any) -> bool:
        if not isinstance(file_name, str) or not file_name:
            return False
        normalized = file_name.split("?", 1)[0].split("#", 1)[0].lower()
        return Path(normalized).suffix in cls._VIDEO_EXTENSIONS

    @classmethod
    def _is_audio_file(cls, file_name: Any) -> bool:
        if not isinstance(file_name, str) or not file_name:
            return False
        normalized = file_name.split("?", 1)[0].split("#", 1)[0].lower()
        return Path(normalized).suffix in cls._AUDIO_EXTENSIONS

    @staticmethod
    def _extract_media_url(data: dict) -> str | None:
        """从 file 段 data 中提取 URL。"""
        for key in ("url", "file_url", "download_url", "downloadUrl", "src"):
            val = data.get(key)
            if isinstance(val, str) and val.startswith(("http://", "https://")):
                return val
        return None

    @staticmethod
    def _extract_media_path(data: dict) -> str | None:
        """从 file 段 data 中提取本地路径。"""
        for key in ("filePath", "file_path", "path", "local_path", "localPath"):
            val = data.get(key)
            if isinstance(val, str) and val:
                if val.startswith("file://"):
                    return val[7:]
                return val
        return None

    @staticmethod
    def _extract_media_base64(data: dict) -> str | None:
        raw = data.get("base64")
        if isinstance(raw, str) and raw:
            if raw.startswith("base64://"):
                return raw[9:]
            return raw
        return None

    async def _try_resolve_video_from_file_data(
        self, data: dict, raw_message: dict | None
    ) -> SegPayload | None:
        """尝试从文件数据中解析视频。"""
        # 直接有 base64
        b64 = self._extract_media_base64(data)
        if b64:
            return {"type": "video", "data": {"base64": b64, "filename": data.get("file", "video.mp4")}}

        # 有本地路径
        path = self._extract_media_path(data)
        if path and Path(path).exists():
            video_bytes = await asyncio.to_thread(Path(path).read_bytes)
            b64 = await get_task_manager().to_thread(base64_encode_bytes, video_bytes)
            return {
                "type": "video",
                "data": {"base64": b64, "filename": Path(path).name, "size_mb": len(video_bytes) / (1024 * 1024)},
            }

        # 有 URL
        url = self._extract_media_url(data)
        if url:
            return await self._handle_video({"type": "video", "data": {"url": url}})

        return None

    async def _try_resolve_audio_from_file_data(
        self, data: dict, raw_message: dict | None
    ) -> SegPayload | None:
        """尝试从文件数据中解析音频。"""
        b64 = self._extract_media_base64(data)
        if b64:
            return {"type": "voice", "data": {"base64": b64, "filename": data.get("file", "audio.mp3")}}

        path = self._extract_media_path(data)
        if path and Path(path).exists():
            audio_bytes = await asyncio.to_thread(Path(path).read_bytes)
            b64 = await get_task_manager().to_thread(base64_encode_bytes, audio_bytes)
            return {"type": "voice", "data": {"base64": b64, "filename": Path(path).name}}

        url = self._extract_media_url(data)
        if url:
            try:
                import httpx

                async with httpx.AsyncClient(timeout=30) as client:
                    r = await client.get(url)
                    if r.status_code == 200:
                        b64 = await get_task_manager().to_thread(base64_encode_bytes, r.content)
                        return {"type": "voice", "data": {"base64": b64, "filename": data.get("file", "audio.mp3")}}
            except Exception as e:
                logger.warning(f"音频下载失败: {e}")

        return None

    # ------------------------------------------------------------------
    # 缓存辅助方法
    # ------------------------------------------------------------------

    async def _get_group_info(self, group_id: Any) -> dict | None:
        key = str(group_id)
        cached = await get_cached("group_info", key, GROUP_INFO_TTL)
        if cached:
            return cached
        try:
            data = await self._client.call_data("get_group_info", {"group_id": group_id})
            if data:
                await set_cached("group_info", key, data)
            return data
        except Exception:
            return None

    async def _get_member_info(self, group_id: Any, user_id: Any) -> dict | None:
        key = f"{group_id}_{user_id}"
        cached = await get_cached("member_info", key, MEMBER_INFO_TTL)
        if cached:
            return cached
        try:
            data = await self._client.call_data(
                "get_group_member_info", {"group_id": group_id, "user_id": user_id}
            )
            if data:
                await set_cached("member_info", key, data)
            return data
        except Exception:
            return None

    async def _get_self_info(self) -> dict | None:
        cached = await get_cached("self_info", "self", SELF_INFO_TTL)
        if cached:
            return cached
        try:
            data = await self._client.call_data("get_login_info")
            if data:
                await set_cached("self_info", "self", data)
            return data
        except Exception:
            return None

    async def _get_message_detail(self, message_id: Any) -> dict | None:
        try:
            return await self._client.call_data("get_msg", {"message_id": message_id})
        except Exception:
            return None
