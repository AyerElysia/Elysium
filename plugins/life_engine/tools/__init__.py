"""life_engine 工具集。"""

from __future__ import annotations

from ..trace.tools import LIFE_TRACE_TOOLS
from .conversation_evidence import (
    CONVERSATION_EVIDENCE_TOOLS,
    LifeEngineConversationEvidenceTool,
)
from .exec_tools import EXEC_TOOLS
from .file_tools import (
    ALL_TOOLS as FILE_TOOLS,
)
from .file_tools import (
    FetchLifeMemoryTool,
    LifeEngineApplyPatchTool,
    LifeEngineEditFileTool,
    LifeEngineGlobFileTool,
    LifeEngineListFilesTool,
    LifeEngineReadFileTool,
    LifeEngineWriteFileTool,
)
from .grep_tools import GREP_TOOLS
from .platform_history_sync import (
    PLATFORM_HISTORY_SYNC_TOOLS,
    LifeEngineSyncPlatformHistoryTool,
)
from .platform_tools import PLATFORM_TOOLS, PlatformActionTool
from .rest_tools import REST_TOOLS, LifeEngineRestHeartbeatTool
from .skill_tools import SKILL_TOOLS, LifeEngineSkillTool
from .todo_tools import TODO_TOOLS
from .web_tools import WEB_TOOLS

ALL_TOOLS = [
    *FILE_TOOLS,
    *LIFE_TRACE_TOOLS,
    *CONVERSATION_EVIDENCE_TOOLS,
    *PLATFORM_HISTORY_SYNC_TOOLS,
    *REST_TOOLS,
    *EXEC_TOOLS,
    *PLATFORM_TOOLS,
]

__all__ = [
    "ALL_TOOLS",
    "GREP_TOOLS",
    "LIFE_TRACE_TOOLS",
    "REST_TOOLS",
    "SKILL_TOOLS",
    "TODO_TOOLS",
    "WEB_TOOLS",
    "FetchLifeMemoryTool",
    "LifeEngineApplyPatchTool",
    "LifeEngineConversationEvidenceTool",
    "LifeEngineEditFileTool",
    "LifeEngineGlobFileTool",
    "LifeEngineListFilesTool",
    "LifeEngineReadFileTool",
    "LifeEngineRestHeartbeatTool",
    "LifeEngineSkillTool",
    "LifeEngineSyncPlatformHistoryTool",
    "LifeEngineWriteFileTool",
    "PlatformActionTool",
]
