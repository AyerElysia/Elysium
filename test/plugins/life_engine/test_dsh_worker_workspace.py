"""Worker scope, material authorization and durable delivery contracts."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.dsh_worker_host import workspace
from plugins.life_engine.service.tool_manifests import get_tool_manifest
from plugins.life_engine.tools.dsh_worker_tools import HeartbeatSubagentTool, WORKER_TOOLS


def service_with_workspace(root: Path):
    config = LifeEngineConfig()
    config.settings.workspace_path = str(root)
    return SimpleNamespace(_cfg=lambda: config, plugin=SimpleNamespace(config=config))


def test_worker_schema_and_scope():
    main = set(get_tool_manifest("chat"))
    for cls in WORKER_TOOLS:
        function = cls.to_schema()["function"]
        assert function["name"] == cls.tool_name
        assert cls.chatter_allow == ["life_engine_internal"]
        assert cls.tool_name not in main and f"tool-{cls.tool_name}" not in main
    assert set(HeartbeatSubagentTool.to_schema()["function"]["parameters"]["required"]) == {
        "description", "prompt",
    }


async def test_main_cannot_dispatch_even_by_direct_invocation(monkeypatch):
    from plugins.life_engine.tools import dsh_worker_tools as module
    monkeypatch.setattr(module, "current_session_name", lambda _: "chatter")
    ok, result = await HeartbeatSubagentTool.execute(
        HeartbeatSubagentTool.__new__(HeartbeatSubagentTool), "test", "test",
    )
    assert not ok and result["error"] == "WorkerRequiresHeartbeat"


async def test_explicit_input_snapshots_are_confined(tmp_path):
    service = service_with_workspace(tmp_path)
    (tmp_path / "notes").mkdir()
    file = tmp_path / "notes/chapter.md"
    file.write_text("chapter one")
    (tmp_path / "notes/link.md").symlink_to(file)
    assert await workspace.snapshot_inputs(service, ["notes/chapter.md"]) == {
        "notes/chapter.md": "chapter one",
    }
    for bad in ("../file", "/etc/passwd", "notes/.hidden", "runtime/runtime.md", "notes/link.md"):
        with pytest.raises(PermissionError):
            await workspace.snapshot_inputs(service, [bad])
    with pytest.raises(ValueError, match="Duplicated"):
        await workspace.snapshot_inputs(service, ["notes/chapter.md"] * 2)


async def test_subject_file_reference_reads_exact_version(tmp_path, monkeypatch):
    target = tmp_path / "notes/chapter.md"
    selector = "subject-file:abc@ver_001"
    session = SimpleNamespace(
        resolve_reference=AsyncMock(return_value=(target, "abc", "ver_001")),
        relative=lambda _: "notes/chapter.md",
        read=AsyncMock(return_value=SimpleNamespace(content=b"old edition", reference=selector)),
    )
    monkeypatch.setattr(workspace, "selected_file_session", lambda *_: session)
    assert await workspace.snapshot_inputs(service_with_workspace(tmp_path), [selector]) == {
        "notes/chapter.md": "old edition",
    }
    assert session.read.await_args.kwargs["version_id"] == "ver_001"


async def test_deliveries_are_readable_and_replay_safe(tmp_path, monkeypatch):
    from plugins.life_engine.dsh_worker_host import client
    import json

    root = tmp_path / "workspace"
    root.mkdir()
    artifacts = tmp_path / "job/artifacts"
    artifacts.mkdir(parents=True)
    monkeypatch.setattr(client, "artifact_directory", lambda _: artifacts)
    (artifacts.parent / "result.md").write_text("The second URL repeats chapter one.")
    (artifacts / "chapter.md").write_text("A distinct chapter.")
    service = service_with_workspace(root)
    first = await workspace.publish_artifacts(service, "one", str(artifacts))
    assert await workspace.publish_artifacts(service, "one", str(artifacts)) == first
    assert (root / first["report"]).read_text().startswith("The second")
    manifest = json.loads((root / first["manifest"]).read_text())
    assert manifest["author"] == "dsh_worker" and first["files"] == 1
    assert (root / manifest["files"][-1]["path"]).read_text() == "A distinct chapter."
    with pytest.raises(PermissionError):
        await workspace.publish_artifacts(service, "one", str(root))
