"""Appointment commands for the main consciousness and Heartbeat Sessions."""

from __future__ import annotations

from typing import Annotated, Any, ClassVar, Literal

from src.app.plugin_system.base import BaseTool

from ..service.chat_events import build_chat_message_event
from ..service.event_bus import LifeEvent
from .appointments import AppointmentRejected, AppointmentStore
from .tool_context import _decision_occurrence, _service_actor, _source_occurrence

AppointmentOperation = Literal["create", "list", "update", "cancel"]
AppointmentTarget = Literal["chatter", "heartbeat", ""]
AppointmentRepeat = Literal["once", "daily", ""]


def _chat_source_stream(event: LifeEvent | None) -> str:
    if (
        event is not None
        and event.occurrence_id.startswith("chat:")
        and event.event_type == "chat.message.received"
        and event.channel == "chat"
        and event.source_instance_id == "chat_global"
    ):
        return event.stream_id
    return ""


class LifeEngineAppointmentTool(BaseTool):
    """Read, create, edit, and cancel the subject's durable appointments."""

    tool_name = "nucleus_appointment"
    tool_description = (
        "管理爱莉自己的定时预约。create 填写内容、原因、目标及计划时间，可另写标题；"
        "一次性填写含时区偏移的 due_at，每日填写 daily_time（HH:MM）。"
        "list 查询预约及当前版本，update 修改明确提供的字段，cancel 取消。"
        "update/cancel 都需要 appointment_id 和 expected_revision。"
        "目标是主意识 chatter 或心跳 heartbeat。心跳为主意识建立新聊天绑定时，"
        "必须给出一条真实入站消息的原始 source_occurrence_id。"
        "到期会交给指定 Session 处理。"
    )
    chatter_allow: ClassVar[list[str]] = ["life_engine_internal", "life_chatter"]

    async def execute(
        self,
        operation: Annotated[AppointmentOperation, "create / list / update / cancel"],
        appointment_id: Annotated[str, "已有预约 ID，list 可用它查看完整内容"] = "",
        expected_revision: Annotated[int, "编辑或取消前 list 返回的当前版本"] = 0,
        title: Annotated[str, "简短预约标题"] = "",
        content: Annotated[str, "到期要带给目标 Session 的完整事项"] = "",
        reason: Annotated[str, "为什么要预约这件事"] = "",
        target: Annotated[AppointmentTarget, "chatter 主意识或 heartbeat 心跳"] = "",
        target_stream_id: Annotated[str, "可选校验的原有聊天范围，必须与证据一致"] = "",
        recurrence: Annotated[AppointmentRepeat, "once 一次性或 daily 每日"] = "",
        due_at: Annotated[
            str, "含时区偏移的 ISO 8601，例如 2026-11-23T09:00:00+08:00"
        ] = "",
        daily_time: Annotated[str, "每日当地时钟时间，HH:MM"] = "",
        timezone: Annotated[str, "IANA 时区，省略则使用预约原时区或系统设置"] = "",
        source_occurrence_id: Annotated[str, "如 chat:… 的真实入站原始事件 ID"] = "",
        offset: Annotated[int, "list 分页起始位置"] = 0,
    ) -> tuple[bool, dict[str, Any]]:
        try:
            service, actor = _service_actor(self)
            store = service._appointment_store
            if actor != "chat_global" or not isinstance(store, AppointmentStore):
                raise AppointmentRejected("当前会话的预约存储不可用。")
            if operation == "list":
                return True, await store.list(
                    appointment_id=appointment_id, offset=offset
                )

            via = (
                "heartbeat"
                if getattr(self, "_runtime_task_name", "") == "core"
                else "chatter"
            )
            bound_stream = str(self.get_current_stream_id() or "").strip()
            if via == "heartbeat" or bound_stream == "chat_global":
                bound_stream = ""
            source, source_stream = await self._resolve_chat_source(
                service,
                bound_stream,
                source_occurrence_id.strip(),
            )
            target_stream = source_stream or bound_stream
            if target_stream_id and target_stream_id != target_stream:
                raise AppointmentRejected("指定聊天范围与当前会话或原始事件不一致。")
            if (
                operation == "update"
                and not target_stream_id
                and not source_occurrence_id
            ):
                # Ordinary edits keep the stored target binding.
                target_stream = bound_stream if target == "chatter" else ""
            settings = {
                key: value
                for key, value in {
                    "title": title,
                    "content": content,
                    "reason": reason,
                    "target": target,
                    "recurrence": recurrence,
                    "due_at": due_at,
                    "daily_time": daily_time,
                    "timezone": timezone,
                }.items()
                if value != ""
            }
            if operation == "create" and "timezone" not in settings:
                settings["timezone"] = service._cfg().opportunity.appointment_timezone
            result = await store.command(
                operation,
                decision_id=_decision_occurrence(self),
                actor=actor,
                via=via,
                source_occurrence_id=source,
                stream_id=target_stream,
                appointment_id=appointment_id,
                expected_revision=expected_revision,
                fields=settings,
            )
            return True, result
        except AppointmentRejected as exc:
            return False, {"error": str(exc)}
        except (
            AttributeError,
            PermissionError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as exc:
            return False, {"error": type(exc).__name__}

    async def _resolve_chat_source(
        self,
        service: Any,
        bound_stream: str,
        provided: str,
    ) -> tuple[str, str]:
        fallback = _source_occurrence(self)
        source = provided or (fallback if fallback.startswith("chat:") else "")
        if not source and bound_stream:
            trigger = self.trigger_message
            if getattr(trigger, "message_id", "") and getattr(trigger, "stream_id", ""):
                source = build_chat_message_event(
                    trigger, direction="received"
                ).occurrence_id
        if source:
            event = await service._get_life_event_store().get_by_occurrence_id(source)
            stream = _chat_source_stream(event)
            if stream and (not bound_stream or bound_stream == stream):
                return source, stream
            if provided:
                raise AppointmentRejected("找不到与当前聊天范围匹配的真实入站来源。")
        return fallback, ""
