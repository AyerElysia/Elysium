"""Tools for explicit plan management and one active heartbeat Goal."""

from __future__ import annotations

from typing import Annotated, Any, ClassVar, Literal

from src.app.plugin_system.base import BaseTool

from ..opportunity.tool_context import (
    _decision_occurrence,
    _service_actor,
    _source_instance,
    _source_occurrence,
)
from ..service.plan_pool import PlanRejected
from .session_mailbox_tools import current_session_name

PlanAction = Literal["create", "list", "get", "update", "cancel"]
GoalAction = Literal["checkpoint", "wait", "finish"]
GoalOutcome = Literal["completed", "failed"]


def _plan_service(tool: BaseTool) -> tuple[Any, str, str]:
    service, actor = _service_actor(tool)
    if actor != "chat_global":
        raise PermissionError("PlanActorNotAuthorized")
    pool = getattr(service, "_plan_pool", None)
    if pool is None:
        raise RuntimeError("PlanPoolUnavailable")
    return pool, actor, current_session_name(tool)


def _provenance(tool: BaseTool, actor: str, surface: str) -> dict[str, str]:
    return {
        "actor": actor,
        "surface": surface,
        "operation_id": _decision_occurrence(tool),
        "source_occurrence_id": _source_occurrence(tool),
        "source_instance_id": _source_instance(tool, actor),
    }


class LifePlanPoolTool(BaseTool):
    """Manage explicitly chosen plans from either authorized Session."""

    tool_name = "nucleus_plan_pool"
    tool_description = (
        "查看或管理计划池。你已明确决定继续做一件事时，用 create 写标题、"
        "内容、理由、下一步 next_action 和怎样算完成 done_when，可选填带时区的 not_before。"
        "list 查看当前计划，get 按 ID 查看进度或已结束的报告；update 或 cancel 需要当前版本和理由。"
        "心跳到时只接手一个 Goal。想了解兴趣或记下一件小事时，可继续使用在意点。"
    )
    chatter_allow: ClassVar[list[str]] = ["life_engine_internal", "life_chatter"]

    async def execute(
        self,
        action: Annotated[PlanAction, "新建、列表、查看、更新或取消计划"],
        plan_id: Annotated[str, "查看、更新或取消计划的 ID"] = "",
        expected_version: Annotated[int, "更新或取消需要当前版本"] = 0,
        title: Annotated[str | None, "计划标题，新增时必填，至多 256 UTF-8 字节"] = None,
        content: Annotated[str | None, "计划内容、范围和来源，至多 1536 UTF-8 字节"] = None,
        reason: Annotated[str, "为什么创建、更新或取消，至多 768 UTF-8 字节"] = "",
        next_action: Annotated[str | None, "下一步具体动作，新增时必填，至多 768 UTF-8 字节"] = None,
        done_when: Annotated[str | None, "怎样算完成，新增时必填，至多 768 UTF-8 字节"] = None,
        not_before: Annotated[str | None, "最早开始时间，写带时区偏移的 ISO 8601"] = None,
        offset: Annotated[int, "list 分页起始位置"] = 0,
    ) -> tuple[bool, dict[str, Any]]:
        try:
            pool, actor, surface = _plan_service(self)
            if action == "list":
                return True, await pool.list(offset=offset)
            if action == "get":
                return True, await pool.get(plan_id)
            return True, await pool.command(
                **_provenance(self, actor, surface),
                action=action,
                plan_id=plan_id,
                expected_version=expected_version,
                title=title,
                content=content,
                reason=reason,
                next_action=next_action,
                done_when=done_when,
                not_before=not_before,
            )
        except (LookupError, OSError, TypeError, ValueError, RuntimeError) as error:
            return False, {
                "authority_committed": False,
                "error": type(error).__name__,
                "code": str(error) if isinstance(error, PlanRejected) else type(error).__name__,
            }


class LifeGoalTool(BaseTool):
    """Record progress, a pause or a terminal report for the delivered Goal."""

    tool_name = "nucleus_goal"
    tool_description = (
        "处理心跳当前收到的一个 Goal。读取该计划 ID 和版本后，用 checkpoint 保存实际进展，"
        "可以同时更新 next_action。需要稍后继续，用 wait 保存进展并可设置 resume_at，"
        "期间其他计划可以运行。决定结束时，用 finish 写 completed 或 failed 并提供报告，"
        "报告会进入主意识的内部信箱。每次提交都说明理由。"
    )
    chatter_allow: ClassVar[list[str]] = ["life_engine_internal"]

    async def execute(
        self,
        action: Annotated[GoalAction, "保存进展、等待或明确结束当前 Goal"],
        plan_id: Annotated[str, "活跃 Goal 的计划 ID"],
        expected_version: Annotated[int, "最近一次读取或工具结果中的计划版本"],
        reason: Annotated[str, "你的决定理由，至多 768 UTF-8 字节"],
        checkpoint: Annotated[str | None, "已完成的步骤和精确来源，至多 768 UTF-8 字节"] = None,
        next_action: Annotated[str | None, "接下来可继续做的具体动作"] = None,
        resume_at: Annotated[str | None, "wait 的恢复时刻，写带时区偏移的 ISO 8601"] = None,
        outcome: Annotated[GoalOutcome | None, "finish 明确选择完成或失败"] = None,
        report: Annotated[str | None, "finish 发给主意识的内部报告，至多 3000 UTF-8 字节"] = None,
        worker_run_id: Annotated[str | None, "wait 时可填派工回执中的 run_id，结果返回后继续该计划"] = None,
    ) -> tuple[bool, dict[str, Any]]:
        try:
            pool, actor, surface = _plan_service(self)
            goal_occurrence = str(getattr(self, "_life_plan_goal_occurrence_id", "") or "")
            if surface != "heartbeat" or not goal_occurrence:
                raise PermissionError("PlanGoalRequiresActiveHeartbeatWork")
            return True, await pool.command(
                **_provenance(self, actor, surface),
                action=action,
                plan_id=plan_id,
                expected_version=expected_version,
                goal_occurrence_id=goal_occurrence,
                reason=reason,
                checkpoint=checkpoint,
                next_action=next_action,
                resume_at=resume_at,
                outcome=outcome,
                report=report,
                **({"worker_run_id": worker_run_id} if worker_run_id else {}),
            )
        except (LookupError, OSError, TypeError, ValueError, RuntimeError) as error:
            return False, {
                "authority_committed": False,
                "error": type(error).__name__,
                "code": str(error) if isinstance(error, PlanRejected) else type(error).__name__,
            }
