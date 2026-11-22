"""life_engine 插件入口。"""

from __future__ import annotations

from src.app.plugin_system.base import BasePlugin, register_plugin
from src.kernel.logger import get_logger

from ..agents import register_builtin_agents
from ..agents.mission_tool import MISSION_TOOLS
from ..learning.learn_tool import LEARN_TOOLS
from ..learning.tools import LEARNING_TOOLS
from ..memory.boundary_tools import MEMORY_BOUNDARY_TOOLS
from ..memory.continuity_tools import CONTINUITY_REVIEW_TOOLS
from ..memory.tools import MEMORY_TOOLS
from ..proactive.tools import PROACTIVE_TOOLS
from ..opportunity.tools import OPPORTUNITY_TOOLS
from ..service import LifeEngineService
from ..service.audit import (
    get_life_log_file,
    log_lifecycle,
    setup_life_audit_logger,
    teardown_life_audit_logger,
)
from ..service.command_handler import LifeEngineCommandHandler
from ..service.event_handler import LifeEngineMessageCollectorHandler
from ..tools import ALL_TOOLS
from ..tools.event_grep_tools import EVENT_GREP_TOOLS
from ..tools.grep_tools import GREP_TOOLS
from ..tools.schedule_tools import SCHEDULE_TOOLS
from ..tools.skill_tools import SKILL_TOOLS
from ..tools.todo_tools import TODO_TOOLS
from ..tools.web_tools import WEB_TOOLS
from .compat_tools import (
    LifeInnerDialogueTool,
    LifeInnerQueryTool,
    LifeRecordInnerMonologueAction,
    LifeReportStateAction,
)
from .config import LifeEngineConfig

logger = get_logger("life_engine", display="life_engine")


@register_plugin
class LifeEnginePlugin(BasePlugin):
    """生命中枢插件。

    提供同一主体的内外运行模式切换能力，使用统一的事件流模型处理
    消息、心跳、工具调用等交互，保持时间连续性。

    特性：
    - 统一事件流：所有交互都是事件，按时间顺序展示
    - 文件系统操作：提供限定在 workspace 内的文件操作工具
    - Grep 搜索：在私人文件系统中搜索内容
    - TODO 系统：为数字生命设计的生活愿望系统
    - 生命记忆系统：可追溯经历、见证、检索与主体决定的长期记忆治理
    - 子代理系统：启动独立代理处理复杂任务
    - 可配置可见事件数：通过 context_history_max_events 控制
    """

    plugin_name: str = "life_engine"
    plugin_description: str = "生命中枢，维护并行心跳与统一事件流上下文"
    plugin_version: str = "3.4.0"

    configs: list[type] = [LifeEngineConfig]
    dependent_components: list[str] = []

    def __init__(self, config: LifeEngineConfig | None = None) -> None:
        super().__init__(config)
        from src.core.config import get_core_config

        try:
            self.global_storage_config = get_core_config()
        except RuntimeError:
            # Component discovery is also used by isolated contract tests before
            # Core startup. Keep the missing value explicit: constructing the
            # real service from this plugin still fails closed rather than
            # guessing a storage backend.
            self.global_storage_config = None
        self._service: LifeEngineService | None = None
        self._agent_coordinator_shutdown = False

    @property
    def service(self) -> LifeEngineService:
        """获取插件内部服务实例。"""
        if self._service is None:
            self._service = LifeEngineService(self)
        return self._service

    def get_components(self) -> list[type]:
        """返回插件提供的组件。"""
        from ..monitor.router import MessageTimelineRouter
        from ..opportunity.appointment_tool import LifeEngineAppointmentTool
        from ..tools.care_pool_tools import LifeEngineCarePoolTool

        components: list[type] = [
            LifeEngineService,
            LifeEngineMessageCollectorHandler,
            LifeEngineCommandHandler,
            MessageTimelineRouter,
            LifeReportStateAction,
            LifeInnerQueryTool,
            *ALL_TOOLS,
            *TODO_TOOLS,
            *MEMORY_TOOLS,
            *MEMORY_BOUNDARY_TOOLS,
            *CONTINUITY_REVIEW_TOOLS,
            *GREP_TOOLS,
            *WEB_TOOLS,
            *SCHEDULE_TOOLS,
            *SKILL_TOOLS,
            *EVENT_GREP_TOOLS,
            *LEARNING_TOOLS,
            *LEARN_TOOLS,
            *PROACTIVE_TOOLS,
            *OPPORTUNITY_TOOLS,
            LifeEngineAppointmentTool,
            LifeEngineCarePoolTool,
            *MISSION_TOOLS,
        ]

        # 启用 LifeChatter 时注册对话器及其专用 Action / Tool
        if isinstance(self.config, LifeEngineConfig) and getattr(
            getattr(self.config, "chatter", None), "enabled", False
        ):
            from .chatter import (
                LifeChatter,
                LifePassAndWaitAction,
                LifeRecognizeVoiceTool,
                LifeSaveMediaTool,
                LifeSendFileAction,
                LifeSendImageAction,
                LifeSendTextAction,
                LifeSendVoiceAction,
            )
            from .context_stewardship import (
                LifeAuthorSelfContinuityCheckpointAction,
                LifeReadContextGroupTool,
            )

            components.extend(
                [
                    LifeChatter,
                    LifeSendTextAction,
                    LifeSendFileAction,
                    LifeSendImageAction,
                    LifeSendVoiceAction,
                    LifePassAndWaitAction,
                    LifeAuthorSelfContinuityCheckpointAction,
                    LifeReadContextGroupTool,
                    LifeRecognizeVoiceTool,
                    LifeSaveMediaTool,
                    LifeRecordInnerMonologueAction,
                    LifeInnerDialogueTool,
                ]
            )

        return components

    async def on_plugin_loaded(self) -> None:
        """插件加载后启动心跳。"""
        self._agent_coordinator_shutdown = False
        try:
            register_builtin_agents()
        except RuntimeError as exc:
            if "already registered" not in str(exc):
                raise
        setup_life_audit_logger()
        if (
            isinstance(self.config, LifeEngineConfig)
            and not self.config.settings.enabled
        ):
            logger.info("life_engine 已禁用，未启动")
            log_lifecycle(
                "disabled",
                enabled=False,
                model_task_name=self.config.model.task_name,
                log_file_path=str(get_life_log_file()),
            )
            await self.service.clear_runtime_context()
            return

        await self.service.start()

    async def on_plugin_unloaded(self) -> None:
        """插件卸载前停止心跳和后台子代理。"""
        self._agent_coordinator_shutdown = True
        await self._shutdown_agent_coordinator()
        if self._service is not None:
            await self._service.stop()
        try:
            from .chatter import LifeChatter

            LifeChatter.reset_global_runtime()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"重置 chatter 全局运行时失败: {exc}")
        log_lifecycle(
            "unloaded",
            log_file_path=str(get_life_log_file()),
        )
        teardown_life_audit_logger()

    async def _shutdown_agent_coordinator(self) -> None:
        """取消本插件创建的后台子代理，避免卸载后继续执行。"""
        coordinator = getattr(self, "_agent_coordinator", None)
        if coordinator is None:
            return

        try:
            await coordinator.shutdown()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"停止后台子代理失败: {exc}")
        finally:
            self._agent_coordinator = None
