"""Subject-facing tool for the current bounded care pool."""

from __future__ import annotations

from typing import Annotated, ClassVar, Literal

from src.app.plugin_system.base import BaseTool

from ..opportunity.tools import (
    _decision_occurrence,
    _service_actor,
    _source_instance,
    _source_occurrence,
)

CarePoolAction = Literal["list", "add", "update", "remove", "reintroduce"]


class LifeEngineCarePoolTool(BaseTool):
    """Read or explicitly change a recent care point."""

    tool_name = "nucleus_care_pool"
    tool_description = (
        "查看或整理你最近在意的小事。新增时写简短内容和在意的原因，来源可选。"
        "用条目 ID 和版本更新内容或记录处理结果，也可以主动移出。"
        "旧条目仍有记录，可以按旧 ID 重新纳入。"
    )
    chatter_allow: ClassVar[list[str]] = ["life_engine_internal", "life_chatter"]

    async def execute(
        self,
        action: Annotated[CarePoolAction, "查看、新增、更新、移出或重新纳入"],
        item_id: Annotated[str, "在意点 ID，新增时留空"] = "",
        content: Annotated[str | None, "简短内容，至多 512 UTF-8 字节"] = None,
        reason: Annotated[
            str | None, "你为何在意或决定放下，至多 512 UTF-8 字节"
        ] = None,
        source_ref: Annotated[str | None, "可选的原始来源引用，空字符串清除"] = None,
        result: Annotated[str | None, "你处理后留下的结果，至多 768 UTF-8 字节"] = None,
        expected_version: Annotated[int, "更新或移出时填该条目当前版本"] = 0,
    ) -> tuple[bool, dict[str, object]]:
        try:
            service, actor = _service_actor(self)
            pool = service._care_pool()
            if pool is None:
                raise RuntimeError("CarePoolUnavailable")
            if action == "list":
                return True, await pool.manage(actor=actor, action=action)
            return True, await pool.manage(
                actor=actor,
                operation_id=_decision_occurrence(self),
                source_occurrence_id=_source_occurrence(self),
                source_instance_id=_source_instance(self, actor),
                tool_call_id=str(getattr(self, "_tool_call_id", "") or ""),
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
