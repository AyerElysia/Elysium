"""Delegate one bounded job from the authenticated heartbeat Session."""

from __future__ import annotations

from typing import Annotated, Any, ClassVar, Literal

from src.app.plugin_system.base import BaseTool

from ..opportunity.tool_context import _decision_occurrence, _service_actor, _source_occurrence
from .session_mailbox_tools import current_session_name


class _WorkerTool(BaseTool):
    chatter_allow: ClassVar[list[str]] = ["life_engine_internal"]
    auto_reason_parameter: ClassVar[bool] = False

    @classmethod
    def to_schema(cls) -> dict[str, Any]:
        schema = super().to_schema()
        function = schema["function"]
        function["name"] = cls.tool_name
        function["parameters"]["additionalProperties"] = False
        return schema

    def manager(self):
        if current_session_name(self) != "heartbeat":
            raise PermissionError("WorkerRequiresHeartbeat")
        service, actor = _service_actor(self)
        if actor != "chat_global":
            raise PermissionError("WorkerRequiresHeartbeat")
        if service.dsh_workers is None or not service._cfg().worker.enabled:
            raise RuntimeError("WorkerUnavailable")
        return service.dsh_workers

    def provenance(self) -> dict[str, str]:
        return {
            "operation_id": _decision_occurrence(self),
            "source_occurrence": _source_occurrence(self),
            "goal_occurrence": str(getattr(self, "_life_plan_goal_occurrence_id", "") or ""),
        }


class HeartbeatSubagentTool(_WorkerTool):
    tool_name = "subagent"
    tool_description = (
        "委派一项可独立验收的工作给新的 Worker。说明目标、材料和预期交付物。"
        "受理后可以结束本拍；完成或受阻时会唤醒你。有关联计划时可用 Goal 等待回执里的 run_id。"
    )

    async def execute(
        self,
        description: Annotated[str, "任务的简短说明"],
        prompt: Annotated[str, "给新 Worker 的完整任务简报，包括验收标准"],
        name: Annotated[str | None, "便于你辨认的名字"] = None,
        inputs: Annotated[list[str] | None, "本次授权的工作区文本相对路径或固定 subject-file 版本"] = None,
        access: Annotated[Literal["files", "web"], "files 只用文件，web 同时允许查公开网页"] = "files",
    ) -> tuple[bool, dict[str, Any]]:
        try:
            mgr = self.manager()
            return True, await mgr.start(
                **self.provenance(), description=description, prompt=prompt,
                name=name or "", inputs=inputs or [], access=access,
            )
        except (LookupError, OSError, RuntimeError, TypeError, ValueError) as exc:
            return False, _error(exc)


class HeartbeatSendMessageTool(_WorkerTool):
    tool_name = "send_message"
    tool_description = "按 agent 标识向原 Worker 补材料、追问或要求改稿。回执用于追踪本次工作。"

    async def execute(
        self,
        agent: Annotated[str, "派工回执或 list_agents 中的 agent 标识"],
        message: Annotated[str, "补充要求、反馈或具体问题"],
        inputs: Annotated[list[str] | None, "本轮新授权的工作区文本文件或固定版本"] = None,
    ) -> tuple[bool, dict[str, Any]]:
        try:
            mgr = self.manager()
            return True, await mgr.followup(
                **self.provenance(), agent=agent, message=message, inputs=inputs or [],
            )
        except (LookupError, OSError, RuntimeError, TypeError, ValueError) as exc:
            return False, _error(exc)


class HeartbeatListAgentsTool(_WorkerTool):
    tool_name = "list_agents"
    tool_description = "找回潜意识委派的 Worker，查询执行状态、稳定标识及最近的交付材料。"

    async def execute(self) -> tuple[bool, dict[str, Any]]:
        try:
            return True, await self.manager().list_agents()
        except (LookupError, OSError, RuntimeError, TypeError, ValueError) as exc:
            return False, _error(exc)


def _error(exc: Exception) -> dict[str, str]:
    # Infrastructure exceptions may carry private paths or provider details.
    message = str(exc)
    code = message if message.isascii() and message.isidentifier() else type(exc).__name__
    return {"error": code}


WORKER_TOOLS = (HeartbeatSubagentTool, HeartbeatSendMessageTool, HeartbeatListAgentsTool)
WORKER_TOOL_NAMES = tuple(tool.tool_name for tool in WORKER_TOOLS)
