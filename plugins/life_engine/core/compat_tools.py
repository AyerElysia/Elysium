"""life_engine 对话兼容工具层。

把默认聊天器/思考插件里的常用工具适配到 life_chatter，
让同一主体的不同运行模式可以直接复用这些能力。
"""

from __future__ import annotations

from typing import Annotated

from src.app.plugin_system.api.log_api import get_logger
from src.app.plugin_system.base import BaseAction, BaseTool
from src.core.managers import get_plugin_manager

logger = get_logger("life_engine.compat_tools")


class LifeReportStateAction(BaseAction):
    """场景意识提交有来源的世界状态观察。"""

    action_name = "report_state"
    action_description = (
        "向潜意识的世界模型报告当前场景或关系状态变化。"
        "成功后写入不可变生命事件和 World assertion；它不会修改主体文档 MEMORY.md。"
        "当你完成一轮重要互动、观察到关系变化、或场景状态发生转变时使用。"
        "SOUL.md、USER.md、MEMORY.md 是固定提示词文件，改它们用普通文件工具即可。"
        "这不是给用户发消息，是向自己的内在世界更新一条有来源的观察。"
    )

    chatter_allow: list[str] = ["life_chatter"]
    primary_action: bool = False

    async def execute(
        self,
        report: Annotated[str, "状态变化的描述（必填）。例如：'小星星的胃线已闭合，不再追问'。"],
        kind: Annotated[
            str,
            "由你自由描述的观察领域；它只作为来源标签，不会触发代码分类或自动裁决。",
        ] = "",
        entity_id: Annotated[str, "关联的实体 ID（如人物），可留空。"] = "",
        thread_id: Annotated[str, "关联的话题 ID（如要闭合某个话题），可留空。"] = "",
        scene_id: Annotated[
            str,
            "当前场景 ID。通常留空，由可信运行时上下文自动注入。",
        ] = "",
    ) -> tuple[bool, str]:
        report_text = str(report or "").strip()
        if not report_text:
            return False, "report 不能为空"

        life_plugin = get_plugin_manager().get_plugin("life_engine")
        if life_plugin is None:
            return False, "life_engine 未加载"

        service = getattr(life_plugin, "service", None)
        if service is None or not hasattr(service, "report_world_observation"):
            return False, "life_engine 服务不可用"

        try:
            trusted_stream_id = str(
                getattr(getattr(self, "chat_stream", None), "stream_id", "")
                or ""
            ).strip()
            instance_id = service.resolve_consciousness_instance(
                trusted_stream_id
            )
            explicit_subject = str(
                entity_id or thread_id or scene_id or trusted_stream_id or ""
            ).strip()
            subject = explicit_subject or f"consciousness:{instance_id}"
            receipt = await service.report_world_observation(
                report_text,
                source_instance_id=instance_id,
                subject=subject,
                predicate="state_report",
                domain=str(kind or "").strip(),
                stream_id=trusted_stream_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"报告状态失败: {exc}")
            return False, f"报告状态失败: {exc}"

        return True, (
            "观察已写入不可变生命事件和 World assertion；"
            "这不是 MEMORY.md 主体文档提交"
            f"（assertion_id={receipt['assertion_id']}, "
            f"source_instance_id={receipt['source_instance_id']}）。"
        )


class LifeInnerQueryTool(BaseTool):
    """场景意识查询已有的结构化世界状态。"""

    tool_name = "inner_query"
    tool_description = (
        "向自己的内在世界查询已知事实。"
        "当你不确定某个人、某个话题、某个承诺的当前状态时使用。"
        "它会从潜意识的结构化世界模型中检索，比翻聊天记录更快。"
        "返回的是你自己已经知道的东西，不是新信息。"
    )
    chatter_allow: list[str] = ["life_chatter"]

    async def execute(
        self,
        query: Annotated[str, "想查询的内容（必填）。例如：'小星星的身体状况'、'我和妹妹的关系'、'当前未闭合的话题'。"],
    ) -> tuple[bool, str]:
        query_text = str(query or "").strip()
        if not query_text:
            return False, "query 不能为空"

        life_plugin = get_plugin_manager().get_plugin("life_engine")
        if life_plugin is None:
            return False, "life_engine 未加载"

        service = getattr(life_plugin, "service", None)
        if service is None or not hasattr(service, "query_world"):
            return False, "life_engine 服务不可用"

        try:
            trusted_stream_id = str(
                getattr(getattr(self, "chat_stream", None), "stream_id", "")
                or ""
            ).strip()
            instance_id = service.resolve_consciousness_instance(
                trusted_stream_id
            )
            return True, await service.query_world(instance_id, query_text)
        except Exception as exc:  # noqa: BLE001
            return False, f"查询内在世界失败: {exc}"
