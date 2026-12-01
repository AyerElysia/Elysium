"""Public file-tool schemas, dispatch and history migration."""

from types import SimpleNamespace

from plugins.life_engine.agents.contracts import TaskKind
from plugins.life_engine.agents.worker import Worker
from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.service.tool_manifests import (
    get_tool_manifest,
    heartbeat_tool_classes,
)
from plugins.life_engine.tools.dsh_file_contract import (
    DSHFileTool,
    project_file_tool_history,
)
from plugins.life_engine.tools.file_tools import _resolve_path
from src.core.utils.llm_tool_call import run_tool_call
from src.kernel.llm import ROLE, LLMPayload, ToolCall, ToolRegistry, ToolResult


def _workspace_tool_classes():
    return {
        tool.tool_name: tool
        for tool in heartbeat_tool_classes()
        if issubclass(tool, DSHFileTool)
    }


def test_each_file_tool_has_one_public_schema_and_worker_keeps_read_only_boundary():
    tools = _workspace_tool_classes()
    required = {
        "read": {"file_path"},
        "edit": {"file_path", "old_string", "new_string"},
        "write": {"file_path", "content"},
        "glob": {"pattern"},
        "grep": {"pattern"},
    }
    assert tools.keys() == required.keys()
    assert set(required) <= set(get_tool_manifest("chat"))
    for name, fields in required.items():
        function = tools[name].to_schema()["function"]
        assert function["name"] == name
        assert set(function["parameters"]["required"]) == fields
        assert function["parameters"]["additionalProperties"] is False

    worker = Worker.__new__(Worker)
    worker.task = SimpleNamespace(kind=TaskKind.RESEARCH)
    assert {cls.tool_name for cls in worker._filter_tools(list(tools.values()))} == {
        "read",
        "glob",
        "grep",
    }


def test_completed_legacy_calls_get_a_current_names_projection_without_rewriting_history():
    original = [
        LLMPayload(
            ROLE.ASSISTANT,
            [
                ToolCall(
                    "old-id",
                    "tool-nucleus_grep_file",
                    {"pattern": "fixture", "glob": "*.md"},
                ),
                ToolCall(
                    "pending-id",
                    "tool-nucleus_write_file",
                    {"path": "old.md", "content": "fixture"},
                ),
            ],
        ),
        LLMPayload(
            ROLE.TOOL_RESULT,
            ToolResult({"read": True}, "old-id", "tool-nucleus_grep_file"),
        ),
    ]
    projected = project_file_tool_history(original)
    call, pending = projected[0].content
    assert call == ToolCall(
        "old-id",
        "grep",
        {"pattern": "fixture", "include": "*.md", "output_mode": "files_with_matches"},
    )
    assert pending is original[0].content[1]
    assert projected[1].content[0] == ToolResult({"read": True}, "old-id", "grep")
    assert original[0].content[0].name == "tool-nucleus_grep_file"
    assert original[1].content[0].name == "tool-nucleus_grep_file"


async def test_bare_file_tool_names_dispatch_in_an_isolated_workspace(tmp_path):
    config = LifeEngineConfig()
    config.settings.workspace_path = str(tmp_path)
    plugin = SimpleNamespace(config=config, service=None)
    valid, target = _resolve_path(plugin, "sub/example.md")
    assert valid and target == tmp_path / "sub/example.md"
    registry = ToolRegistry()
    for tool in _workspace_tool_classes().values():
        registry.register(tool)

    class Response:
        def __init__(self):
            self.payloads = []

        def add_payload(self, payload):
            self.payloads.append(payload)

    response = Response()
    message = SimpleNamespace(stream_id="fixture-scope", extra={})
    calls = [
        ToolCall(
            "write", "write", {"file_path": "sub/example.md", "content": "before\n"}
        ),
        ToolCall(
            "edit",
            "edit",
            {
                "file_path": "sub/example.md",
                "old_string": "before",
                "new_string": "after",
            },
        ),
        ToolCall("read", "read", {"file_path": "sub/example.md", "reason": "fixture"}),
        ToolCall("glob", "glob", {"pattern": "*.md", "reason": "fixture"}),
        ToolCall(
            "grep", "grep", {"pattern": "after", "include": "*.md", "reason": "fixture"}
        ),
    ]
    for call in calls:
        results = await run_tool_call(
            calls=[call],
            response=response,
            usable_map=registry,
            trigger_msg=message,
            plugin=plugin,
        )
        assert results[0] == (True, True), response.payloads[-1].content[0]
        assert response.payloads[-1].content[0].name == call.name
    assert target.read_text() == "after\n"
    assert "sub/example.md" in str(response.payloads[-2].content[0].value)
    assert "after" in str(response.payloads[-1].content[0].value)
