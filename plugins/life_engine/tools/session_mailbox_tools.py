"""Model tool for the current Session's internal mail."""

from __future__ import annotations

from typing import Annotated, ClassVar, Literal

from src.app.plugin_system.base import BaseTool

from ..core.context_stewardship import CHATTER_RUNTIME_KEY, HEARTBEAT_RUNTIME_KEY
from ..opportunity.tool_context import _decision_occurrence, _service_actor, _source_occurrence
from ..service.session_mailbox import SessionName, session_mail_view

SessionMailAction = Literal["send", "list", "read"]


def current_session_name(tool: BaseTool) -> SessionName:
    """Read trusted tool execution provenance, inaccessible to model arguments."""

    runtime = str(getattr(tool, "_context_runtime_key", "") or "")
    if (
        runtime == HEARTBEAT_RUNTIME_KEY
        and tool.get_current_stream_id() == "chat_global"
    ):
        return "heartbeat"
    if runtime in ("", CHATTER_RUNTIME_KEY) and tool.trigger_message is not None:
        return "chatter"
    raise PermissionError("SessionMailExecutionSurfaceRequired")


class LifeEngineSessionMessageTool(BaseTool):
    """Send or inspect mail at one of the subject's registered Sessions."""

    tool_name = "nucleus_session_message"
    tool_description = (
        "向另一个内部 Session 留言，或查看当前 Session 的收件箱。"
        "chatter 是全域主意识，heartbeat 是心跳。邮件不会通过 QQ 或飞书发送；"
        "可用收到的 message_id 回信。list 显示邮件索引，read 显示正文。"
    )
    auto_reason_parameter: ClassVar[bool] = False
    chatter_allow: ClassVar[list[str]] = ["life_chatter", "life_engine_internal"]

    async def execute(
        self,
        action: Annotated[SessionMailAction, "send、list 或 read"],
        recipient: Annotated[SessionName | None, "send 时填写另一个 Session"] = None,
        content: Annotated[str, "send 时填写正文，最多 4096 UTF-8 字节"] = "",
        message_id: Annotated[str, "read 时填写本收件箱的邮件 ID"] = "",
        reply_to: Annotated[str, "回信时可填写本收件箱的邮件 ID"] = "",
        correlation_id: Annotated[str, "可选稳定关联标识"] = "",
        after_position: Annotated[int, "list 时使用的上页 next_after_position"] = 0,
        limit: Annotated[int, "list 时返回条数，1 至 32"] = 16,
    ) -> tuple[bool, dict[str, object]]:
        try:
            service, actor = _service_actor(self)
            if actor != "chat_global":
                raise PermissionError("SessionMailActorRequired")
            session = current_session_name(self)
            mailbox = service.session_mailbox
            if mailbox is None:
                raise RuntimeError("SessionMailUnavailable")
            if action == "send":
                if recipient is None:
                    raise ValueError("SessionMailRecipientRequired")
                event = await mailbox.send(
                    operation_id=_decision_occurrence(self),
                    sender=session,
                    recipient=recipient,
                    content=content,
                    source_occurrence_id=_source_occurrence(self),
                    reply_to=reply_to,
                    correlation_id=correlation_id,
                )
                return True, {
                    **session_mail_view(event, include_content=False),
                    "accepted": True,
                }
            if action == "read":
                event = await mailbox.read(session, message_id)
                return True, session_mail_view(event)
            if action == "list":
                events = await mailbox.list(
                    session,
                    after_position=after_position,
                    limit=limit,
                )
                return True, {
                    "session": session,
                    "messages": [
                        session_mail_view(event, include_content=False)
                        for event in events
                    ],
                    "next_after_position": events[-1].sequence if events else None,
                }
            raise ValueError("SessionMailActionUnknown")
        except (LookupError, OSError, RuntimeError, TypeError, ValueError) as exc:
            return False, {"error": type(exc).__name__}


SESSION_MAILBOX_TOOLS = [LifeEngineSessionMessageTool]
