"""Model-facing names and schemas for workspace file tools."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from typing import Any

from src.core.components.base.tool import BaseTool
from src.kernel.llm import LLMPayload, ToolCall, ToolResult


LEGACY_FILE_TOOL_NAMES = {
    "nucleus_read_file": "read",
    "nucleus_edit_file": "edit",
    "nucleus_write_file": "write",
    "nucleus_glob_file": "glob",
    "nucleus_grep_file": "grep",
}
DSH_FILE_TOOL_NAMES = frozenset(LEGACY_FILE_TOOL_NAMES.values())

_FILE_FUNCTIONS = {
    "read": {
        "name": "read",
        "description": "读取 UTF-8 文本并返回行号。可读受管文件的固定历史版本，也可检查文件版本和提交回执。",
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["file_path"],
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "工作区相对路径。固定版本正文可用 "
                    "subject-file:<document_id>@<version_id>，历史等信息可用 "
                    "subject-file:<document_id>。",
                    "minLength": 1,
                },
                "offset": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "起始行号，从 1 开始。",
                    "default": 1,
                },
                "limit": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "选择的行数。0 表示选整份文件，仍受结果字节预算约束。",
                    "default": 80,
                },
                "from_end": {
                    "type": "boolean",
                    "default": False,
                    "description": "从文件末尾取 limit 行，适合读追加日志或日记。",
                },
                "view": {
                    "type": "string",
                    "description": "请选择正文、元信息、版本历史、操作历史或单次提交回执。",
                    "enum": [
                        "content",
                        "metadata",
                        "history",
                        "operations",
                        "operation",
                    ],
                    "default": "content",
                },
                "occurrence_id": {
                    "type": "string",
                    "description": "查询单次提交回执时，传入写工具返回的发生标识。",
                    "minLength": 1,
                },
                "continuation": {
                    "type": "string",
                    "description": "上一页返回的续读凭证。沿用同一选择器和查询参数。",
                    "minLength": 1,
                },
            },
        },
    },
    "edit": {
        "name": "edit",
        "description": "在 UTF-8 文本中逐字匹配并替换。默认要求恰好出现一次。编辑现有受管文件时，先读文件并使用它的版本。",
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["file_path", "old_string", "new_string"],
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "工作区相对文件路径。",
                    "minLength": 1,
                },
                "old_string": {
                    "type": "string",
                    "description": "要被替换的精确原文，保留空格和换行，去掉 "
                    "read 附加的行号。",
                    "minLength": 1,
                },
                "new_string": {
                    "type": "string",
                    "description": "替换文字。用空字符串删除命中文段。",
                },
                "replace_all": {
                    "type": "boolean",
                    "default": False,
                    "description": "替换所有命中。默认只接受唯一匹配。",
                },
                "expected_version": {
                    "type": "string",
                    "description": "原样传入最近读取返回的受管文件版本。覆盖或编辑现有受管文件时必须提供。",
                    "minLength": 1,
                },
                "reason": {"type": "string", "description": "记录这次文件修改的原因。"},
            },
        },
    },
    "write": {
        "name": "write",
        "description": "创建或整体替换 UTF-8 文本文件。写已有受管文件前先读并带回版本。局部修改用 edit。",
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["file_path", "content"],
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "工作区相对文件路径。",
                    "minLength": 1,
                },
                "content": {
                    "type": "string",
                    "description": "要写入的完整 UTF-8 正文。允许写空文件。",
                },
                "expected_version": {
                    "type": "string",
                    "description": "原样传入最近读取返回的受管文件版本。覆盖或编辑现有受管文件时必须提供。",
                    "minLength": 1,
                },
                "reason": {"type": "string", "description": "记录这次文件修改的原因。"},
            },
        },
    },
    "glob": {
        "name": "glob",
        "description": "按 glob 递归查找文件路径，按最近修改时间排序。结果按工作区访问范围过滤。",
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["pattern"],
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "例如 *.md 或 "
                    "diaries/**/*.md。无斜杠时匹配任意深度的文件名。可用花括号组合或现有逗号分隔形式。",
                    "minLength": 1,
                },
                "path": {
                    "type": "string",
                    "description": "工作区相对目录。省略时从工作区根开始。",
                    "minLength": 1,
                },
                "continuation": {
                    "type": "string",
                    "description": "上一页返回的续读凭证。沿用同一选择器和查询参数。",
                    "minLength": 1,
                },
            },
        },
    },
    "grep": {
        "name": "grep",
        "description": "在工作区文件正文中搜索。默认按文件返回匹配行和行号，可选只返回命中文件路径。",
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["pattern"],
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "搜索正则。fixed_string=true 时按原样查找。",
                    "minLength": 1,
                },
                "path": {
                    "type": "string",
                    "description": "工作区相对文件或目录。省略时搜索工作区。",
                    "minLength": 1,
                },
                "include": {
                    "type": "string",
                    "description": "文件名 glob，例如 *.md 或 *.{md,txt}。",
                    "minLength": 1,
                },
                "output_mode": {
                    "type": "string",
                    "description": "返回带行号的匹配内容，或只返回命中文件。",
                    "enum": ["content", "files_with_matches"],
                    "default": "content",
                },
                "context_lines": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "每个匹配前后各附带多少行。仅 content 模式使用。",
                    "default": 0,
                },
                "fixed_string": {
                    "type": "boolean",
                    "default": False,
                    "description": "逐字搜索 pattern，而非解释为正则。",
                },
                "case_insensitive": {
                    "type": "boolean",
                    "default": True,
                    "description": "忽略大小写。",
                },
                "max_results": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "本次最多选择的匹配行或命中文件数，以输出模式为准，受任务限制。",
                },
                "continuation": {
                    "type": "string",
                    "description": "上一页返回的续读凭证。沿用同一选择器和查询参数。",
                    "minLength": 1,
                },
                "filters": {
                    "type": "object",
                    "description": "可选的范围与时间筛选。",
                    "additionalProperties": False,
                    "properties": {
                        "exclude_glob": {
                            "type": "string",
                            "description": "排除匹配此 glob 的路径。",
                            "minLength": 1,
                        },
                        "max_depth": {
                            "type": "integer",
                            "minimum": 0,
                            "description": "最大目录深度。0 为不限。",
                        },
                        "modified_after": {
                            "type": "string",
                            "description": "仅搜此时之后修改过的文件。支持 "
                            "ISO "
                            "时间、日期或现有相对时间格式。",
                            "minLength": 1,
                        },
                        "modified_before": {
                            "type": "string",
                            "description": "仅搜此时之前修改过的文件。支持 "
                            "ISO "
                            "时间、日期或现有相对时间格式。",
                            "minLength": 1,
                        },
                        "sort": {
                            "type": "string",
                            "description": "结果排序。auto "
                            "按输出模式选用现有的排序规则。",
                            "enum": ["auto", "mtime", "name"],
                            "default": "auto",
                        },
                    },
                },
            },
        },
    },
}


class DSHFileTool(BaseTool):
    """Expose the five workspace tools with their bare model names."""

    @classmethod
    def to_schema(cls) -> dict[str, Any]:
        return {
            "type": "function",
            "function": deepcopy(_FILE_FUNCTIONS[cls.tool_name]),
        }


def legacy_file_tool_name(name: str) -> str | None:
    """Convert a retired, persisted file-tool name to its replacement."""
    return LEGACY_FILE_TOOL_NAMES.get(name.removeprefix("tool-"))


def migrate_legacy_file_arguments(
    name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """Translate parameters from a recorded call or an installed capability."""
    args = dict(arguments)
    if name in ("read", "edit", "write") and "path" in args and "file_path" not in args:
        args["file_path"] = args.pop("path")
    if name == "read":
        file_ref = args.get("file_ref")
        if (
            file_ref
            and not any(
                args.get(key)
                for key in (
                    "file_path",
                    "document_id",
                    "version_id",
                    "occurrence_id",
                    "after_recorded_at",
                    "after_id",
                )
            )
            and args.get("view", "content") == "content"
        ):
            args["file_path"] = args.pop("file_ref")
    elif name == "edit":
        for old, new in (("old_text", "old_string"), ("new_text", "new_string")):
            if old in args and new not in args:
                args[new] = args.pop(old)
    elif name == "grep":
        if "glob" in args and "include" not in args:
            args["include"] = args.pop("glob")
        args.setdefault("output_mode", "files_with_matches")
        old_filters = {
            key: args.pop(key)
            for key in (
                "exclude_glob",
                "max_depth",
                "modified_after",
                "modified_before",
                "sort",
            )
            if key in args
        }
        if old_filters:
            filters = args.get("filters")
            if filters is None:
                args["filters"] = old_filters
            elif isinstance(filters, dict):
                args["filters"] = {**old_filters, **filters}
    return args


def project_file_tool_history(payloads: list[LLMPayload]) -> list[LLMPayload]:
    """Adapt completed legacy calls for sending. The saved facts stay intact."""
    result_ids = {
        part.call_id
        for payload in payloads
        for part in payload.content
        if isinstance(part, ToolResult) and part.call_id
    }
    calls: dict[str, tuple[str, str, dict[str, Any]]] = {}
    for payload in payloads:
        for part in payload.content:
            if (
                not isinstance(part, ToolCall)
                or not part.id
                or part.id not in result_ids
            ):
                continue
            name = legacy_file_tool_name(part.name)
            if name is None or not isinstance(part.args, dict):
                continue
            args = migrate_legacy_file_arguments(name, part.args)
            encoding = args.get("encoding")
            if isinstance(encoding, str) and encoding.lower() in {"utf-8", "utf8"}:
                args.pop("encoding", None)
            if args.get("max_bytes") is None:
                args.pop("max_bytes", None)
            params = _FILE_FUNCTIONS[name]["parameters"]
            if not set(params["required"]) <= args.keys() or (
                args.keys() - params["properties"].keys() - {"reason"}
            ):
                # An old selector may describe a request that has no exact
                # equivalent in the new schema. Keep that historical pair.
                continue
            calls[part.id] = (part.name, name, args)

    if not calls:
        return payloads
    projected = []
    for payload in payloads:
        parts = []
        for part in payload.content:
            if isinstance(part, ToolCall) and part.id in calls:
                previous, name, args = calls[part.id]
                if part.name == previous:
                    part = replace(part, name=name, args=args)
            elif isinstance(part, ToolResult) and part.call_id in calls:
                previous, name, _ = calls[part.call_id]
                if part.name == previous or (
                    isinstance(part.name, str)
                    and legacy_file_tool_name(part.name) == name
                ):
                    part = replace(part, name=name)
            parts.append(part)
        projected.append(LLMPayload(payload.role, parts))
    return projected
