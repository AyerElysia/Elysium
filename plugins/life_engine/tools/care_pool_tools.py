"""Subject-facing tool for the current bounded care pool."""

from __future__ import annotations

from typing import Annotated, ClassVar, Literal

from src.app.plugin_system.base import BaseTool

from ..opportunity.tool_context import (
    _decision_occurrence,
    _service_actor,
    _source_instance,
    _source_occurrence,
)

CarePoolAction = Literal["list", "add", "update", "remove", "reintroduce", "keep"]


class LifeEngineCarePoolTool(BaseTool):
    """Read or explicitly change a recent care point."""

    tool_name = "nucleus_care_pool"
    tool_description = (
        "查看或整理你最近在意的小事。遇到你喜欢、在意、觉得有趣或以后可能想分享的东西，都可以用 add 记录。"
        "写下简短内容和它吸引你的地方，来源可选。"
        "浮现后还想继续在意，用 keep 提交条目 ID、浮现 ID 和理由。"
        "配置了每日时段时，保留条目会同其他候选一起参加后续随机抽选。"
        "沿用静默间隔时，保留会另安排一次浮现。"
        "想放下时，用 remove 提交条目 ID、当前版本和理由。"
        "池满后的新增会进入待选；心跳看到 capacity_review 时，请在已保留的条目"
        "和当前候选间明确选择一条，用同一个 remove 移出。"
        "用条目 ID 和版本更新内容或记录处理结果。"
        "旧条目仍有记录，可以按旧 ID 重新纳入。"
    )
    chatter_allow: ClassVar[list[str]] = ["life_engine_internal", "life_chatter"]

    async def execute(
        self,
        action: Annotated[CarePoolAction, "查看、新增、更新、移出、重新纳入或保留"],
        item_id: Annotated[str, "在意点 ID，新增时留空"] = "",
        content: Annotated[str | None, "简短内容，至多 512 UTF-8 字节"] = None,
        reason: Annotated[
            str | None, "你为何在意或决定放下，至多 512 UTF-8 字节"
        ] = None,
        source_ref: Annotated[str | None, "可选的原始来源引用，空字符串清除"] = None,
        result: Annotated[str | None, "你处理后留下的结果，至多 768 UTF-8 字节"] = None,
        expected_version: Annotated[int, "更新或移出时填正式条目或候选的当前版本"] = 0,
        emergence_id: Annotated[str, "保留时填本次浮现的 emergence_id"] = "",
    ) -> tuple[bool, dict[str, object]]:
        try:
            service, actor = _service_actor(self)
            pool = service._care_pool()
            if pool is None:
                raise RuntimeError("CarePoolUnavailable")
            if action == "list":
                return True, await pool.manage(actor=actor, action=action)
            provenance = {
                "actor": actor,
                "operation_id": _decision_occurrence(self),
                "source_occurrence_id": _source_occurrence(self),
                "source_instance_id": _source_instance(self, actor),
                "tool_call_id": str(getattr(self, "_tool_call_id", "") or ""),
            }
            # Historical tool calls may still carry the former action name.
            if action in {"keep", "renew"}:
                if content is not None or source_ref is not None or result is not None or expected_version:
                    raise ValueError("CarePoolKeepAcceptsEmergenceAndReason")
                return True, await pool.renew(
                    **provenance, item_id=item_id, emergence_id=emergence_id, reason=reason or "",
                )
            if emergence_id:
                raise ValueError("CarePoolEmergenceIdRequiresKeep")
            return True, await pool.manage(
                **provenance,
                action=action,
                item_id=item_id,
                content=content,
                reason=reason,
                source_ref=source_ref,
                result=result,
                expected_version=expected_version,
            )
        except (LookupError, OSError, TypeError, ValueError, RuntimeError) as exc:
            return False, {"authority_committed": False, "error": type(exc).__name__}


CARE_POOL_TOOLS = [LifeEngineCarePoolTool]
