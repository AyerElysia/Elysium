"""Load an exact Markdown skill from a caller's managed workspace."""
from __future__ import annotations

import re
from typing import Annotated, Any, ClassVar

import yaml

from src.app.plugin_system.base import BaseTool

from ..opportunity.tool_context import _service_actor
from .bounded_projection import resolve_tool_result_budget, serialized_utf8_bytes
from .managed_files import selected_file_session
from .session_mailbox_tools import current_session_name

_SKILL_NAME = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
_FRONTMATTER = re.compile(rb"\A(?:\xef\xbb\xbf)?---[ \t]*\r?\n(.*?)^---[ \t]*\r?(?:\n|\Z)", re.MULTILINE | re.DOTALL)


class FileSkillTool(BaseTool):
    """Read an authorized version of a skill without running its instructions."""

    tool_name = "skill"
    tool_description = (
        "按精确名称加载技能的完整操作说明。任务需要使用某个已知技能时，先调用它读取做法。"
        "名称可取自当前技能提醒，也可用文件工具在授权技能目录中查找。"
    )
    chatter_allow: ClassVar[list[str]] = ["life_chatter", "life_engine_internal"]
    auto_reason_parameter: ClassVar[bool] = False

    @classmethod
    def to_schema(cls) -> dict[str, Any]:
        schema = super().to_schema()
        schema["function"]["name"] = cls.tool_name
        params = schema["function"]["parameters"]
        params["additionalProperties"] = False
        params["properties"]["name"]["pattern"] = _SKILL_NAME
        return schema

    async def execute(
        self, name: Annotated[str, "技能文件头中的精确名称，例如 storyboard-preflight。"],
    ) -> tuple[bool, str | dict[str, Any]]:
        if not isinstance(name, str) or not re.fullmatch(_SKILL_NAME, name):
            return False, "InvalidSkillName"
        try:
            current_session_name(self)
            service, actor = _service_actor(self)
            if actor != "chat_global":
                return False, "SkillAccessDenied"
            session = selected_file_session(self, service)
            if session is None:
                return False, "ManagedSkillStorageUnavailable"
            directory = f"{self.plugin.config.settings.file_skill_root}/{name}"
            relative = f"{directory}/SKILL.md"
            target = session.workspace / relative
            if target.resolve() != target:
                return False, "SkillPathAliasDenied"
            # Existing file tools may also read unregistered disk bytes. Skills require
            # a managed head, so a loose file can never become executable guidance.
            head = await session.store.get_head(f"life_engine_workspace/{relative}")
            if head is None:
                return False, {"error": "ManagedSkillNotFound", "path": relative}
            snapshot = await session.read(target, version_id=head.current_version_id)
            if (
                snapshot.version is None or snapshot.version.document_id != head.document_id
                or snapshot.path != relative or snapshot.content is None
            ):
                return False, "ManagedSkillIdentityConflict"
        except PermissionError:
            return False, "SkillAccessDenied"
        except (OSError, RuntimeError, ValueError, LookupError) as exc:
            return False, {"error": type(exc).__name__}

        _, budget = resolve_tool_result_budget(getattr(self, "_runtime_task_name", ""), None)
        raw = snapshot.content
        # Bound YAML parsing as well as the delivered result. Only an authorized
        # model-invocable document may hand out a usable continuation reference.
        match = _FRONTMATTER.match(raw, 0, min(len(raw), budget + 1))
        if match is None or match.end() > budget:
            return False, {"error": "InvalidOrOversizedSkillFrontmatter", "path": relative}
        try:
            _validate_frontmatter(match[1].decode("utf-8"), name)
        except PermissionError:
            return False, {"error": "SkillModelInvocationDisabled", "path": relative}
        except (ValueError, yaml.YAMLError, RecursionError) as exc:
            field = str(exc) if type(exc) is ValueError else "frontmatter"
            return False, {"error": "InvalidSkillFormat", "path": relative, "field": field}
        result = {
            "name": name, "provider": "filesystem",
            "resourceBase": {"kind": "directory", "path": directory},
            "content": "",
        }
        if len(raw) - match.end() <= budget:
            try:
                result["content"] = raw[match.end():].decode("utf-8").strip()
            except UnicodeDecodeError:
                return False, {"error": "InvalidSkillFormat", "path": relative, "field": "content"}
            if not result["content"]:
                return False, {"error": "InvalidSkillFormat", "path": relative, "field": "content"}
            if serialized_utf8_bytes(result) <= budget:
                return True, result
        return False, {
            "error": "SkillContentExceedsBudget", "budget_bytes": budget,
            "file_ref": snapshot.reference, "read": {"file_path": snapshot.reference},
        }


def _validate_frontmatter(header: str, name: str) -> None:
    # Read only scalar fields used by this protocol. Do not construct arbitrary
    # metadata (or expand aliases). Duplicate keys could reverse invocation policy.
    root = yaml.compose(header, Loader=yaml.BaseLoader)
    if not isinstance(root, yaml.MappingNode):
        raise ValueError("frontmatter")
    fields = {}
    for key, value in root.value:
        if not isinstance(key, yaml.ScalarNode) or key.value in fields or key.value == "<<":
            raise ValueError("frontmatter")
        fields[key.value] = value.value if isinstance(value, yaml.ScalarNode) else None
    if fields.get("name") != name:
        raise ValueError("name")
    if not (fields.get("description") or "").strip():
        raise ValueError("description")
    for legacy in ("disableModelInvocation", "modelInvocable", "userInvocable"):
        if legacy in fields:
            raise ValueError(legacy)
    true_values = {"true", "yes", "on", "1"}
    false_values = {"false", "no", "off", "0"}
    for key in ("disable-model-invocation", "user-invocable"):
        if key in fields and (fields[key] or "").lower() not in true_values | false_values:
            raise ValueError(key)
    if (fields.get("disable-model-invocation") or "").lower() in true_values:
        raise PermissionError
