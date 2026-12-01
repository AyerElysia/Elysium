"""life_engine 中枢文件内容搜索工具。

采用 DSH 的基础参数，在工作区授权范围内搜索文件内容。
这是在自己的记忆空间中查找具体内容的工具——帮助回忆"我在哪里写过这件事"。
"""

from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal, TypedDict

from src.app.plugin_system.api import log_api

from ._utils import _get_workspace, _resolve_path
from .bounded_projection import project_bounded_items, sha256_json
from .dsh_file_contract import DSHFileTool
from .file_glob_patterns import expand_glob_patterns

logger = log_api.get_logger("life_engine.grep")

# 搜索结果上限，防止过大的匹配结果淹没上下文
_DEFAULT_MAX_RESULTS = 50
# 忽略的目录和文件模式
_IGNORE_DIRS = {".memory", "__pycache__", ".git", ".svn", "node_modules"}
_IGNORE_EXTENSIONS = {".db", ".sqlite", ".sqlite3", ".pyc", ".pyo", ".tmp"}
# 单文件最大扫描字节（跳过过大的二进制文件）
_MAX_FILE_SIZE = 1024 * 1024  # 1MB


def _should_skip_path(path: Path) -> bool:
    """判断是否应跳过此路径。"""
    if any(part.startswith(".") or part in _IGNORE_DIRS for part in path.parts):
        return True
    # 跳过特定扩展名
    if path.suffix.lower() in _IGNORE_EXTENSIONS:
        return True
    return False


def _posix_relative(path: Path, workspace: Path) -> str:
    return path.relative_to(workspace).as_posix()


def _glob_hit(rel_posix: str, name: str, pattern: str) -> bool:
    relative = PurePosixPath(rel_posix.replace("\\", "/"))
    basename = PurePosixPath(name)
    if relative.match(pattern) or basename.match(pattern):
        return True
    while pattern.startswith("**/") and len(pattern) > 3:
        pattern = pattern.removeprefix("**/")
        if relative.match(pattern):
            return True
    prefix = pattern.rstrip("/*")
    if prefix and (rel_posix == prefix or rel_posix.startswith(prefix + "/")):
        return True
    return False


def _matches_glob(path: Path, patterns: tuple[str, ...], workspace: Path) -> bool:
    """Include filter: workspace-relative path, basename, or directory prefix."""
    if not patterns:
        return True
    try:
        rel_posix = _posix_relative(path, workspace)
    except ValueError:
        return False
    return any(_glob_hit(rel_posix, path.name, pattern) for pattern in patterns)


def _excluded_by_glob(path: Path, patterns: tuple[str, ...], workspace: Path) -> bool:
    if not patterns:
        return False
    try:
        rel_posix = _posix_relative(path, workspace)
    except ValueError:
        return True
    return any(_glob_hit(rel_posix, path.name, pattern) for pattern in patterns)


def _parse_time_bound(value: str, *, as_end: bool = False) -> datetime | None:
    """Parse YYYY-MM-DD or ISO datetime. Date-only is local midnight; as_end is next midnight."""
    text = str(value or "").strip()
    if not text:
        return None
    relative = re.fullmatch(r"(\d+)\s*([dDhH])", text)
    if relative:
        amount = int(relative.group(1))
        unit = relative.group(2).lower()
        delta = timedelta(days=amount) if unit == "d" else timedelta(hours=amount)
        return datetime.now().astimezone() - delta
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        local = datetime.now().astimezone().tzinfo or timezone.utc
        start = datetime.fromisoformat(text).replace(tzinfo=local)
        if as_end:
            return start + timedelta(days=1)
        return start
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo or timezone.utc)
    return parsed


def _mtime_in_range(stat_mtime: float, after: datetime | None, before: datetime | None) -> bool:
    when = datetime.fromtimestamp(stat_mtime, tz=timezone.utc).astimezone()
    if after is not None and when < after:
        return False
    if before is not None and when >= before:
        return False
    return True


def _grep_file(
    file_path: Path,
    pattern: re.Pattern,
    *,
    context_lines: int = 0,
    max_line_length: int = 500,
    raw_content: bytes | None = None,
) -> list[dict[str, Any]]:
    """在单个文件中搜索匹配行。"""
    matches: list[dict[str, Any]] = []

    try:
        # 检查文件大小
        if (len(raw_content) if raw_content is not None else file_path.stat().st_size) > _MAX_FILE_SIZE:
            return []

        content = (
            raw_content.decode("utf-8", errors="replace")
            if raw_content is not None
            else file_path.read_text(encoding="utf-8", errors="replace")
        )
        lines = content.splitlines()

        for line_num, line in enumerate(lines, start=1):
            if pattern.search(line):
                match_entry: dict[str, Any] = {
                    "line": line_num,
                    "content": line[:max_line_length],
                }

                # 添加上下文行
                if context_lines > 0:
                    ctx_before = []
                    ctx_after = []
                    for offset in range(1, context_lines + 1):
                        before_idx = line_num - 1 - offset
                        after_idx = line_num - 1 + offset
                        if 0 <= before_idx < len(lines):
                            ctx_before.insert(0, f"{before_idx + 1}: {lines[before_idx][:max_line_length]}")
                        if 0 <= after_idx < len(lines):
                            ctx_after.append(f"{after_idx + 1}: {lines[after_idx][:max_line_length]}")
                    if ctx_before:
                        match_entry["context_before"] = ctx_before
                    if ctx_after:
                        match_entry["context_after"] = ctx_after

                matches.append(match_entry)

    except (UnicodeDecodeError, PermissionError, OSError):
        pass

    return matches


class GrepFilters(TypedDict, total=False):
    exclude_glob: str
    max_depth: int
    modified_after: str
    modified_before: str
    sort: Literal["auto", "mtime", "name"]


class LifeEngineGrepFileTool(DSHFileTool):
    """搜索工作区文件正文。"""

    tool_name: str = "grep"
    tool_description: str = (
        "在工作区文件正文中搜索。默认按文件返回匹配行和行号，"
        "可选只返回命中文件路径。"
    )
    chatter_allow: list[str] = ["life_engine_internal", "life_chatter"]

    async def execute(
        self,
        pattern: Annotated[str, "搜索正则。fixed_string=true 时按原样查找。"],
        path: Annotated[str, "工作区相对文件或目录。省略时搜索工作区。"] = "",
        include: Annotated[str, "文件名 glob，例如 *.md 或 *.{md,txt}。"] = "",
        output_mode: Literal["content", "files_with_matches"] = "content",
        context_lines: int = 0,
        fixed_string: bool = False,
        case_insensitive: bool = True,
        max_results: int = _DEFAULT_MAX_RESULTS,
        continuation: str = "",
        filters: GrepFilters | None = None,
        *,
        max_bytes: int | None = None,
    ) -> tuple[bool, str | dict]:
        """读取授权范围内的匹配行。max_bytes 仅供已持久化调用续读。"""
        if not pattern:
            return False, "搜索模式不能为空"

        filters = filters or {}
        exclude_glob = filters.get("exclude_glob", "")
        max_depth = filters.get("max_depth", 0)
        modified_after = filters.get("modified_after", "")
        modified_before = filters.get("modified_before", "")
        sort = filters.get("sort", "auto")
        try:
            include_patterns = expand_glob_patterns(include)
            exclude_patterns = expand_glob_patterns(exclude_glob)
        except ValueError as exc:
            return False, str(exc)

        workspace = _get_workspace(self.plugin)
        from .file_tools import _plugin_life_service
        from .managed_files import selected_file_session

        try:
            managed_session = selected_file_session(self, _plugin_life_service(self.plugin))
        except Exception as exc:
            return False, str(exc)

        # 确定搜索根路径
        if path.strip():
            ok, resolved_path = _resolve_path(self.plugin, path)
            if not ok:
                return False, str(resolved_path)
            search_root = resolved_path
            if not search_root.exists() and managed_session is None:
                return False, f"路径不存在: {path}"
        else:
            search_root = workspace

        # 编译正则表达式
        flags = re.IGNORECASE if case_insensitive else 0
        expression = re.escape(pattern) if fixed_string else pattern
        try:
            compiled = re.compile(expression, flags)
        except re.error as e:
            return False, f"正则表达式语法错误: {e}"

        # 收集要搜索的文件
        managed_items: dict[Path, dict[str, Any]] = {}
        if managed_session is not None:
            from .managed_file_inventory import load_managed_inventory

            try:
                source_path = search_root.relative_to(workspace).as_posix()
                bound_head = await managed_session.store.get_head(
                    "life_engine_workspace/" + source_path
                ) if source_path != "." else None
                is_file_query = bound_head is not None or search_root.is_file()
                inventory_root = search_root.parent if is_file_query else search_root
                inventory = await load_managed_inventory(
                    managed_session, root=inventory_root,
                    max_depth=1 if is_file_query else max(0, max_depth),
                    include_hidden=False,
                )
                for item in inventory:
                    if item["type"] != "file":
                        continue
                    file_path = workspace / item["path"]
                    if is_file_query and file_path != search_root:
                        continue
                    if _should_skip_path(file_path.relative_to(workspace)):
                        continue
                    if _excluded_by_glob(file_path, exclude_patterns, workspace):
                        continue
                    if not _matches_glob(file_path, include_patterns, workspace):
                        continue
                    managed_items[file_path] = item
                files_to_search = list(managed_items)
            except Exception as exc:
                return False, f"ManagedFileInventoryUnavailable: {type(exc).__name__}: {exc}"
        elif search_root.is_file():
            allowed = (
                not _should_skip_path(search_root.relative_to(workspace))
                and not _excluded_by_glob(search_root, exclude_patterns, workspace)
                and _matches_glob(search_root, include_patterns, workspace)
            )
            files_to_search = [search_root] if allowed else []
        else:
            files_to_search = []
            for root, dirs, filenames in os.walk(search_root):
                dirs[:] = [
                    name
                    for name in dirs
                    if name not in _IGNORE_DIRS and not name.startswith(".")
                ]
                root_path = Path(root)
                if exclude_patterns:
                    dirs[:] = [
                        name
                        for name in dirs
                        if not _excluded_by_glob(
                            root_path / name, exclude_patterns, workspace
                        )
                    ]
                if max_depth > 0:
                    relative_root = root_path.relative_to(search_root)
                    depth = 0 if str(relative_root) == "." else len(relative_root.parts)
                    if depth >= max_depth - 1:
                        dirs[:] = []
                for fname in filenames:
                    fpath = root_path / fname
                    if fpath.is_symlink() or _should_skip_path(fpath.relative_to(workspace)):
                        continue
                    if exclude_patterns and _excluded_by_glob(
                        fpath, exclude_patterns, workspace
                    ):
                        continue
                    if include_patterns and not _matches_glob(fpath, include_patterns, workspace):
                        continue
                    files_to_search.append(fpath)

        try:
            after_bound = _parse_time_bound(modified_after)
            before_bound = _parse_time_bound(modified_before)
        except ValueError as exc:
            return False, f"时间格式无法解析: {exc}"

        if after_bound is not None or before_bound is not None:
            files_to_search = [
                fpath
                for fpath in files_to_search
                if _mtime_in_range(
                    float(managed_items[fpath]["_mtime"]) if managed_session is not None
                    else fpath.stat().st_mtime, after_bound, before_bound,
                )
            ]

        limit_unit = "file" if output_mode == "files_with_matches" else "line"
        sort_mode = str(sort or "").strip()
        if sort_mode in {"", "auto"}:
            sort_mode = "mtime" if output_mode == "files_with_matches" else "name"
        if sort_mode not in {"mtime", "name"}:
            return False, f"不支持的 sort: {sort}"
        if sort_mode == "mtime":
            files_to_search.sort(key=lambda item: str(item))
            files_to_search.sort(
                key=lambda item: (
                    float(managed_items[item]["_mtime"]) if managed_session is not None
                    else item.stat().st_mtime
                ), reverse=True,
            )
        else:
            files_to_search = sorted(files_to_search)
        candidate_files = len(files_to_search)

        # 执行搜索
        matched_files: list[dict[str, Any]] = []
        source_files: list[dict[str, Any]] = []
        total_match_count = 0
        search_truncated = False

        for fpath in files_to_search:
            if output_mode == "files_with_matches":
                if len(matched_files) >= max_results:
                    search_truncated = True
                    break
            elif total_match_count >= max_results:
                search_truncated = True
                break

            pinned_version_id = str(managed_items.get(fpath, {}).get("subject_version_id") or "")
            if pinned_version_id:
                if int(managed_items[fpath]["size"]) > _MAX_FILE_SIZE:
                    continue
                version = await managed_session.store.get_version(pinned_version_id)
                raw_bytes = bytes(version.content_bytes)
                if (
                    version.document_id != managed_items[fpath]["document_id"]
                    or version.content_hash != hashlib.sha256(raw_bytes).hexdigest()
                ):
                    return False, "ManagedFileSearchVersionIntegrityError"
                from ..storage.workspace_file_io import run_workspace_file_io

                file_matches = await run_workspace_file_io(
                    _grep_file, fpath, compiled,
                    context_lines=context_lines if output_mode == "content" else 0,
                    raw_content=raw_bytes,
                )
            else:
                stat_before = fpath.stat()
                file_matches = _grep_file(
                    fpath, compiled,
                    context_lines=context_lines if output_mode == "content" else 0,
                )

            if not file_matches:
                continue

            rel_path = str(fpath.relative_to(workspace))
            if not pinned_version_id:
                raw_bytes = fpath.read_bytes()
                stat_after = fpath.stat()
                if (
                    stat_before.st_size != stat_after.st_size
                    or stat_before.st_mtime_ns != stat_after.st_mtime_ns
                ):
                    return False, "file changed while grep results were prepared"
            source_files.append(
                {
                    "path": rel_path,
                    "bytes": len(raw_bytes),
                    "content_sha256": hashlib.sha256(raw_bytes).hexdigest(),
                    "subject_version_id": pinned_version_id,
                }
            )
            total_match_count += len(file_matches)

            if output_mode == "files_with_matches":
                matched_files.append({
                    "path": rel_path,
                    "match_count": len(file_matches),
                })
            else:
                remaining = max_results - (total_match_count - len(file_matches))
                if len(file_matches) > remaining:
                    search_truncated = True
                matched_files.append({
                    "path": rel_path,
                    "match_count": len(file_matches),
                    "matches": file_matches[:remaining],
                })
            if pinned_version_id:
                matched_files[-1]["document_id"] = version.document_id
                matched_files[-1]["subject_version_id"] = pinned_version_id
                matched_files[-1]["file_ref"] = f"subject-file:{version.document_id}@{pinned_version_id}"

        census = {
            "candidate_files": candidate_files,
            "files_returned": len(matched_files),
            "search_truncated": search_truncated,
            "limit_unit": limit_unit,
            "sort": sort_mode,
            "max_depth": int(max_depth or 0),
        }
        if search_truncated:
            census["note"] = (
                f"搜索在上限处停止：已返回 {len(matched_files)} 个文件 / "
                f"候选 {candidate_files} 个。这不是目录里只有这些文件。"
            )

        if not matched_files:
            result: dict[str, Any] = {
                "action": "grep_file",
                "pattern": pattern,
                "output_mode": output_mode,
                "total_files": 0,
                "total_matches": 0,
                "message": "没有找到匹配的内容",
                **census,
            }
        else:
            result = {
                "action": "grep_file",
                "pattern": pattern,
                "output_mode": output_mode,
                "search_path": path or "(整个工作空间)",
                "total_files": len(matched_files),
                "total_matches": total_match_count,
                "results": matched_files,
                **census,
            }

        source_items = list(result.get("results") or [])
        file_hash_by_path = {
            str(item["path"]): str(item["content_sha256"])
            for item in source_files
        }
        item_refs = []
        for item in source_items:
            rel_path = str(item.get("path") or "")
            item_hash = sha256_json(item)
            content_hash = file_hash_by_path.get(rel_path, item_hash)
            item_refs.append(
                f"workspace-file:{rel_path}:sha256:{content_hash}:grep:{item_hash}"
            )
        try:
            projected = project_bounded_items(
                projection_name="workspace-file-grep",
                task_name=getattr(self, "_runtime_task_name", ""),
                requested_max_bytes=max_bytes,
                binding={
                    "pattern": str(pattern),
                    "path": str(path),
                    "glob": str(include),
                    "exclude_glob": str(exclude_glob),
                    "max_depth": int(max_depth),
                    "modified_after": str(modified_after),
                    "modified_before": str(modified_before),
                    "fixed_string": bool(fixed_string),
                    "sort": str(sort_mode),
                    "output_mode": str(output_mode),
                    "case_insensitive": bool(case_insensitive),
                    "context_lines": int(context_lines),
                    "max_results": int(max_results),
                },
                frontier={
                    "files": source_files,
                    "results_sha256": sha256_json(source_items),
                },
                base_payload={
                    key: value
                    for key, value in result.items()
                    if key != "results"
                },
                items_key="results",
                items=source_items,
                item_refs=item_refs,
                continuation=continuation,
            )
        except ValueError as exc:
            return False, str(exc)
        if len(str(projected).encode("utf-8")) > projected["budget_bytes"]:
            return False, "file grep projection exceeded its byte budget"
        return True, projected


# 导出
GREP_TOOLS = [
    LifeEngineGrepFileTool,
]
