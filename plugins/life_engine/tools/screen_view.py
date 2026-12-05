"""Request one frame from an explicitly shared Windows window."""

from __future__ import annotations

from typing import Any, ClassVar

from src.app.plugin_system.base import BaseTool

from ..service.registry import get_life_engine_service
from ..service.screen_share import ScreenShareError

SCREEN_TEST_STREAM_ID = "life_engine:screen_share:test"
SCREEN_TEST_PLATFORM = "elysium_screen_share"
SCREEN_TEST_SENDER = "life_engine_screen_share_test"


class ViewScreenTool(BaseTool):
    """Consume a live share through the main consciousness's visual input."""

    tool_name = "view_screen"
    tool_description = (
        "查看用户正在共享的窗口，按需读取当前一帧。你可以根据正在对话或回望的内容自主决定是否查看。"
        "函数无参数，仅可用于已授权的私聊或关联回望。只有实际看到接下来的一帧才可作答；"
        "不可用或共享已结束时，以工具状态为准。"
    )
    chatter_allow: ClassVar[list[str]] = ["life_chatter"]
    auto_reason_parameter: ClassVar[bool] = False

    @classmethod
    def to_schema(cls) -> dict[str, Any]:
        schema = super().to_schema()
        schema["function"]["name"] = cls.tool_name
        schema["function"]["parameters"]["additionalProperties"] = False
        return schema

    async def execute(self) -> tuple[bool, dict[str, Any]]:
        service = get_life_engine_service()
        broker = service.screen_share if service is not None else None
        if service is None or broker is None:
            return False, {"status": "unavailable"}
        if (
            not self._tool_call_id
            or getattr(self, "_life_source_instance_id", "") != "chat_global"
            or not await service.screen_view_allowed(
                self.get_current_stream_id(), self.trigger_message,
            )
        ):
            return False, {"status": "unavailable"}

        try:
            frame = await broker.capture()
        except ScreenShareError as exc:
            return False, {"status": exc.code}
        if (
            not await service.screen_view_allowed(
                self.get_current_stream_id(), self.trigger_message,
            )
            or not broker.is_current(frame)
        ):
            return False, {"status": "cancelled"}
        service.remember_screen_frame(self._tool_call_id, frame)
        return True, {
            "status": "frame_captured",
            "captured_at": frame.captured_at,
            "width": frame.width,
            "height": frame.height,
        }
